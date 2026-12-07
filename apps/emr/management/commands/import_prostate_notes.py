"""Fill prostate cancer screening from the "prostate:" notes on Fit and well
(2026-12-07, owner decision: the Screenings section replaces the notes).

    python manage.py import_prostate_notes              # dry run: counts and what to review
    python manage.py import_prostate_notes --apply      # write
    python manage.py import_prostate_notes --rollback   # take back what it wrote

For years each physical left a history note on the Fit and well problem:
"prostate: normal (refusing psa)", "prostate: normal (will do psa)",
"prostate: high (father dx early 60s)". That is a risk and a decision, which
is what the prostate screening's plan holds. For each patient, the NEWEST such
note is read (`read_note`):

    prostate: high …                 -> high risk, set by the note's author on
                                        its day; the note's own words are the
                                        risk factor
    … refusing / refuses / declined  -> declined on the note's day (due again
                                        12 months later, so an old one has
                                        lapsed)
    prostate: normal …, nothing else -> nothing to carry: normal risk is what
                                        a chart with no plan already is
    anything else                    -> listed for review, nothing written

Only the newest note counts: a man marked high in 2019 and normal in 2024 is
normal. Notes are left where they are. A patient who already has a prostate
plan keeps it and is counted. A PSA result is not read from a note; record it
on the screening.

Undo record: table `emr_screening_prostate_import` (plan id, note id, the
plan's `updated_at` as written). `--rollback` deletes the plans the import
made, except one someone has changed since. Drop the table by hand once the
import is accepted. It writes screening rows only, which no chart copy holds
(the app reads the screening list), so no chart stamp moves.
"""
import datetime
import json
import logging
import re

from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from emr import screening as rules
from emr.models import ProblemNote, ScreeningPlan

_LOGGER = logging.getLogger('smallbrain.screening')

FIT_AND_WELL = '102499006'
UNDO_TABLE = 'emr_screening_prostate_import'
_START = re.compile(r'^\s*prostate\s*:\s*', re.IGNORECASE)
_DECLINED = re.compile(r'\b(refus\w*|declin\w*)\b', re.IGNORECASE)
HIGH, NORMAL = 'high', 'normal'


def read_note(text):
    """-> (risk, declined, words) for a note that starts "prostate:", or None
    for any other note. risk is 'high', 'normal' or None (not said: review).
    `words` is what follows "prostate:", on one line."""
    match = _START.match(text or '')
    if not match:
        return None
    words = ' '.join(text[match.end():].split())
    lowered = words.lower()
    risk = HIGH if lowered.startswith('high') else NORMAL if lowered.startswith('normal') else None
    return risk, bool(_DECLINED.search(words)), words


def newest_notes():
    """-> {patient_id: (note, reading)}: each patient's newest "prostate:"
    note on a Fit and well problem."""
    found = {}
    rows = (ProblemNote.objects
            .filter(problem__concept_id=FIT_AND_WELL, note__istartswith='prostate')
            .select_related('problem').order_by('created_on', 'id'))
    for note in rows:
        reading = read_note(note.note)
        if reading is None or note.problem is None:
            continue
        found[note.problem.patient_id] = (note, reading)
    return found


def build(found):
    """-> (plans to write, patients to review, counts)."""
    existing = set(ScreeningPlan.objects.filter(screening=rules.PROSTATE, patient_id__in=list(found))
                   .values_list('patient_id', flat=True))
    plans, review = [], []
    counts = {'patients_with_a_note': len(found), 'high_risk': 0, 'declined': 0, 'normal_nothing_to_carry': 0,
              'already_has_a_plan': 0, 'to_review': 0}
    for patient_id, (note, (risk, declined, words)) in sorted(found.items()):
        if risk is None and not declined:
            counts['to_review'] += 1
            review.append((patient_id, note.id))
            continue
        if risk != HIGH and not declined:
            counts['normal_nothing_to_carry'] += 1
            continue
        if patient_id in existing:
            counts['already_has_a_plan'] += 1
            continue
        day = timezone.localtime(note.created_on).date()
        plan = ScreeningPlan(patient_id=patient_id, screening=rules.PROSTATE, rule_version=rules.RULE_VERSION)
        if risk == HIGH:
            counts['high_risk'] += 1
            plan.risk = HIGH
            plan.risk_set_by_id = note.author_id
            plan.risk_set_at = note.created_on
            plan.risk_factors = 'From the Fit and well note of %s: %s' % (rules.fmt(day), words)
        if declined:
            counts['declined'] += 1
            plan.declined_on = day
            plan.declined_by_id = note.author_id
        plans.append((plan, note.id))
    return plans, review, counts


