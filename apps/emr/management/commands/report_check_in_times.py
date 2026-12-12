"""`report_check_in_times` — read-only report on how long the check-in forms
take, how they end, and where patients stop (2026-12-11, form metrics; SBR1
PLAN_CHECKIN_IPAD_FLOW_2026-12.md section 5).

Built from what every form already keeps (when it was sent, when the birth
date matched, when it was sent in, closed and reviewed; birth-date tries; how
it ended; whether it picked up where an earlier one stopped) and, from
2026-12-11, every change in where the iPad said the patient was
(`CheckInPlaceStep`).

One JSON object per line on stdout (a Cloud Run job's stdout lands in Cloud
Logging as `jsonPayload`):

  kind "form"      one per form: sent, started, filed, how the rest ended,
                   resumed; minutes from the birth date to sent in (median
                   and slowest tenth); the wait before the birth date (the
                   first form of a hand-off only: a later one opens when the
                   one before it is sent in); birth-date misses; hours until
                   staff reviewed it; the topics where those who stopped
                   stopped; going back.
  kind "question"  the slowest questions of each form, from the steps: how
                   often seen, median and slowest-tenth seconds, and how
                   often the iPad asked "Are you still there?" there; from
                   the iPad's event list (2026-12-11 builds), how often a
                   problem was shown there and how often it was changed from
                   "Check your answers".
  kind "summary"

Totals only: no patient, no form id, no name and no answer appears.

    manage.py report_check_in_times [--since 2026-11-20] [--form awv] [--questions 10]
"""
import datetime
import json
import math
from collections import Counter, defaultdict

from django.core.management.base import BaseCommand
from django.utils import timezone

from emr.models import CheckInPlaceStep, CheckInSession

FILED = ('submitted', 'reviewed')
OPEN = ('waiting', 'verified')
# A question needs this many timings before it is ranked.
MIN_TIMINGS = 3


