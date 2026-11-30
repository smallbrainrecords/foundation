"""Bring the old colon cancer screening module into the screening module
(2026-11-30; SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, "The old colon
module", owner decision 10).

    python manage.py import_colon_screening                     # dry run: counts and what to review
    python manage.py import_colon_screening --apply             # write
    python manage.py import_colon_screening --apply --limit 50  # the first 50 patients (a canary)
    python manage.py import_colon_screening --rollback          # take back what it wrote

The old web app's colon widget kept, per patient, a `ColonCancerScreening`
row (refused, not appropriate, risk), its studies (`ColonCancerStudy`: a
test, a result, a date, a note), risk factors (`RiskFactor`) and notes
(`ColonCancerTextNote`). They become:

  * a colon `ScreeningPlan` for each patient with something to carry:
    refused -> declined on the refusal date (due again 12 months later, so a
    refusal from 2019 has long lapsed); not appropriate -> not appropriate on
    its date (the old module never recorded who, so the reason says where it
    came from); high risk -> high risk, with who changed it last and when;
    risk factors -> the plan's risk-factor text, one a line ("no known risk"
    included: it is someone's assessment);
  * each study -> a `ScreeningEvent`, source 'legacy', entered by its author
    on the day it was entered, the result's words in `result_detail` and the
    study's note in `note`;
  * each note -> a `ScreeningNote`, source 'legacy'.

A patient with two old rows (four in the July copy) is merged: declined and
not appropriate if either row says so (the later date), high risk if either
is, every study, factor and note.

How a study is read (`read_study`; the owner confirmed it 2026-11-30):

    colonoscopy, no polyps                      -> colonoscopy, normal
    colonoscopy, hyperplastic polyps < 10 mm    -> colonoscopy, normal: the US Multi-Society
                                                   Task Force gives small hyperplastic polyps
                                                   the routine 10 years; the words are kept
    colonoscopy, adenomatous or serrated polyps,
      or cancer                                 -> colonoscopy, abnormal: a physician or
                                                   mid-level sets the next date (decision 9)
    fecal immunochemical test, negative/positive -> FIT, normal/abnormal
    fecal occult blood test, all negative / any positive -> guaiac test, normal/abnormal
    other, with a note naming Cologuard ("colonguard", "cologuard")
                                                -> stool DNA test; a note saying "flex sig"
                                                   -> flexible sigmoidoscopy; otherwise a test
                                                   of unstated type (counts 1 year)

A study dated after today is listed for review, never imported (the July copy
has one dated 2105).

**Never touches a colon plan it did not make.** A patient who already has one
(made in the app, or by an earlier run) keeps it as it is and is listed; their
studies and notes are still imported, since those only add.

Undo record: every row written goes to `emr_screening_colon_import` (kind, row
id, the old row's id, the row's `updated_at` as written, applied_at).
`--rollback` deletes what the import wrote, except a plan or a study someone
has changed since (a person's work), which it lists. Drop the table by hand
once the import is accepted.

Idempotent: each study's and note's key is derived from the old row's id, so a
second run writes nothing twice.

No PatientMutationStamp: screening rows are in no chart copy; the app reads
them from the screening list. Production's database is a db-f1-micro
(CLAUDE.md): rows are written in short transactions of BATCH_PATIENTS
patients each.
"""
import datetime
import json
import logging
import re
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from emr import screening as rules
from emr.models import (
    ColonCancerScreening, ColonCancerStudy, ColonCancerTextNote, RiskFactor, ScreeningEvent, ScreeningNote,
    ScreeningPlan, ToDo, UserProfile,
)

_LOGGER = logging.getLogger('smallbrain.screening')

UNDO_TABLE = 'emr_screening_colon_import'
BATCH_PATIENTS = 50
DEFAULT_PAUSE = 0.2
NOT_APPROPRIATE_REASON = 'Marked not appropriate in the old colon screening module.'

ABNORMAL_COLONOSCOPY = ('adenomatous polyps', 'serrated polyps', 'cancer')


