"""The screening module's routes (2026-11-30; SBR1
PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B).

    GET    patient/<pid>/screenings                        the six screenings, with status
    POST   patient/<pid>/screening/<s>/event               record a result, or "done elsewhere"
    POST   patient/<pid>/screening/<s>/declined            {declined: true|false, declined_on?}
    POST   patient/<pid>/screening/<s>/not-appropriate     {not_appropriate: true|false, reason?}   *
    POST   patient/<pid>/screening/<s>/plan                {next_due?, risk?, risk_factors?, risk_reason?,
                                                            risk_start_age?, risk_interval_years?,
                                                            lower_reason?}                           *
    POST   patient/<pid>/screening-risk-review             {screenings: [key, ...]}                  *
    POST   patient/<pid>/screening/<s>/todo                the next todo, dated the screening's due date
    POST   patient/<pid>/screening/<s>/note                {text, client_uuid?}
    POST   patient/<pid>/screening/<s>/ordered             {ordered: true|false, ordered_on?, test_type?}
    POST   patient/<pid>/screening-event/<id>/document     {document_id, performed_on?, result?, result_detail?}
    DELETE patient/<pid>/screening-event/<id>/document     unlinks the report
    POST   patient/<pid>/screening/<s>/records-request     {recipient_id, event_id?, client_uuid?, remember_for_id?}
    POST   patient/<pid>/screening/<s>/records-request/no-record   {request_id}

    * physicians and mid-levels only (owner decisions 8, 9 and 17; risk and its
      factors confirmed 2026-11-30).

Rules, each load-bearing:

  * **Staff only**, on a chart the caller may open (`requires_patient_access`,
    which refuses before anything else). Every refusal is JSON, and never
    403: the app reads 403 as signed out. A patient on their own chart gets
    JSON 404, as for any route that is staff's.
  * **Nothing about a screening is stored in the app**: the Mac reads this
    list, like Office and fax review. Every write answers with the
    screening's new state, and moves the chart's stamp so an open chart on
    another Mac reads it again.
  * **The status is worked out on every read** (`emr.screening.status`),
    never stored: it changes with the calendar.
  * **A report must be this chart's own document**, and a document that has
    since left the chart is no longer shown (`document_id` null,
    `document_moved` true), so an answer never names another chart's file.
  * A retried write with the same `client_uuid` returns the first row; a
    key another chart holds is refused (409 `client_uuid_reused`).
  * `SCREENING_ENABLED` is off unless set: the list answers
    `enabled: false` and every write 503 `screening_disabled`.
  * Each screening lists its **open orders** (`open_todos`, from
    `emr.screening_todos.open_orders`): the chart's open todos that stand for
    it (the nightly job's own, one whose words name it, or the old colon
    module's), each saying whether it `blocks` a new reminder. The app reads
    them for the ghost rows and for asking what happened when a screening
    todo is checked off (2026-12-02).
  * **The diabetic eye exam** (rules version 2, 2026-12-03) is listed only
    while `SCREENING_DIABETIC_EYE_ENABLED` is on and only for a chart with an
    active diabetes problem (`emr.screening_diabetes`); `patient` names those
    problems (`diabetes_problem_ids`, the one its todo goes on first), so the
    app can show the same row on the diabetes problem's page. Switched off,
    its routes answer 404 `unknown_screening`, as for any key not in use.
  * **Risk** (2026-12-15, `emr.screening_risk`): the plan route takes the
    reason and any hand-set start age or interval; every change and every
    yearly review is a `ScreeningRiskChange` row of its own per screening.
    Lowering high risk needs `lower_reason`. A body without `risk_reason` at
    all is an app from before this: it may still set and lower risk as it
    did, and the history says no reason was asked.
  * **A plan for every screening** (2026-12-15): `plan_state` says whether
    the next action is arranged (`screening_todos.plan_state`). Changing the
    risk or the next due date moves the screening's own open todo with it;
    recording a test does not (the todo it answers is about to be checked
    off).
  * Each screening carries a **records** section (2026-12-03,
    `emr.records_requests`): whether the test that counts needs a report,
    a chart document that may be it, where to ask, and the requests sent.
    `records` is null while `RECORDS_REQUESTS_ENABLED` is off, and the two
    request routes answer 503 `records_requests_disabled`. Linking a report
    (a recorded result with a document, or a report linked to a test)
    answers that screening's open requests.
"""
import datetime
import json
import logging
import uuid

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from emr import records_requests
from emr import screening as rules
from emr import screening_check_in, screening_diabetes, screening_orders, screening_risk, screening_todos
from emr import smoking as smoking_record
from emr.models import (Document, FaxRecipient, Problem, ScreeningEvent, ScreeningNote, ScreeningPlan,
                        ScreeningRecordsRequest, ScreeningRiskChange, UserProfile)
from emr.problem_authentication import apply_problem_authentication
from problems_app.operations import add_problem_activity

from . import views as api
from .views import requires_patient_access, touches_patient_stamp

LOGGER = logging.getLogger('smallbrain.screening')

DECIDERS = ('physician', 'mid-level')
MAX_NOTE = 10000
MAX_RISK_FACTORS = 2000
EARLIEST = datetime.date(1900, 1, 1)


class _Refusal(Exception):
    def __init__(self, error, status=400, **extra):
        super().__init__(error)
        self.response = JsonResponse(dict({'error': error}, **extra), status=status)


def _refuse(error, status, **extra):
    return JsonResponse(dict({'error': error}, **extra), status=status)


def _log(event, request, **fields):
    LOGGER.info(json.dumps(dict(event=event, user_id=request.user.id,
                                serviceContext={'service': 'smallbrain-api'}, **fields)))


def _gate(request, methods, deciders=False):
    if request.method not in methods:
        return _refuse('%s required' % ' or '.join(methods), 405)
    role = api._role_of(request.user)
    if role not in api._SEARCH_STAFF_ROLES:
        return _refuse('not_found', 404)
    if not rules.enabled():
        return _refuse('screening_disabled', 503)
    if deciders and role not in DECIDERS:
        return _refuse('physicians_and_mid_levels_only', 404)
    return None