def quantile(values, q):
    """Nearest rank: the value below which `q` of them fall; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def spread(values, digits=1):
    """{n, median, p90}, rounded."""
    median, p90 = quantile(values, 0.5), quantile(values, 0.9)
    return {'n': len(values),
            'median': None if median is None else round(median, digits),
            'p90': None if p90 is None else round(p90, digits)}


def _json(text):
    try:
        value = json.loads(text or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def ending(status, verified, kiosk):
    """How a form ended, in a word."""
    if status in FILED:
        return 'filed'
    if status in OPEN:
        return 'still_open'
    if status == 'cancelled':
        return {'taken_back': 'taken_back', 'replaced': 'closed_for_another_patient',
                'resent': 'sent_again'}.get(kiosk.get('closed_by'), 'cancelled')
    if status == 'paused':
        return 'paused'
    if status == 'expired':
        if kiosk.get('closed_by') == 'paused':
            return 'paused_not_resumed'
        return 'ran_out_of_time' if verified else 'never_started'
    if status == 'abandoned':
        return 'walked_away'
    if status == 'locked':
        return 'birth_date_locked'
    return status


def question_timings(steps):
    """From steps in order (session, at): seconds on each question while it
    was being worked on (state `moving`), "Are you still there?" counts, and
    how often patients went back, per form.

    A step lasts until the next step of the same form; the last step of each
    form has no end and is not timed."""
    seconds = defaultdict(list)       # (form, key) -> [seconds]
    asked = Counter()                 # (form, key) -> times asked
    back_moves = Counter()            # form -> moves back
    went_back = defaultdict(set)      # form -> forms (sessions) with a move back
    previous = None
    for step in steps:
        session_id, form_key, screen, key, number, state, at = step
        if previous is not None and previous[0] == session_id:
            _, p_form, p_screen, p_key, p_number, p_state, p_at = previous
            if p_state == 'moving' and p_screen in ('question', 'page') and p_key:
                seconds[(p_form, p_key)].append((at - p_at).total_seconds())
            if (screen in ('question', 'page') and p_screen in ('question', 'page')
                    and number is not None and p_number is not None and number < p_number):
                back_moves[form_key] += 1
                went_back[form_key].add(session_id)
        if state == 'asking' and key and (previous is None or previous[0] != session_id
                                          or previous[5] != 'asking'):
            asked[(form_key, key)] += 1
        previous = step
    return seconds, asked, back_moves, {form: len(ids) for form, ids in went_back.items()}


class Command(BaseCommand):
    help = 'Read-only report: how long the check-in forms take, how they end and where patients stop.'

    def add_arguments(self, parser):
        parser.add_argument('--since', default='2026-11-20',
                            help='Forms sent on or after this day (the check-in iPads went live 2026-11-20).')
        parser.add_argument('--form', default='', help='One form only, by key (checkin, awv, physical, …).')
        parser.add_argument('--questions', type=int, default=10, help='Slowest questions listed per form.')

    def emit(self, kind, **fields):
        fields.update(message='check_in_times_report', kind=kind)
        self.stdout.write(json.dumps(fields, default=str))

    def handle(self, *args, **options):
        day = datetime.date.fromisoformat(options['since'])
        since = timezone.make_aware(datetime.datetime.combine(day, datetime.time.min))
        sessions = CheckInSession.objects.filter(created_at__gte=since)
        steps = CheckInPlaceStep.objects.filter(at__gte=since)
        if options['form']:
            sessions = sessions.filter(form_key=options['form'])
            steps = steps.filter(form_key=options['form'])
        rows = list(sessions.order_by('id').values_list(
            'id', 'form_key', 'status', 'batch', 'created_at', 'verified_at', 'submitted_at', 'reviewed_at',
            'verify_attempts', 'kiosk_data', 'place'))

        # The first form of each hand-off is the one the birth date opened.
        first_of_batch = {}
        for row in rows:
            if row[3]:
                first_of_batch.setdefault(row[3], row[0])

        by_form = defaultdict(lambda: {
            'sent': 0, 'started': 0, 'endings': Counter(), 'resumed': 0, 'fill': [], 'wait': [],
            'misses': 0, 'forms_with_misses': 0, 'review': [], 'stopped_at': Counter(),
            'events': Counter(), 'forms_with': Counter(), 'resumed_after_pause': 0})
        by_question = Counter()           # (form, kind, key) -> count, from the iPad's events
        for (sid, form_key, status, batch, created, verified, submitted, reviewed,
             attempts, kiosk_text, place_text) in rows:
            kiosk = _json(kiosk_text)
            form = by_form[form_key]
            form['sent'] += 1
            how = ending(status, verified, kiosk)
            form['endings'][how] += 1
            if kiosk.get('resumed'):
                form['resumed'] += 1
            if kiosk.get('pauses'):
                form['resumed_after_pause'] += 1
            if verified:
                form['started'] += 1
                if not batch or first_of_batch.get(batch) == sid:
                    form['wait'].append((verified - created).total_seconds() / 60)
            if verified and submitted:
                form['fill'].append((submitted - verified).total_seconds() / 60)
            if attempts:
                form['misses'] += attempts
                form['forms_with_misses'] += 1
            if reviewed and submitted:
                form['review'].append((reviewed - submitted).total_seconds() / 3600)
            events = kiosk.get('events') if isinstance(kiosk.get('events'), list) else []
            kinds = set()
            for event in events:
                if isinstance(event, dict) and isinstance(event.get('e'), str):
                    form['events'][event['e']] += 1
                    kinds.add(event['e'])
                    if event.get('k'):
                        by_question[(form_key, event['e'], event['k'])] += 1
            form['forms_with'].update(kinds)
            if how in ('walked_away', 'ran_out_of_time', 'taken_back', 'closed_for_another_patient',
                       'paused', 'paused_not_resumed'):
                place = _json(place_text)
                form['stopped_at'][place.get('topic') or place.get('screen') or 'unknown'] += 1

        seconds, asked, back_moves, went_back = question_timings(steps.order_by('session_id', 'at', 'id')
                                                                 .values_list('session_id', 'form_key', 'screen',
                                                                              'key', 'number', 'state', 'at'))

        for form_key in sorted(by_form):
            form = by_form[form_key]
            self.emit('form', form=form_key, sent=form['sent'], started=form['started'],
                      endings=dict(form['endings']), resumed=form['resumed'],
                      resumed_after_pause=form['resumed_after_pause'],
                      minutes_to_send_in=spread(form['fill']), minutes_waiting=spread(form['wait']),
                      birth_date_misses=form['misses'], forms_with_birth_date_misses=form['forms_with_misses'],
                      hours_until_reviewed=spread(form['review']),
                      stopped_at=dict(form['stopped_at'].most_common(10)),
                      moves_back=back_moves.get(form_key, 0), forms_with_a_move_back=went_back.get(form_key, 0),
                      events=dict(form['events']), forms_with_event=dict(form['forms_with']))

        ranked = defaultdict(list)
        for (form_key, key), values in seconds.items():
            if len(values) >= MIN_TIMINGS:
                ranked[form_key].append((quantile(values, 0.5), key, values))
        for form_key in sorted(ranked):
            for median, key, values in sorted(ranked[form_key], reverse=True)[:max(0, options['questions'])]:
                self.emit('question', form=form_key, question=key, seconds=spread(values, digits=0),
                          asked_are_you_still_there=asked.get((form_key, key), 0),
                          problems_shown=by_question[(form_key, 'problem', key)],
                          changed_from_review=by_question[(form_key, 'edit', key)])

        self.emit('summary', since=day, form=options['form'] or None, forms_sent=len(rows),
                  place_steps=steps.count(), questions_timed=len(seconds))