def study_key(study_id):
    return uuid.uuid5(uuid.NAMESPACE_URL, 'smallbrain-colon-study/%d' % study_id)


def note_key(note_id):
    return uuid.uuid5(uuid.NAMESPACE_URL, 'smallbrain-colon-note/%d' % note_id)


def study_day(moment):
    """The day a study was done. The old web stored a typed date as UTC
    midnight (or Detroit midnight); any other time is a real moment, read in
    Detroit."""
    if moment is None:
        return None
    utc = moment.astimezone(datetime.timezone.utc)
    if utc.time() == datetime.time(0, 0):
        return utc.date()
    return timezone.localtime(moment).date()


def read_study(finding, result, note):
    """-> (test_type, result) for an old study. See the module docstring."""
    finding = (finding or '').strip().lower()
    result = (result or '').strip().lower()
    note = (note or '').lower()
    if finding == 'colonoscopy':
        return 'colonoscopy', rules.ABNORMAL if result in ABNORMAL_COLONOSCOPY else (
            rules.NORMAL if result in ('no polyps', 'hyperplastic polyps < 10 mm') else rules.NOT_STATED)
    if finding == 'fecal immunochemical test':
        test = 'fit'
    elif finding == 'fecal occult blood test':
        test = 'fobt'
    elif re.search(r'colo?n?o?guard|cologuard|stool dna', note):
        test = 'stool_dna'
    elif re.search(r'flex\.? ?sig', note):
        test = 'flexible_sigmoidoscopy'
    else:
        test = ''
    if 'positive' in result:
        return test, rules.ABNORMAL
    if 'negative' in result:
        return test, rules.NORMAL
    return test, rules.NOT_STATED


@dataclass
class PatientImport:
    patient_id: int
    legacy_ids: list = field(default_factory=list)
    plan: dict | None = None
    events: list = field(default_factory=list)     # [(study id, fields)]
    notes: list = field(default_factory=list)      # [(note id, fields)]
    future: list = field(default_factory=list)     # [(study id, day)]
    skipped_notes: int = 0


def build_plan(today):
    """-> {patient id: PatientImport}, from the old tables. Reads only."""
    rows = list(ColonCancerScreening.objects.order_by('id').values(
        'id', 'patient_id', 'patient_refused', 'patient_refused_on', 'not_appropriate', 'not_appropriate_on',
        'risk', 'last_risk_updated_date', 'last_risk_updated_user_id', 'created_on'))
    patient_of = {r['id']: r['patient_id'] for r in rows}
    by_patient = defaultdict(list)
    for r in rows:
        by_patient[r['patient_id']].append(r)
    factors = defaultdict(list)
    for f in RiskFactor.objects.order_by('id').values('colon_id', 'factor'):
        text = (f['factor'] or '').strip()
        if text and text not in factors[patient_of[f['colon_id']]]:
            factors[patient_of[f['colon_id']]].append(text)

    plans = {}
    for patient_id, own in by_patient.items():
        item = plans[patient_id] = PatientImport(patient_id, [r['id'] for r in own])
        refused = [r['patient_refused_on'] for r in own if r['patient_refused'] and r['patient_refused_on']]
        stopped = [r['not_appropriate_on'] for r in own if r['not_appropriate'] and r['not_appropriate_on']]
        high = [r for r in own if r['risk'] == 'high']
        dated = sorted((r for r in (high or own) if r['last_risk_updated_date']),
                       key=lambda r: r['last_risk_updated_date'])
        if not (refused or stopped or high or factors[patient_id]):
            continue
        assessed = dated[-1] if dated else None
        item.plan = {
            'declined_on': timezone.localtime(max(refused)).date() if refused else None,
            'not_appropriate_at': max(stopped) if stopped else None,
            'not_appropriate_reason': NOT_APPROPRIATE_REASON if stopped else '',
            'risk': 'high' if high else 'normal',
            'risk_set_at': assessed['last_risk_updated_date'] if assessed else None,
            'risk_set_by_id': assessed['last_risk_updated_user_id'] if assessed else None,
            'risk_factors': '\n'.join(factors[patient_id]),
            'created_at': min(r['created_on'] for r in own if r['created_on']) if any(
                r['created_on'] for r in own) else timezone.now(),
            'rule_version': rules.RULE_VERSION,
        }

    for s in ColonCancerStudy.objects.order_by('id').values(
            'id', 'colon_id', 'study_date', 'finding', 'result', 'note', 'author_id', 'created_on'):
        item = plans[patient_of[s['colon_id']]]
        day = study_day(s['study_date'])
        if day is None or day > today:
            item.future.append((s['id'], day))
            continue
        test_type, result = read_study(s['finding'], s['result'], s['note'])
        item.events.append((s['id'], {
            'screening': rules.COLON, 'test_type': test_type, 'performed_on': day, 'result': result,
            'result_detail': (s['result'] or '').strip()[:255], 'note': (s['note'] or '').strip(),
            'source': 'legacy', 'entered_by_id': s['author_id'], 'entered_at': s['created_on'] or timezone.now(),
            'client_uuid': study_key(s['id']),
        }))
    for n in ColonCancerTextNote.objects.order_by('id').values('id', 'colon_id', 'note', 'author_id', 'datetime'):
        item = plans[patient_of[n['colon_id']]]
        text = (n['note'] or '').strip()
        if not text:
            item.skipped_notes += 1
            continue
        item.notes.append((n['id'], {
            'screening': rules.COLON, 'text': text, 'source': 'legacy', 'author_id': n['author_id'],
            'created_at': n['datetime'] or timezone.now(), 'client_uuid': note_key(n['id']),
        }))
    return plans