def _body(request):
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        raise _Refusal('invalid_json')
    if not isinstance(body, dict):
        raise _Refusal('invalid_json')
    return body


def _screening(key):
    if not rules.is_in_use(key):
        raise _Refusal('unknown_screening', 404)
    return key


def _today():
    return timezone.localdate()


def _date(value, field, latest=None):
    if not isinstance(value, str):
        raise _Refusal('bad_date', field=field)
    try:
        day = datetime.date.fromisoformat(value.strip())
    except ValueError:
        raise _Refusal('bad_date', field=field)
    if day < EARLIEST:
        raise _Refusal('bad_date', field=field)
    if latest is not None and day > latest:
        raise _Refusal('date_in_future', field=field)
    return day


def _civil_dob(profile):
    """The chart's date of birth as the app reads it (see check_in._civil_dob)."""
    if profile is None or profile.date_of_birth is None:
        return None
    return profile.date_of_birth.astimezone(datetime.timezone.utc).date()


def _patient_facts(patient_id):
    profile = UserProfile.objects.filter(user_id=patient_id).first()
    return _civil_dob(profile), (profile.sex if profile else '') or ''


def _client_uuid(body, model, patient_id):
    """-> (key or None, the row this chart already holds under it or None)."""
    raw = body.get('client_uuid')
    if raw in (None, ''):
        return None, None
    try:
        key = uuid.UUID(str(raw))
    except ValueError:
        raise _Refusal('bad_client_uuid')
    if api._key_held_by_another_chart(model, key, patient_id, 'patient_id'):
        raise _Refusal('client_uuid_reused', 409)
    return key, model.objects.filter(client_uuid=key).first()


def _chart_document(patient_id, document_id):
    if isinstance(document_id, bool):
        raise _Refusal('document_not_on_chart', 404)
    try:
        document_id = int(document_id)
    except (TypeError, ValueError):
        raise _Refusal('document_not_on_chart', 404)
    document = Document.objects.filter(id=document_id, patient_id=patient_id).first()
    if document is None:
        raise _Refusal('document_not_on_chart', 404)
    return document


def _plan_for_update(patient_id, key):
    """The plan row, locked; made the first time anything is decided."""
    try:
        with transaction.atomic():
            ScreeningPlan.objects.get_or_create(patient_id=patient_id, screening=key)
    except IntegrityError:
        pass  # made by a concurrent request: lock it below
    return ScreeningPlan.objects.select_for_update().get(patient_id=patient_id, screening=key)


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------

def _name(user):
    if user is None:
        return ''
    return user.get_full_name() or user.username


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return api._iso_z(value.astimezone(datetime.timezone.utc))
    return value.isoformat()


def event_json(event, patient_id):
    document = event.document if event.document_id else None
    on_chart = document is not None and document.patient_id == int(patient_id)
    return {
        'id': event.id,
        'screening': event.screening,
        'test_type': event.test_type,
        'test_name': rules.TEST_NAMES.get(event.test_type, 'test (type not stated)'),
        'performed_on': _iso(event.performed_on),
        'reported_range': event.reported_range,
        'reported_place': event.reported_place,
        'result': event.result,
        'result_detail': event.result_detail,
        'note': event.note,
        'source': event.source,
        'patient_reported': event.source == 'patient' and not on_chart,
        'document_id': document.id if on_chart else None,
        'document_name': (document.document_name or '') if on_chart else '',
        'document_moved': document is not None and not on_chart,
        'check_in_session_id': event.check_in_session_id,
        'entered_by_name': _name(event.entered_by),
        'entered_at': _iso(event.entered_at),
        'client_uuid': str(event.client_uuid) if event.client_uuid else None,
    }


def note_json(note):
    return {
        'id': note.id,
        'screening': note.screening,
        'text': note.text,
        'source': note.source,
        'author_name': _name(note.author),
        'created_at': _iso(note.created_at),
        'client_uuid': str(note.client_uuid) if note.client_uuid else None,
    }


def plan_json(plan):
    if plan is None:
        return None
    return {
        'risk': plan.risk,
        'risk_set_by_name': _name(plan.risk_set_by),
        'risk_set_at': _iso(plan.risk_set_at),
        'risk_factors': plan.risk_factors,
        'risk_reason': plan.risk_reason,
        # What a person set by hand; null means "from the table". The numbers
        # in force are the screening's `risk` section.
        'risk_start_age': plan.risk_start_age,
        'risk_interval_years': plan.risk_interval_years,
        'next_due': _iso(plan.next_due),
        'next_due_set_by_name': _name(plan.next_due_set_by),
        'next_due_set_at': _iso(plan.next_due_set_at),
        'declined_on': _iso(plan.declined_on),
        'declined_by_name': _name(plan.declined_by),
        'not_appropriate': plan.not_appropriate_at is not None,
        'not_appropriate_at': _iso(plan.not_appropriate_at),
        'not_appropriate_by_name': _name(plan.not_appropriate_by),
        'not_appropriate_reason': plan.not_appropriate_reason,
        'ordered_on': _iso(plan.ordered_on),
        'ordered_by_name': _name(plan.ordered_by),
        'rule_version': plan.rule_version,
        'updated_at': _iso(plan.updated_at),
    }


def risk_change_json(row):
    why = screening_risk.reason(row.screening, row.risk_reason)
    return {'id': row.id, 'kind': row.kind, 'risk': row.risk, 'reason': row.risk_reason,
            'reason_label': why.label if why else '', 'risk_factors': row.risk_factors,
            'start_age': row.start_age, 'interval_years': row.interval_years, 'note': row.note,
            'by_name': _name(row.changed_by), 'at': _iso(row.changed_at)}