def _ensure_undo_table():
    quoted = connection.ops.quote_name(UNDO_TABLE)
    with connection.cursor() as cursor:
        # DDL commits implicitly on MySQL: deliberately outside any atomic block.
        cursor.execute(
            f'CREATE TABLE IF NOT EXISTS {quoted} ('
            'plan_id BIGINT NOT NULL PRIMARY KEY, '
            'note_id BIGINT NOT NULL, '
            'written_at DATETIME(6) NULL, '
            'applied_at DATETIME(6) NOT NULL'
            ') ENGINE=InnoDB'
        )


def apply_import(plans):
    _ensure_undo_table()
    undo = connection.ops.quote_name(UNDO_TABLE)
    table = connection.ops.quote_name(ScreeningPlan._meta.db_table)
    applied_at = timezone.now()
    written = 0
    for plan, note_id in plans:
        with transaction.atomic():
            if ScreeningPlan.objects.filter(patient_id=plan.patient_id, screening=rules.PROSTATE).exists():
                continue
            plan.save()
            with connection.cursor() as cursor:
                cursor.execute(
                    f'INSERT INTO {undo} (plan_id, note_id, written_at, applied_at) '
                    f'SELECT id, %s, updated_at, %s FROM {table} WHERE id = %s',
                    [note_id, applied_at, plan.id])
            written += 1
    return written


def rollback_import():
    if UNDO_TABLE not in connection.introspection.table_names():
        raise CommandError(f'Nothing to roll back: table {UNDO_TABLE} does not exist.')
    undo = connection.ops.quote_name(UNDO_TABLE)
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT plan_id, written_at FROM {undo}')
        remembered = cursor.fetchall()
    deleted, left = 0, []
    for plan_id, written_at in remembered:
        with transaction.atomic():
            plan = ScreeningPlan.objects.select_for_update().filter(id=plan_id, screening=rules.PROSTATE).first()
            if plan is not None:
                stamp = plan.updated_at
                if written_at is not None and timezone.is_naive(written_at):
                    written_at = timezone.make_aware(written_at, datetime.timezone.utc)
                if written_at is not None and abs((stamp - written_at).total_seconds()) > 1:
                    left.append(plan_id)        # someone changed it since: a person's work
                    continue
                plan.delete()
                deleted += 1
            with connection.cursor() as cursor:
                cursor.execute(f'DELETE FROM {undo} WHERE plan_id = %s', [plan_id])
    return deleted, left


class Command(BaseCommand):
    help = 'Fill prostate screening risk and "declined" from the "prostate:" notes on Fit and well (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write. Without it nothing is written.')
        parser.add_argument('--rollback', action='store_true',
                            help=f'Delete what the import wrote (recorded in {UNDO_TABLE}).')

    def handle(self, *args, **options):
        if options['rollback']:
            if options['apply']:
                raise CommandError('--rollback and --apply are exclusive.')
            deleted, left = rollback_import()
            self.stdout.write('plans deleted: %d' % deleted)
            self.stdout.write('left alone (changed since): %d %s' % (len(left), left[:20]))
            _LOGGER.info(json.dumps({'event': 'prostate_notes_import_rollback', 'deleted': deleted,
                                     'left_alone': len(left)}))
            return
        plans, review, counts = build(newest_notes())
        for label, value in counts.items():
            self.stdout.write('%-26s %d' % (label.replace('_', ' '), value))
        self.stdout.write('plans to write             %d' % len(plans))
        if review:
            # Ids only: a note's words can name a person.
            self.stdout.write('to review (patient id / note id): %s' % ', '.join(
                '%d/%d' % pair for pair in review[:40]) + (' …' if len(review) > 40 else ''))
        written = 0
        if options['apply']:
            written = apply_import(plans)
            self.stdout.write('plans written              %d' % written)
            self.stdout.write(f'undo record                {UNDO_TABLE} (--rollback takes it back)')
        else:
            self.stdout.write('DRY RUN: nothing written. Pass --apply to write.')
        _LOGGER.info(json.dumps(dict({'event': 'prostate_notes_import', 'applied': bool(options['apply']),
                                      'plans': len(plans), 'written': written}, **counts)))