def _undo_ids(kind):
    if UNDO_TABLE not in connection.introspection.table_names():
        return set()
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT row_id FROM {connection.ops.quote_name(UNDO_TABLE)} WHERE kind = %s', [kind])
        return {row[0] for row in cursor.fetchall()}


def screening_tables_exist():
    """False on a database the screening migrations (0224-0226) have not
    reached yet, such as an old local copy: the dry run then reads it as
    empty, and --apply refuses."""
    return ScreeningPlan._meta.db_table in connection.introspection.table_names()


def existing_state(plans):
    """What is already there: colon plans (and whether this import made
    them), studies and notes imported before."""
    if not screening_tables_exist():
        return set(), set(), set(), set()
    patient_ids = list(plans)
    plan_rows = {}
    for start in range(0, len(patient_ids), 1000):
        plan_rows.update(ScreeningPlan.objects.filter(
            screening=rules.COLON, patient_id__in=patient_ids[start:start + 1000]).values_list('patient_id', 'id'))
    ours = _undo_ids('plan')
    keys = [f['client_uuid'] for p in plans.values() for _, f in p.events]
    have_events = set()
    for start in range(0, len(keys), 1000):
        have_events.update(ScreeningEvent.objects.filter(client_uuid__in=keys[start:start + 1000])
                           .values_list('client_uuid', flat=True))
    note_keys = [f['client_uuid'] for p in plans.values() for _, f in p.notes]
    have_notes = set()
    for start in range(0, len(note_keys), 1000):
        have_notes.update(ScreeningNote.objects.filter(client_uuid__in=note_keys[start:start + 1000])
                          .values_list('client_uuid', flat=True))
    imported_plans = {pid for pid, plan_id in plan_rows.items() if plan_id in ours}
    others = set(plan_rows) - imported_plans
    return imported_plans, others, have_events, have_notes


def predicted_status(plans, today):
    """Colon status per patient as it would read after the import."""
    birth = {}
    ids = list(plans)
    for start in range(0, len(ids), 1000):
        for user_id, dob, sex in UserProfile.objects.filter(user_id__in=ids[start:start + 1000]).values_list(
                'user_id', 'date_of_birth', 'sex'):
            birth[user_id] = (dob.astimezone(datetime.timezone.utc).date() if dob else None, sex or '')
    counted = {}
    for pid, item in plans.items():
        plan = None
        if item.plan:
            plan = SimpleNamespace(next_due=None, next_due_set_at=None, ordered_on=None, **{
                k: v for k, v in item.plan.items() if k not in ('risk_set_by_id', 'created_at', 'rule_version',
                                                                 'risk_factors')})
        events = [SimpleNamespace(id=i, **{k: v for k, v in f.items() if k != 'client_uuid'})
                  for i, f in item.events]
        dob, sex = birth.get(pid, (None, ''))
        counted[pid] = rules.status(rules.COLON, today, birth_date=dob, sex=sex, plan=plan, events=events).status
    return counted