def risk_json(key, plan, changes):
    """The screening's risk as it stands, or None where there is none to set
    (lung: smoking history decides it)."""
    if not screening_risk.has_control(key):
        return None
    schedule = screening_risk.schedule(key, plan)
    why = schedule.reason if schedule else None
    start = schedule.start_age if schedule else None
    if schedule and start is None and why is None:
        start = rules.RULES[key].high_risk_min_age
    return {
        'level': screening_risk.HIGH if schedule else screening_risk.AVERAGE,
        'reason': why.key if why else '',
        'reason_label': why.label if why else '',
        'detail': plan.risk_factors if schedule else '',
        'start_age': start,
        'start_by_hand': bool(schedule and schedule.start_by_hand),
        'interval_years': schedule.years if schedule else None,
        'interval_by_hand': bool(schedule and schedule.years_by_hand),
        'changes': [risk_change_json(row) for row in changes[:5]],
    }


def rule_json(rule):
    return {
        'population': rule.population(),
        'intervals': [{'test_type': test, 'test_name': rules.TEST_NAMES[test],
                       'years': None if years == rules.ONCE else years, 'once': years == rules.ONCE}
                      for test, years in rule.intervals.items()],
        'code': rule.code,
        'source': rule.source,
        'url': rule.url,
        'aafp': rule.aafp,
        'note': rule.note,
        # This screening's words for a result ("no retinopathy" for normal),
        # and the years a normal or abnormal test covers when that differs
        # from the test's interval (2026-12-03); empty / null otherwise.
        # Prostate (2026-12-07): "due" is a conversation, not an order; a
        # high-risk patient starts at this age; the nightly job makes no todo.
        'shared_decision': rule.shared_decision,
        'high_risk_min_age': rule.high_risk_min_age,
        'automatic_todo': rule.automatic_todo,
        'result_words': dict(rule.result_words or {}),
        'normal_years': rule.normal_years,
        'abnormal_years': rule.abnormal_years,
        # What Mark as Ordered offers, with the todo it makes (2026-12-15).
        'order_tests': [{'test_type': test, 'title': screening_orders.ORDER_TITLES[test]}
                        for test in screening_orders.order_tests(rule.key)],
        'risk_reasons': [{'key': r.key, 'label': r.label, 'start_age': r.start_age, 'years': r.years,
                          'ask_years': r.ask_years, 'hint': r.hint}
                         for r in screening_risk.REASONS.get(rule.key, ())],
    }


def _screening_json(key, verdict, plan, events, notes, patient_id, today, orders=(), records=None,
                     risk_changes=()):
    rule = rules.RULES[key]
    due = verdict.due_on
    asked = bool(records) and any(r.get('status') in (ScreeningRecordsRequest.SENDING, ScreeningRecordsRequest.SENT)
                                  for r in records.get('requests', ()))
    differs = screening_todos.differing_order(verdict, orders, today)
    return {
        'screening': key,
        'title': rule.title,
        'status': verdict.status,
        'applies': verdict.applies,
        'due_on': _iso(due),
        'due_basis': verdict.basis,
        'days_overdue': (today - due).days if due is not None and due < today else 0,
        'reason': verdict.reason,
        'missing': list(verdict.missing),
        'last_event_id': verdict.last.id if verdict.last is not None else None,
        'covering_event_id': verdict.covering.id if verdict.covering is not None else None,
        'plan': plan_json(plan),
        'plan_state': screening_todos.plan_state(verdict, orders, asked),
        # An open todo a person dated well away from the due date, or null.
        'differing_todo_id': differs.todo_id if differs else None,
        'risk': risk_json(key, plan, list(risk_changes)),
        'events': [event_json(e, patient_id) for e in events],
        'notes': [note_json(n) for n in notes],
        'open_todos': [order.as_json() for order in orders],
        'records': records,
        'rule': rule_json(rule),
    }


def patient_screenings(patient_id, only=None, today=None):
    """-> (the screenings' JSON in rule order, the facts they were worked out
    from). `only` limits it to one screening."""
    today = today or _today()
    birth_date, sex = _patient_facts(patient_id)
    smoking = screening_check_in.smoking_history(patient_id)
    keys = [only] if only else list(rules.enabled_screenings())
    diabetes = (screening_diabetes.diabetes_problems([patient_id]).get(int(patient_id), [])
                if rules.DIABETIC_EYE in keys else [])
    plans = {p.screening: p for p in ScreeningPlan.objects.filter(patient_id=patient_id, screening__in=keys)
             .select_related('risk_set_by', 'next_due_set_by', 'declined_by', 'not_appropriate_by', 'ordered_by')}
    events, notes = {k: [] for k in keys}, {k: [] for k in keys}
    for event in (ScreeningEvent.objects.filter(patient_id=patient_id, screening__in=keys)
                  .select_related('document', 'entered_by').order_by('-performed_on', '-id')):
        events[event.screening].append(event)
    for note in (ScreeningNote.objects.filter(patient_id=patient_id, screening__in=keys)
                 .select_related('author').order_by('-created_at', '-id')):
        notes[note.screening].append(note)
    changes = {k: [] for k in keys}
    for row in (ScreeningRiskChange.objects.filter(patient_id=patient_id, screening__in=keys)
                .select_related('changed_by').order_by('-changed_at', '-id')):
        changes[row.screening].append(row)
    orders = screening_todos.open_orders([patient_id], today).get(int(patient_id), {})
    with_records = records_requests.enabled()
    asked = {k: [] for k in keys}
    if with_records:
        for req in (ScreeningRecordsRequest.objects.filter(patient_id=patient_id, screening__in=keys)
                    .select_related('transmission', 'requested_by', 'closed_by')
                    .order_by('-created_at', '-id')):
            asked[req.screening].append(req)
    rows = []
    for key in keys:
        verdict = rules.status(key, today, birth_date=birth_date, sex=sex, smoking=smoking,
                               plan=plans.get(key), events=events[key],
                               diabetes=screening_diabetes.since(diabetes))
        if key == rules.DIABETIC_EYE and verdict.status == rules.DOES_NOT_APPLY and not only:
            continue        # listed only for patients with diabetes
        records = (records_requests.records_json(patient_id, key, verdict.covering, asked[key])
                   if with_records else None)
        rows.append(_screening_json(key, verdict, plans.get(key), events[key], notes[key], patient_id, today,
                                    orders=orders.get(key, ()), records=records, risk_changes=changes[key]))
    facts = {
        'age': rules.age_on(birth_date, today),
        'sex': sex,
        'smoking': {'status': smoking.status, 'pack_years': smoking.pack_years,
                    'quit_year': smoking.quit_year, 'from': smoking.source,
                    'words': (smoking_record.words(smoking.status, smoking.pack_years, smoking.quit_year)
                              if smoking.status else '')},
        # The chart's active diabetes problems, the one an eye-exam todo goes
        # on first; empty while the eye exam is switched off.
        'diabetes_problem_ids': [p.problem_id for p in diabetes],
    }
    return rows, facts