def _ensure_undo_table():
    quoted = connection.ops.quote_name(UNDO_TABLE)
    with connection.cursor() as cursor:
        # DDL commits implicitly on MySQL: deliberately outside any atomic block.
        cursor.execute(
            f'CREATE TABLE IF NOT EXISTS {quoted} ('
            'kind VARCHAR(8) NOT NULL, '
            'row_id BIGINT NOT NULL, '
            'legacy_id BIGINT NOT NULL, '
            'written_at DATETIME(6) NULL, '
            'applied_at DATETIME(6) NOT NULL, '
            'PRIMARY KEY (kind, row_id)'
            ') ENGINE=InnoDB'
        )


def _remember(cursor, kind, row_id, legacy_id, table, applied_at):
    undo = connection.ops.quote_name(UNDO_TABLE)
    if table:
        cursor.execute(
            f'INSERT IGNORE INTO {undo} (kind, row_id, legacy_id, written_at, applied_at) '
            f'SELECT %s, id, %s, updated_at, %s FROM {connection.ops.quote_name(table)} WHERE id = %s',
            [kind, legacy_id, applied_at, row_id])
    else:
        cursor.execute(
            f'INSERT IGNORE INTO {undo} (kind, row_id, legacy_id, written_at, applied_at) VALUES (%s, %s, %s, NULL, %s)',
            [kind, row_id, legacy_id, applied_at])


def apply_import(plans, progress=None, pause=0.0):
    """Write the plan in short transactions. -> Counter of rows written."""
    _ensure_undo_table()
    imported_plans, others, have_events, have_notes = existing_state(plans)
    adapt = connection.ops.adapt_datetimefield_value
    written = Counter()
    patient_ids = sorted(plans)
    for start in range(0, len(patient_ids), BATCH_PATIENTS):
        batch = patient_ids[start:start + BATCH_PATIENTS]
        applied_at = adapt(timezone.now())
        with transaction.atomic(), connection.cursor() as cursor:
            for pid in batch:
                item = plans[pid]
                if item.plan and pid not in imported_plans and pid not in others:
                    try:
                        with transaction.atomic():
                            plan = ScreeningPlan.objects.create(patient_id=pid, screening=rules.COLON, **item.plan)
                        _remember(cursor, 'plan', plan.id, min(item.legacy_ids), ScreeningPlan._meta.db_table,
                                  applied_at)
                        written['plans'] += 1
                    except IntegrityError:
                        written['plans_made_meanwhile'] += 1
                for legacy_id, fields in item.events:
                    if fields['client_uuid'] in have_events:
                        continue
                    try:
                        with transaction.atomic():
                            event = ScreeningEvent.objects.create(patient_id=pid, **fields)
                    except IntegrityError:
                        continue  # imported meanwhile (the key is the old study's)
                    _remember(cursor, 'event', event.id, legacy_id, ScreeningEvent._meta.db_table, applied_at)
                    written['events'] += 1
                for legacy_id, fields in item.notes:
                    if fields['client_uuid'] in have_notes:
                        continue
                    try:
                        with transaction.atomic():
                            note = ScreeningNote.objects.create(patient_id=pid, **fields)
                    except IntegrityError:
                        continue
                    _remember(cursor, 'note', note.id, legacy_id, None, applied_at)
                    written['notes'] += 1
        if progress:
            progress(min(start + BATCH_PATIENTS, len(patient_ids)), len(patient_ids))
        if pause:
            time.sleep(pause)
    return written


def rollback_import(progress=None):
    """Delete what the import wrote, except a plan or study changed since.
    -> (Counter deleted, [(kind, row id)] left alone)."""
    if UNDO_TABLE not in connection.introspection.table_names():
        raise CommandError(f'Nothing to roll back: table {UNDO_TABLE} does not exist.')
    undo = connection.ops.quote_name(UNDO_TABLE)
    deleted, left = Counter(), []
    for kind, model in (('note', ScreeningNote), ('event', ScreeningEvent), ('plan', ScreeningPlan)):
        table = connection.ops.quote_name(model._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT row_id FROM {undo} WHERE kind = %s ORDER BY row_id', [kind])
            ids = [row[0] for row in cursor.fetchall()]
        for start in range(0, len(ids), 200):
            chunk = ids[start:start + 200]
            marks = ', '.join(['%s'] * len(chunk))
            with transaction.atomic(), connection.cursor() as cursor:
                if kind == 'note':
                    cursor.execute(f'SELECT id FROM {table} WHERE id IN ({marks})', chunk)
                else:
                    cursor.execute(
                        f'SELECT t.id FROM {table} t JOIN {undo} u ON u.kind = %s AND u.row_id = t.id '
                        f'WHERE t.id IN ({marks}) AND t.updated_at = u.written_at', [kind] + chunk)
                unchanged = [row[0] for row in cursor.fetchall()]
                present = set(model.objects.filter(id__in=chunk).values_list('id', flat=True))
                left.extend((kind, i) for i in sorted(present - set(unchanged)))
                gone = [i for i in chunk if i not in present or i in unchanged]
                if unchanged:
                    cursor.execute(f'DELETE FROM {table} WHERE id IN ({", ".join(["%s"] * len(unchanged))})',
                                   unchanged)
                    deleted[kind + 's'] += len(unchanged)
                if gone:
                    cursor.execute(f'DELETE FROM {undo} WHERE kind = %s AND row_id IN '
                                   f'({", ".join(["%s"] * len(gone))})', [kind] + gone)
            if progress:
                progress(kind, min(start + 200, len(ids)), len(ids))
    return deleted, left


class Command(BaseCommand):
    help = 'Import the old colon screening module into the screening module (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write. Without it, report only.')
        parser.add_argument('--limit', type=int, default=None, metavar='N',
                            help='With --apply: only the first N patients by id (a canary slice).')
        parser.add_argument('--rollback', action='store_true',
                            help=f'Delete what the import wrote (recorded in {UNDO_TABLE}).')
        parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE, metavar='SECONDS',
                            help=f'Sleep between batches (default {DEFAULT_PAUSE}).')

    def handle(self, *args, **options):
        if options['rollback']:
            if options['apply']:
                raise CommandError('--rollback and --apply are exclusive.')
            return self._rollback()
        return self._plan_and_maybe_apply(options)

    def line(self, label, value):
        self.stdout.write(f'{label:<44}: {value}')

    def _rollback(self):
        self.stdout.write('=== Old colon module import: ROLLBACK ===')
        deleted, left = rollback_import()
        for kind in ('plans', 'events', 'notes'):
            self.line(f'{kind} deleted', deleted[kind])
        self.line('changed since the import, left alone', len(left))
        for kind, row_id in left:
            self.stdout.write(f'  {kind} {row_id}')
        _LOGGER.info(json.dumps({'event': 'colon_screening_import_rollback', **deleted, 'left_alone': len(left)}))

    def _plan_and_maybe_apply(self, options):
        apply = options['apply']
        started = time.monotonic()
        today = timezone.localdate()
        plans = build_plan(today)
        imported_plans, others, have_events, have_notes = existing_state(plans)

        old_rows = sum(len(p.legacy_ids) for p in plans.values())
        doubled = sum(1 for p in plans.values() if len(p.legacy_ids) > 1)
        with_plan = [p for p in plans.values() if p.plan]
        new_plans = [p for p in with_plan if p.patient_id not in imported_plans and p.patient_id not in others]
        events = [(pid, f) for pid, p in plans.items() for _, f in p.events]
        new_events = [f for _, f in events if f['client_uuid'] not in have_events]
        notes = [f for p in plans.values() for _, f in p.notes]
        future = sorted((sid, day, pid) for pid, p in plans.items() for sid, day in p.future)
        status = predicted_status(plans, today)
        open_todos = ToDo.objects.filter(colon_cancer__isnull=False, accomplished=False)
        abnormal = {pid for pid, s in status.items() if s == rules.ABNORMAL_RESULT}
        abnormal_with_dated_todo = len(set(open_todos.filter(
            patient_id__in=abnormal, due_date__gt=timezone.now()).values_list('patient_id', flat=True)))

        self.stdout.write('=== Old colon module -> screening module ===')
        self.line('mode', 'APPLY' if apply else 'dry-run')
        if not screening_tables_exist():
            self.stdout.write('(the screening tables are not in this database yet: read as empty)')
        self.line('old screening rows', f'{old_rows} for {len(plans)} patients ({doubled} with two rows, merged)')
        self.line('plans to make', len(new_plans))
        self.line('  declined (refused in the old module)', sum(1 for p in new_plans if p.plan['declined_on']))
        self.line('  not appropriate', sum(1 for p in new_plans if p.plan['not_appropriate_at']))
        self.line('  high risk', sum(1 for p in new_plans if p.plan['risk'] == 'high'))
        self.line('  with risk factors', sum(1 for p in new_plans if p.plan['risk_factors']))
        self.line('plans already imported by an earlier run', len(imported_plans & {p.patient_id for p in with_plan}))
        self.line('patients whose colon plan exists (left alone)', len(others))
        if others:
            self.stdout.write('    patient ids: ' + ', '.join(str(i) for i in sorted(others)))
        self.line('studies to import', len(new_events))
        self.line('  already imported', len(events) - len(new_events))
        by_test = Counter(f['test_type'] or 'not stated' for f in new_events)
        self.line('  by test', ', '.join(f'{k} {n}' for k, n in by_test.most_common()) or '-')
        by_result = Counter(f['result'] for f in new_events)
        self.line('  by result', ', '.join(f'{k} {n}' for k, n in by_result.most_common()) or '-')
        self.line('studies dated after today (listed, not imported)', len(future))
        for sid, day, pid in future:
            self.stdout.write(f'    study {sid}, patient {pid}, dated {day}')
        self.line('notes to import', len([f for f in notes if f['client_uuid'] not in have_notes]))
        self.line('  empty notes skipped', sum(p.skipped_notes for p in plans.values()))
        counts = Counter(status.values())
        self.line('colon status after the import (today)',
                  ', '.join(f'{k} {n}' for k, n in counts.most_common()))
        self.line('abnormal last study with an open old todo dated ahead', abnormal_with_dated_todo)
        self.line('open old colon todos (they stay open)', open_todos.count())

        if not apply:
            self.stdout.write('Dry run - nothing written. Use --apply (optionally --limit N first).')
            return
        if not screening_tables_exist():
            raise CommandError('The screening tables do not exist here: apply migrations 0224-0226 first.')
        if options['limit'] is not None:
            keep = sorted(plans)[:max(0, options['limit'])]
            plans = {pid: plans[pid] for pid in keep}
            self.stdout.write(f"--limit {options['limit']}: the first {len(plans)} patients only.")
        written = apply_import(plans, self._progress(started), options['pause'])
        self.stdout.write('')
        for kind in ('plans', 'events', 'notes'):
            self.line(f'{kind} written', written[kind])
        if written['plans_made_meanwhile']:
            self.line('plans someone made meanwhile (left alone)', written['plans_made_meanwhile'])
        self.line('undo record', f'{UNDO_TABLE} (--rollback takes it back)')
        self.line('elapsed', f'{time.monotonic() - started:.1f}s')
        _LOGGER.info(json.dumps({'event': 'colon_screening_imported', **written}))

    def _progress(self, started):
        def report(done, total):
            self.stdout.write(f'  ...{done}/{total} patients ({time.monotonic() - started:.0f}s)')
        return report