def _verdict(patient_id, key):
    """-> (status, plan) of one screening, now."""
    birth_date, sex = _patient_facts(patient_id)
    diabetes = (screening_diabetes.diabetes_problems([patient_id]).get(int(patient_id), [])
                if key == rules.DIABETIC_EYE else [])
    plan = ScreeningPlan.objects.filter(patient_id=patient_id, screening=key).first()
    return rules.status(
        key, _today(), birth_date=birth_date, sex=sex, smoking=screening_check_in.smoking_history(patient_id),
        plan=plan, events=list(ScreeningEvent.objects.filter(patient_id=patient_id, screening=key)),
        diabetes=screening_diabetes.since(diabetes)), plan


def _host_problem(patient_id, key):
    """The problem a screening's todo goes on: the diabetes problem for the
    eye exam, Fit and well for the rest."""
    if key == rules.DIABETIC_EYE:
        found = screening_diabetes.diabetes_problems([patient_id]).get(int(patient_id), [])
        return found[0].problem_id if found else None
    return (Problem.objects.filter(patient_id=patient_id, concept_id=screening_todos.FIT_AND_WELL)
            .order_by('-is_active', 'id').values_list('id', flat=True).first())


#: The app saves each choice as it is made; the pieces of one sitting by one
#: person ("close relative", then "father dx 58") are one entry in the history.
SAME_SITTING = datetime.timedelta(minutes=10)


def _save_risk_row(row):
    """Keep a 'set' row, in place of the same person's of minutes ago."""
    last = (ScreeningRiskChange.objects.filter(patient_id=row.patient_id, screening=row.screening)
            .order_by('-changed_at', '-id').first())
    if (row.kind == 'set' and last is not None and last.kind == 'set'
            and last.changed_by_id == row.changed_by_id and row.changed_at - last.changed_at < SAME_SITTING):
        row.id = last.id
    row.save()


def _risk_row(patient_id, key, plan, kind, user, now, note=''):
    schedule = screening_risk.schedule(key, plan)
    return ScreeningRiskChange(
        patient_id=patient_id, screening=key, kind=kind, risk=plan.risk if plan else screening_risk.AVERAGE,
        risk_reason=plan.risk_reason if plan else '', risk_factors=plan.risk_factors if schedule else '',
        start_age=schedule.start_age if schedule else None, interval_years=schedule.years if schedule else None,
        note=note, changed_by=user, changed_at=now)


def _whole(value, field, low, high):
    """A whole number in range, or None for an empty one (back to the table)."""
    if value in (None, ''):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _Refusal('bad_value', field=field)
    return value


def _one(patient_id, key, **extra):
    rows, _ = patient_screenings(patient_id, only=key)
    return JsonResponse(dict({'success': True, 'screening': rows[0]}, **extra))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_smoking_history(request, patient_id):
    """POST {status: never|former|current, pack_years?, quit_year?} -> the
    chart's smoking history, set once for every screening that reads it
    (lung, aortic aneurysm), and a "Tobacco" line in My Story's Behaviors.
    Any staff role (owner, 2026-12-07). Answers with the whole list, since
    more than one screening can move."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    try:
        body = _body(request)
        patient = UserProfile.objects.select_related('user').filter(user_id=patient_id).first()
        if patient is None:
            raise _Refusal('not_found', 404)
        try:
            row, in_my_story = smoking_record.set_history(
                patient.user, request.user, body.get('status'), body.get('pack_years'), body.get('quit_year'))
        except smoking_record.Refused as refused:
            raise _Refusal(refused.error)
    except _Refusal as refused:
        return refused.response
    _log('smoking_history_set', request, patient_id=int(patient_id), status=row.status,
         in_my_story=in_my_story)
    rows, facts = patient_screenings(patient_id)
    return JsonResponse({'success': True, 'patient': facts, 'screenings': rows, 'in_my_story': in_my_story})


@csrf_exempt
@login_required
@requires_patient_access
def mobile_patient_screenings(request, patient_id):
    """GET -> every screening for the chart, each with its status, plan,
    tests and notes. Read-only."""
    if request.method != 'GET':
        return _refuse('GET required', 405)
    if api._role_of(request.user) not in api._SEARCH_STAFF_ROLES:
        return _refuse('not_found', 404)
    if not rules.enabled():
        return JsonResponse({'success': True, 'enabled': False, 'screenings': []})
    today = _today()
    if records_requests.enabled():
        records_requests.refresh_open_faxes(patient_id)
    rows, facts = patient_screenings(patient_id, today=today)
    launched = screening_todos.launched_on()
    return JsonResponse({'success': True, 'enabled': True, 'rule_version': rules.RULE_VERSION,
                         'today': today.isoformat(), 'launched_on': launched.isoformat() if launched else None,
                         'patient': facts, 'screenings': rows})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_record(request, patient_id, screening):
    """POST {test_type, performed_on, result?, result_detail?, note?,
    document_id?, client_uuid?} -> a test done: a result, a report, or "done
    elsewhere" with its date. With a chart document it is a report; without,
    staff's entry."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        client_uuid, existing = _client_uuid(body, ScreeningEvent, patient_id)
        if existing is not None:
            if existing.screening != key:
                raise _Refusal('client_uuid_reused', 409)
            return _one(patient_id, key, already=True, event=event_json(existing, patient_id))
        test_type = body.get('test_type') or ''
        if not isinstance(test_type, str) or (test_type and rules.TEST_SCREENING.get(test_type) != key):
            raise _Refusal('bad_test_type')
        performed_on = _date(body.get('performed_on'), 'performed_on', latest=_today())
        birth_date, _ = _patient_facts(patient_id)
        if birth_date is not None and performed_on < birth_date:
            raise _Refusal('before_birth', field='performed_on')
        result = body.get('result') or rules.NOT_STATED
        if result not in rules.RESULTS:
            raise _Refusal('bad_result')
        detail = body.get('result_detail') or ''
        note = body.get('note') or ''
        if not isinstance(detail, str) or not isinstance(note, str) or len(note) > MAX_NOTE:
            raise _Refusal('bad_text')
        document = None
        if body.get('document_id') not in (None, ''):
            document = _chart_document(patient_id, body.get('document_id'))
    except _Refusal as refused:
        return refused.response

    try:
        with transaction.atomic():
            event = ScreeningEvent.objects.create(
                patient_id=patient_id, screening=key, test_type=test_type, performed_on=performed_on,
                result=result, result_detail=detail.strip()[:255], note=note.strip(),
                source='report' if document else 'staff', document=document,
                entered_by=request.user, client_uuid=client_uuid)
    except IntegrityError:
        existing = ScreeningEvent.objects.filter(client_uuid=client_uuid).first() if client_uuid else None
        if existing is None or existing.patient_id != int(patient_id):
            return _refuse('client_uuid_reused', 409)
        return _one(patient_id, key, already=True, event=event_json(existing, patient_id))
    _log('screening_event_recorded', request, patient_id=int(patient_id), screening=key,
         event_id=event.id, test_type=test_type, result=result, document_id=event.document_id)
    if document is not None:
        records_requests.answered(patient_id, key, document, request.user)
    return _one(patient_id, key, already=False, event=event_json(event, patient_id))


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_declined(request, patient_id, screening):
    """POST {declined: true, declined_on?} -> the patient declined (due again
    12 months later); {declined: false} takes it back."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        declined = body.get('declined', True)
        if not isinstance(declined, bool):
            raise _Refusal('bad_value', field='declined')
        day = None
        if declined:
            raw = body.get('declined_on')
            day = _date(raw, 'declined_on', latest=_today()) if raw not in (None, '') else _today()
    except _Refusal as refused:
        return refused.response

    with transaction.atomic():
        if not declined and not ScreeningPlan.objects.filter(patient_id=patient_id, screening=key).exists():
            return _one(patient_id, key, changed=False)
        plan = _plan_for_update(patient_id, key)
        plan.declined_on = day
        plan.declined_by = request.user if declined else None
        plan.rule_version = rules.RULE_VERSION
        plan.save()
    _log('screening_declined' if declined else 'screening_decline_undone', request,
         patient_id=int(patient_id), screening=key)
    return _one(patient_id, key, changed=True)


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_not_appropriate(request, patient_id, screening):
    """POST {not_appropriate: true, reason?} -> stops the screening until
    undone ({not_appropriate: false}). Physicians and mid-levels only."""
    refusal = _gate(request, ('POST',), deciders=True)
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        stop = body.get('not_appropriate', True)
        if not isinstance(stop, bool):
            raise _Refusal('bad_value', field='not_appropriate')
        reason = body.get('reason') or ''
        if not isinstance(reason, str) or len(reason) > 255:
            raise _Refusal('bad_text', field='reason')
    except _Refusal as refused:
        return refused.response

    with transaction.atomic():
        if not stop and not ScreeningPlan.objects.filter(patient_id=patient_id, screening=key).exists():
            return _one(patient_id, key, changed=False)
        plan = _plan_for_update(patient_id, key)
        plan.not_appropriate_at = timezone.now() if stop else None
        plan.not_appropriate_by = request.user if stop else None
        plan.not_appropriate_reason = reason.strip() if stop else ''
        plan.rule_version = rules.RULE_VERSION
        plan.save()
    _log('screening_not_appropriate' if stop else 'screening_not_appropriate_undone', request,
         patient_id=int(patient_id), screening=key)
    return _one(patient_id, key, changed=True)


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_plan(request, patient_id, screening):
    """POST any of {next_due: date or null, risk: 'normal'|'high',
    risk_factors: text, risk_reason: key, risk_start_age / risk_interval_years:
    whole number or null, lower_reason: text} -> the physician's decisions. A
    next due date holds until a test performed after today; null takes it
    back. Lowering high risk needs a reason. The screening's own open todo
    moves with the new due date. Physicians and mid-levels only."""
    refusal = _gate(request, ('POST',), deciders=True)
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        if not any(k in body for k in ('next_due', 'risk', 'risk_factors', 'risk_reason', 'risk_start_age',
                                       'risk_interval_years')):
            raise _Refusal('nothing_to_change')
        changes = {}
        if 'next_due' in body:
            raw = body['next_due']
            changes['next_due'] = None if raw in (None, '') else _date(
                raw, 'next_due', latest=rules.add_years(_today(), 50))
        if 'risk' in body:
            if body['risk'] not in ('normal', 'high'):
                raise _Refusal('bad_value', field='risk')
            changes['risk'] = body['risk']
        if 'risk_factors' in body:
            text = body['risk_factors'] or ''
            if not isinstance(text, str) or len(text) > MAX_RISK_FACTORS:
                raise _Refusal('bad_text', field='risk_factors')
            changes['risk_factors'] = text.strip()
        if 'risk_reason' in body:
            why = body['risk_reason'] or ''
            if not isinstance(why, str) or (why and screening_risk.reason(key, why) is None):
                raise _Refusal('bad_value', field='risk_reason')
            changes['risk_reason'] = why
        if 'risk_start_age' in body:
            changes['risk_start_age'] = _whole(body['risk_start_age'], 'risk_start_age',
                                               screening_risk.MIN_START_AGE, screening_risk.MAX_START_AGE)
        if 'risk_interval_years' in body:
            changes['risk_interval_years'] = _whole(body['risk_interval_years'], 'risk_interval_years',
                                                    screening_risk.MIN_YEARS, screening_risk.MAX_YEARS)
        lower_reason = body.get('lower_reason') or ''
        if not isinstance(lower_reason, str) or len(lower_reason) > 255:
            raise _Refusal('bad_text', field='lower_reason')
        if changes.get('risk') == 'high' and 'risk_reason' in body:
            why = screening_risk.reason(key, changes['risk_reason'])
            if why is None:
                raise _Refusal('risk_reason_required', field='risk_reason')
            if why.key == screening_risk.OTHER and not changes.get('risk_factors'):
                raise _Refusal('risk_detail_required', field='risk_factors')
            if why.ask_years and not changes.get('risk_interval_years') and not changes.get('next_due'):
                raise _Refusal('interval_required', field='risk_interval_years')
    except _Refusal as refused:
        return refused.response

    now = timezone.now()
    with transaction.atomic():
        plan = _plan_for_update(patient_id, key)
        was_high = plan.risk == screening_risk.HIGH
        lowering = was_high and changes.get('risk') == screening_risk.AVERAGE
        if lowering and 'risk_reason' in body and not lower_reason.strip():
            return _refuse('lower_reason_required', 400, field='lower_reason')
        before = (plan.risk, plan.risk_reason, plan.risk_factors, plan.risk_start_age, plan.risk_interval_years)
        if 'next_due' in changes:
            plan.next_due = changes['next_due']
            plan.next_due_set_by = request.user if changes['next_due'] else None
            plan.next_due_set_at = now if changes['next_due'] else None
        if 'risk' in changes:
            # Editing the schedule of a patient already at high risk keeps the
            # day it was set: that day is their due date while no test is on
            # record, and an edit must not make an overdue screening due today.
            if changes['risk'] != plan.risk or plan.risk_set_at is None:
                plan.risk_set_at = now
            plan.risk = changes['risk']
            plan.risk_set_by = request.user
        for field in ('risk_factors', 'risk_reason', 'risk_start_age', 'risk_interval_years'):
            if field in changes:
                setattr(plan, field, changes[field])
        if plan.risk != screening_risk.HIGH:
            plan.risk_reason, plan.risk_start_age, plan.risk_interval_years = '', None, None
        plan.rule_version = rules.RULE_VERSION
        plan.save()
        after = (plan.risk, plan.risk_reason, plan.risk_factors, plan.risk_start_age, plan.risk_interval_years)
        if screening_risk.has_control(key) and after != before and (was_high or plan.risk == screening_risk.HIGH):
            note = lower_reason.strip() or 'No reason asked (older app).' if lowering else ''
            _save_risk_row(_risk_row(patient_id, key, plan, 'lowered' if lowering else 'set', request.user, now, note))
        verdict, _ = _verdict(patient_id, key)
        moved = screening_todos.follow(patient_id, key, verdict.due_on, plan, request.user, _today(),
                                       why=verdict.reason.rstrip('.'))
    _log('screening_plan_changed', request, patient_id=int(patient_id), screening=key, fields=sorted(changes),
         todos_moved=len(moved))
    return _one(patient_id, key, changed=True, moved_todo_ids=moved)


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_risk_review(request, patient_id):
    """POST {screenings: [key, ...]} -> the caller looked at these risks and
    left them as they are: one dated row per screening. Answers with the whole
    list. Physicians and mid-levels only."""
    refusal = _gate(request, ('POST',), deciders=True)
    if refusal:
        return refusal
    try:
        keys = _body(request).get('screenings')
        if not isinstance(keys, list) or not keys or len(keys) > len(rules.RULES):
            raise _Refusal('screenings_required')
        for key in keys:
            if not isinstance(key, str) or not screening_risk.has_control(_screening(key)):
                raise _Refusal('unknown_screening', 404)
    except _Refusal as refused:
        return refused.response
    keys, now = list(dict.fromkeys(keys)), timezone.now()
    with transaction.atomic():
        plans = {p.screening: p for p in ScreeningPlan.objects.filter(patient_id=patient_id, screening__in=keys)}
        ScreeningRiskChange.objects.bulk_create(
            [_risk_row(patient_id, key, plans.get(key), 'reviewed', request.user, now) for key in keys])
    _log('screening_risk_reviewed', request, patient_id=int(patient_id), screenings=keys)
    rows, facts = patient_screenings(patient_id)
    return JsonResponse({'success': True, 'patient': facts, 'screenings': rows})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_todo(request, patient_id, screening):
    """POST -> the screening's next todo, dated its due date (today when that
    has passed), on Fit and well (the eye exam: the diabetes problem), tagged
    to no one until the nightly job tags it 30 days ahead. One open todo per
    screening: a second press answers `already` with the one there is. Any
    staff role."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    try:
        key = _screening(screening)
    except _Refusal as refused:
        return refused.response
    today = _today()
    with transaction.atomic():
        _plan_for_update(patient_id, key)       # one press at a time
        verdict, plan = _verdict(patient_id, key)
        held = [o for o in screening_todos.open_orders([patient_id], today)[int(patient_id)][key] if o.blocks]
        if held:
            return _one(patient_id, key, already=True, todo_id=held[0].todo_id)
        if verdict.due_on is None or verdict.applies is False:
            return _refuse('no_due_date', 409)
        problem_id = _host_problem(patient_id, key)
        if problem_id is None:
            return _refuse('no_fit_and_well', 409)
        todo = screening_todos.add_planned(patient_id, key, max(verdict.due_on, today), plan, problem_id,
                                           request.user)
        add_problem_activity(todo.problem, request.user, 'Added todo: %s' % todo.todo)
        apply_problem_authentication(request, todo.problem, non_physician_clears=True)
    _log('screening_todo_planned', request, patient_id=int(patient_id), screening=key, todo_id=todo.id)
    return _one(patient_id, key, already=False, todo_id=todo.id)


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_note(request, patient_id, screening):
    """POST {text, client_uuid?} -> a note on the screening."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        client_uuid, existing = _client_uuid(body, ScreeningNote, patient_id)
        if existing is not None:
            return _one(patient_id, key, already=True, note=note_json(existing))
        text = body.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_NOTE:
            raise _Refusal('text_required')
    except _Refusal as refused:
        return refused.response

    try:
        with transaction.atomic():
            note = ScreeningNote.objects.create(patient_id=patient_id, screening=key, text=text.strip(),
                                                source='staff', author=request.user, client_uuid=client_uuid)
    except IntegrityError:
        existing = ScreeningNote.objects.filter(client_uuid=client_uuid).first() if client_uuid else None
        if existing is None or existing.patient_id != int(patient_id):
            return _refuse('client_uuid_reused', 409)
        return _one(patient_id, key, already=True, note=note_json(existing))
    _log('screening_note_added', request, patient_id=int(patient_id), screening=key, note_id=note.id)
    return _one(patient_id, key, already=False, note=note_json(note))


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_ordered(request, patient_id, screening):
    """POST {ordered: true, ordered_on?} -> an order is out: the screening
    shows "ordered", and no new reminder comes until a result arrives or 90
    days pass; {ordered: false} takes it back. Any staff role: the person who
    checks off a screening todo with "ordered" is often not the one who
    signed the order (SBR1 plan, "Todos").

    With `test_type` (Mark as Ordered on the screening's row, 2026-12-15) the
    order's own todo is made too (`screening_todos.place_order`). Without it
    (the check-off, whose todo was the order; an older app) nothing is made."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        ordered = body.get('ordered', True)
        if not isinstance(ordered, bool):
            raise _Refusal('bad_value', field='ordered')
        day = None
        if ordered:
            raw = body.get('ordered_on')
            day = _date(raw, 'ordered_on', latest=_today()) if raw not in (None, '') else _today()
        test_type = body.get('test_type') if ordered else None
        if test_type is not None and test_type not in screening_orders.order_tests(key):
            raise _Refusal('bad_test_type')
    except _Refusal as refused:
        return refused.response

    problem_id, todo_id, todo_outcome = None, None, None
    with transaction.atomic():
        if test_type:
            problem_id = _host_problem(patient_id, key)
            if problem_id is None:
                return _refuse('no_fit_and_well', 409)
        if not ordered and not ScreeningPlan.objects.filter(patient_id=patient_id, screening=key).exists():
            return _one(patient_id, key, changed=False)
        plan = _plan_for_update(patient_id, key)
        plan.ordered_on = day
        plan.ordered_by = request.user if ordered else None
        plan.rule_version = rules.RULE_VERSION
        plan.save()
        if test_type:
            title = screening_orders.order_title(
                test_type, plan.risk_reason if plan.risk == screening_risk.HIGH else '')
            todo_id, todo_outcome = screening_todos.place_order(
                patient_id, key, title, plan, problem_id, request.user, _today())
            if todo_outcome == 'made':
                problem = Problem.objects.get(id=problem_id)
                add_problem_activity(problem, request.user, 'Added todo: %s' % title)
                apply_problem_authentication(request, problem, non_physician_clears=True)
    _log('screening_ordered' if ordered else 'screening_order_undone', request,
         patient_id=int(patient_id), screening=key, todo_id=todo_id, todo=todo_outcome)
    if todo_id is None:
        return _one(patient_id, key, changed=True)
    return _one(patient_id, key, changed=True, todo_id=todo_id, todo_outcome=todo_outcome)


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_event_document(request, patient_id, event_id):
    """POST {document_id, performed_on?, result?, result_detail?} -> the
    report for a test, with the date it gives (the document's date is the
    app's suggestion; the patient's range is replaced). DELETE unlinks it."""
    refusal = _gate(request, ('POST', 'DELETE'))
    if refusal:
        return refusal
    try:
        event = ScreeningEvent.objects.filter(id=event_id, patient_id=patient_id).first()
        if event is None:
            raise _Refusal('not_found', 404)
        changes = {}
        if request.method == 'POST':
            body = _body(request)
            changes['document'] = _chart_document(patient_id, body.get('document_id'))
            if body.get('performed_on') not in (None, ''):
                day = _date(body['performed_on'], 'performed_on', latest=_today())
                birth_date, _ = _patient_facts(patient_id)
                if birth_date is not None and day < birth_date:
                    raise _Refusal('before_birth', field='performed_on')
                changes['performed_on'] = day
            if body.get('result') not in (None, ''):
                if body['result'] not in rules.RESULTS:
                    raise _Refusal('bad_result')
                changes['result'] = body['result']
            if 'result_detail' in body:
                detail = body['result_detail'] or ''
                if not isinstance(detail, str):
                    raise _Refusal('bad_text', field='result_detail')
                changes['result_detail'] = detail.strip()[:255]
    except _Refusal as refused:
        return refused.response

    with transaction.atomic():
        event = ScreeningEvent.objects.select_for_update().get(id=event.id)
        if request.method == 'DELETE':
            event.document = None
        else:
            event.document = changes['document']
            if 'performed_on' in changes:
                event.performed_on = changes['performed_on']
                event.reported_range = ''
            for field in ('result', 'result_detail'):
                if field in changes:
                    setattr(event, field, changes[field])
        event.save()
        if request.method == 'POST':
            records_requests.answered(patient_id, event.screening, event.document, request.user)
    _log('screening_report_linked' if request.method == 'POST' else 'screening_report_unlinked', request,
         patient_id=int(patient_id), screening=event.screening, event_id=event.id,
         document_id=event.document_id)
    return _one(patient_id, event.screening, event=event_json(event, patient_id))


# ---------------------------------------------------------------------------
# Records requests (2026-12-03)
# ---------------------------------------------------------------------------

_PREFLIGHT_STATUS = {'no_physician': 409, 'no_reply_fax': 409, 'fax_not_configured': 503}


def _records_gate(request):
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    if not records_requests.enabled():
        return _refuse('records_requests_disabled', 503)
    return None


def _directory_entry(value, error):
    if isinstance(value, bool):
        raise _Refusal(error, 404)
    try:
        entry_id = int(value)
    except (TypeError, ValueError):
        raise _Refusal(error, 404)
    entry = FaxRecipient.objects.filter(id=entry_id, is_active=True).first()
    if entry is None:
        raise _Refusal(error, 404)
    return entry


def _send_refused(error):
    if error.code == 'fax_send_failed':
        return _refuse('fax_send_failed', 502, detail=error.detail, busy=error.busy)
    return _refuse(error.code, _PREFLIGHT_STATUS.get(error.code, 409), detail=error.detail)


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_records_request(request, patient_id, screening):
    """POST {recipient_id, event_id?, client_uuid?, remember_for_id?} -> fax
    a request for the report of a test the chart holds no report for, to a
    directory entry, now. `event_id` defaults to the test the screening's due
    date comes from. `remember_for_id` records the entry as that place's
    records desk (`FaxRecipient.records_recipient`), so the nightly job can
    send there next time. A retry with the same `client_uuid` returns the
    request, and sends again only one that could not go."""
    refusal = _records_gate(request)
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        client_uuid, existing = _client_uuid(body, ScreeningRecordsRequest, patient_id)
        if existing is not None:
            if existing.screening != key:
                raise _Refusal('client_uuid_reused', 409)
            if existing.status != ScreeningRecordsRequest.FAILED:
                return _one(patient_id, key, already=True, request=records_requests.request_json(existing))
        recipient = _directory_entry(body.get('recipient_id'), 'recipient_not_found')
        remember_for = None
        if body.get('remember_for_id') not in (None, ''):
            remember_for = _directory_entry(body.get('remember_for_id'), 'remember_for_not_found')
        if existing is None:
            event = _records_event(patient_id, key, body.get('event_id'))
            if ScreeningRecordsRequest.objects.filter(
                    patient_id=patient_id, event=event, recipient=recipient,
                    status__in=(ScreeningRecordsRequest.SENDING, ScreeningRecordsRequest.SENT)).exists():
                raise _Refusal('already_requested', 409)
        physician = records_requests.physician_for(patient_id)
        records_requests.preflight(physician)
    except _Refusal as refused:
        return refused.response
    except records_requests.RequestError as error:
        return _send_refused(error)

    if remember_for is not None:
        FaxRecipient.objects.filter(id=remember_for.id).update(records_recipient=recipient)
        _log('fax_records_desk_set', request, recipient_id=remember_for.id, records_recipient_id=recipient.id)
    if existing is not None:
        req = existing
        req.recipient, req.recipient_name, req.fax_number = recipient, recipient.name, recipient.fax_number
        req.requested_by = request.user
        req.save(update_fields=['recipient', 'recipient_name', 'fax_number', 'requested_by'])
    else:
        try:
            req = records_requests.new_request(patient_id, key, event, recipient, requested_by=request.user,
                                               physician=physician, client_uuid=client_uuid)
        except IntegrityError:
            return _refuse('client_uuid_reused', 409)
    try:
        records_requests.send(req, actor=request.user)
    except records_requests.RequestError as error:
        return _send_refused(error)
    _log('screening_records_requested', request, patient_id=int(patient_id), screening=key,
         request_id=req.id, recipient_id=recipient.id)
    return _one(patient_id, key, already=False, request=records_requests.request_json(req))


def _records_event(patient_id, key, event_id):
    """The test a request asks about: the one named, or the one the
    screening's due date comes from. It must need a report."""
    if event_id not in (None, ''):
        if isinstance(event_id, bool):
            raise _Refusal('not_found', 404)
        try:
            event = ScreeningEvent.objects.filter(id=int(event_id), patient_id=patient_id, screening=key).first()
        except (TypeError, ValueError):
            raise _Refusal('not_found', 404)
        if event is None:
            raise _Refusal('not_found', 404)
    else:
        rows, _ = patient_screenings(patient_id, only=key)
        covering = rows[0]['covering_event_id']
        event = ScreeningEvent.objects.filter(id=covering).first() if covering else None
        if event is None:
            raise _Refusal('no_test', 409)
    if not records_requests.needs_report(event):
        raise _Refusal('report_on_file', 409)
    return event


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_screening_records_no_record(request, patient_id, screening):
    """POST {request_id} -> the place asked has no record of the test: the
    request is closed and a note says so on the screening. Nothing more is
    sent there for it."""
    refusal = _records_gate(request)
    if refusal:
        return refusal
    try:
        key = _screening(screening)
        body = _body(request)
        raw = body.get('request_id')
        if isinstance(raw, bool):
            raise _Refusal('not_found', 404)
        try:
            req = ScreeningRecordsRequest.objects.filter(id=int(raw), patient_id=patient_id, screening=key).first()
        except (TypeError, ValueError):
            raise _Refusal('not_found', 404)
        if req is None:
            raise _Refusal('not_found', 404)
    except _Refusal as refused:
        return refused.response
    if req.status == ScreeningRecordsRequest.NO_RECORD:
        return _one(patient_id, key, already=True, request=records_requests.request_json(req))
    if req.status not in (ScreeningRecordsRequest.SENT, ScreeningRecordsRequest.NO_ANSWER,
                          ScreeningRecordsRequest.FAILED):
        return _refuse('request_closed', 409)
    records_requests.mark_no_record(req, request.user)
    _log('screening_records_no_record', request, patient_id=int(patient_id), screening=key, request_id=req.id)
    return _one(patient_id, key, already=False, request=records_requests.request_json(req))
