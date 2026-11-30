"""The old colon module's import and the closing of its todos (2026-11-30).

`import_colon_screening` and `close_legacy_colon_todos`. TransactionTestCase,
not TestCase: both create their undo table with DDL, which commits implicitly
on MySQL.
"""
import datetime
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from emr.management.commands import close_legacy_colon_todos as closer
from emr.management.commands import import_colon_screening as importer
from emr.models import (
    ColonCancerScreening, ColonCancerStudy, ColonCancerTextNote, Document, PatientMutationStamp, Problem,
    RiskFactor, ScreeningEvent, ScreeningNote, ScreeningPlan, TodoActivity, ToDo, UserProfile,
)


def imported(label, value):
    """A line of the import's report."""
    return f'{label:<44}: {value}'


def closing(label, value):
    """A line of the todo-closing report."""
    return f'{label:<36}: {value}'


def utc(y, m, d, hour=0):
    return datetime.datetime(y, m, d, hour, 0, tzinfo=datetime.timezone.utc)


class ReadingOldStudiesTests(SimpleTestCase):

    def test_each_old_finding_and_result(self):
        cases = [
            (('colonoscopy', 'no polyps', ''), ('colonoscopy', 'normal')),
            (('colonoscopy', 'hyperplastic polyps < 10 mm', ''), ('colonoscopy', 'normal')),
            (('colonoscopy', 'adenomatous polyps', ''), ('colonoscopy', 'abnormal')),
            (('colonoscopy', 'serrated polyps', ''), ('colonoscopy', 'abnormal')),
            (('colonoscopy', 'cancer', ''), ('colonoscopy', 'abnormal')),
            (('fecal immunochemical test', 'negative', ''), ('fit', 'normal')),
            (('fecal immunochemical test', 'positive', ''), ('fit', 'abnormal')),
            (('fecal occult blood test', 'all negative', ''), ('fobt', 'normal')),
            (('fecal occult blood test', 'two positive', ''), ('fobt', 'abnormal')),
            (('other', 'negative', 'Colonguard'), ('stool_dna', 'normal')),
            (('other', 'positive', 'positive cologuard'), ('stool_dna', 'abnormal')),
            (('other', 'negative', 'flex sig in 40s'), ('flexible_sigmoidoscopy', 'normal')),
            (('other', 'negative', 'barium enema'), ('', 'normal')),
        ]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertEqual(importer.read_study(*given), expected)

    def test_a_typed_date_stays_on_its_day(self):
        self.assertEqual(importer.study_day(utc(2016, 5, 14)), datetime.date(2016, 5, 14))
        self.assertEqual(importer.study_day(utc(2018, 6, 6, 4)), datetime.date(2018, 6, 6))
        # A real moment is read in Detroit: 00:46 UTC is the evening before.
        self.assertEqual(importer.study_day(datetime.datetime(2019, 3, 2, 0, 46, tzinfo=datetime.timezone.utc)),
                         datetime.date(2019, 3, 1))


class ColonFixtures(TransactionTestCase):

    def setUp(self):
        self._drop_undo()
        self.doctor = self.person('colon_doc', 'physician')

    def tearDown(self):
        self._drop_undo()

    @staticmethod
    def _drop_undo():
        with connection.cursor() as cursor:
            cursor.execute(f'DROP TABLE IF EXISTS {importer.UNDO_TABLE}')
            cursor.execute(f'DROP TABLE IF EXISTS {closer.UNDO_TABLE}')

    def person(self, username, role='patient', age=None, sex=''):
        user = User.objects.create_user(username=username)
        dob = None
        if age is not None:
            day = timezone.localdate().replace(month=1, day=15)
            dob = timezone.make_aware(datetime.datetime(day.year - age, 1, 15))
        UserProfile.objects.create(user=user, role=role, date_of_birth=dob, sex=sex)
        return user

    def old_row(self, patient, **fields):
        problem = Problem.objects.create(patient=patient, problem_name='Fit and well (finding)',
                                         concept_id='102499006')
        return ColonCancerScreening.objects.create(patient=patient, problem=problem, **fields)

    def study(self, colon, finding, result, day, note=''):
        row = ColonCancerStudy.objects.create(colon=colon, finding=finding, result=result, note=note,
                                              study_date=day, author=self.doctor)
        ColonCancerStudy.objects.filter(pk=row.pk).update(created_on=utc(2020, 1, 2, 15))
        return row

    def run_import(self, *args):
        out = StringIO()
        call_command('import_colon_screening', *args, '--pause', '0', stdout=out)
        return out.getvalue()

    def undo_rows(self, table=importer.UNDO_TABLE):
        with connection.cursor() as cursor:
            cursor.execute(f'SELECT * FROM {table}')
            return cursor.fetchall()


class ImportColonScreeningTests(ColonFixtures):

    def setUp(self):
        super().setUp()
        self.refused = self.person('refuser', age=60)
        old = self.old_row(self.refused, patient_refused=True, patient_refused_on=utc(2024, 3, 5, 15))
        self.scope = self.study(old, 'colonoscopy', 'no polyps', utc(2015, 6, 1))
        self.polyps = self.person('polyps', age=58)
        old = self.old_row(self.polyps, risk='high', last_risk_updated_user=self.doctor,
                           last_risk_updated_date=utc(2022, 8, 1, 14))
        RiskFactor.objects.create(colon=old, factor='personal history of adenomatous polyp')
        RiskFactor.objects.create(colon=old, factor='family history of colorectal cancer or an adenomatous polyp')
        self.adenoma = self.study(old, 'colonoscopy', 'adenomatous polyps', utc(2022, 7, 20))
        self.cologuard = self.study(old, 'other', 'negative', utc(2019, 2, 1, 5), note='Cologuard')
        self.note = ColonCancerTextNote.objects.create(colon=old, note='mother had a tub adenoma', author=self.doctor)
        ColonCancerTextNote.objects.create(colon=old, note='   ', author=self.doctor)
        self.stopped = self.person('stopped', age=74)
        self.old_row(self.stopped, not_appropriate=True, not_appropriate_on=utc(2025, 9, 2, 14))
        self.twice = self.person('twice', age=55)
        first = self.old_row(self.twice)
        self.study(first, 'fecal immunochemical test', 'negative', utc(2025, 1, 10))
        self.old_row(self.twice, patient_refused=True, patient_refused_on=utc(2025, 6, 1, 12))
        self.future = self.study(first, 'colonoscopy', 'no polyps', utc(2105, 2, 2))
        self.nothing = self.person('nothing', age=50)
        self.old_row(self.nothing)

    def test_the_dry_run_writes_nothing_and_says_what_it_would(self):
        out = self.run_import()
        self.assertIn('dry-run', out)
        self.assertIn(imported('old screening rows', '6 for 5 patients (1 with two rows, merged)'), out)
        self.assertIn(imported('plans to make', 4), out)
        self.assertIn(imported('studies to import', 4), out)
        self.assertIn('study %d, patient %d, dated 2105-02-02' % (self.future.id, self.twice.id), out)
        self.assertIn(imported('notes to import', 1), out)
        self.assertIn(imported('  empty notes skipped', 1), out)
        self.assertFalse(ScreeningPlan.objects.exists() or ScreeningEvent.objects.exists())
        self.assertNotIn(importer.UNDO_TABLE, connection.introspection.table_names())

    def test_apply_carries_every_decision_study_and_note(self):
        self.run_import('--apply')
        refused = ScreeningPlan.objects.get(patient=self.refused)
        self.assertEqual((refused.screening, refused.declined_on, refused.risk), ('colon', datetime.date(2024, 3, 5), 'normal'))
        polyps = ScreeningPlan.objects.get(patient=self.polyps)
        self.assertEqual((polyps.risk, polyps.risk_set_by_id), ('high', self.doctor.id))
        self.assertEqual(polyps.risk_factors, 'personal history of adenomatous polyp\n'
                                              'family history of colorectal cancer or an adenomatous polyp')
        stopped = ScreeningPlan.objects.get(patient=self.stopped)
        self.assertEqual(stopped.not_appropriate_at, utc(2025, 9, 2, 14))
        self.assertEqual((stopped.not_appropriate_by_id, stopped.not_appropriate_reason),
                         (None, importer.NOT_APPROPRIATE_REASON))
        self.assertFalse(ScreeningPlan.objects.filter(patient=self.nothing).exists())

        events = {e.client_uuid: e for e in ScreeningEvent.objects.all()}
        adenoma = events[importer.study_key(self.adenoma.id)]
        self.assertEqual((adenoma.test_type, adenoma.result, adenoma.result_detail, adenoma.source,
                          adenoma.performed_on, adenoma.entered_by_id),
                         ('colonoscopy', 'abnormal', 'adenomatous polyps', 'legacy', datetime.date(2022, 7, 20),
                          self.doctor.id))
        cologuard = events[importer.study_key(self.cologuard.id)]
        self.assertEqual((cologuard.test_type, cologuard.result, cologuard.note, cologuard.performed_on),
                         ('stool_dna', 'normal', 'Cologuard', datetime.date(2019, 2, 1)))
        self.assertEqual(cologuard.entered_at, utc(2020, 1, 2, 15))
        self.assertNotIn(importer.study_key(self.future.id), events)
        note = ScreeningNote.objects.get()
        self.assertEqual((note.patient_id, note.text, note.source, note.author_id),
                         (self.polyps.id, 'mother had a tub adenoma', 'legacy', self.doctor.id))
        kinds = sorted(row[0] for row in self.undo_rows())
        self.assertEqual(kinds, ['event'] * 4 + ['note'] + ['plan'] * 4)
        self.assertFalse(PatientMutationStamp.objects.exists())

    def test_two_old_rows_make_one_plan(self):
        self.run_import('--apply')
        plan = ScreeningPlan.objects.get(patient=self.twice)
        self.assertEqual(plan.declined_on, datetime.date(2025, 6, 1))
        self.assertEqual(ScreeningEvent.objects.filter(patient=self.twice).count(), 1)

    def test_a_second_run_writes_nothing(self):
        self.run_import('--apply')
        out = self.run_import('--apply')
        self.assertIn(imported('plans written', 0), out)
        self.assertIn(imported('events written', 0), out)
        self.assertEqual((ScreeningPlan.objects.count(), ScreeningEvent.objects.count(), ScreeningNote.objects.count()),
                         (4, 4, 1))

    def test_a_plan_made_in_the_app_is_left_alone(self):
        made = ScreeningPlan.objects.create(patient=self.polyps, screening='colon', risk='normal',
                                            risk_factors='set in the app')
        out = self.run_import()
        self.assertIn(imported('patients whose colon plan exists (left alone)', 1), out)
        self.assertIn('patient ids: %d' % self.polyps.id, out)
        self.run_import('--apply')
        made.refresh_from_db()
        self.assertEqual((made.risk, made.risk_factors), ('normal', 'set in the app'))
        self.assertEqual(ScreeningEvent.objects.filter(patient=self.polyps).count(), 2)

    def test_limit_takes_the_first_patients(self):
        self.run_import('--apply', '--limit', '1')
        first = min(p.id for p in (self.refused, self.polyps, self.stopped, self.twice, self.nothing))
        self.assertEqual(set(ScreeningPlan.objects.values_list('patient_id', flat=True)), {first})

    def test_rollback_takes_back_what_nobody_changed(self):
        self.run_import('--apply')
        report = Document.objects.create(patient=self.polyps, author=self.doctor, document_name='GI report')
        linked = ScreeningEvent.objects.get(client_uuid=importer.study_key(self.adenoma.id))
        linked.document = report
        linked.save()
        changed = ScreeningPlan.objects.get(patient=self.refused)
        changed.next_due = datetime.date(2027, 1, 1)
        changed.save()
        out = StringIO()
        call_command('import_colon_screening', '--rollback', stdout=out)
        self.assertIn(imported('changed since the import, left alone', 2), out.getvalue())
        self.assertEqual(list(ScreeningEvent.objects.values_list('id', flat=True)), [linked.id])
        self.assertEqual(list(ScreeningPlan.objects.values_list('id', flat=True)), [changed.id])
        self.assertFalse(ScreeningNote.objects.exists())
        self.assertEqual(sorted(row[0] for row in self.undo_rows()), ['event', 'plan'])

    def test_rollback_without_an_import_says_so(self):
        with self.assertRaises(CommandError):
            call_command('import_colon_screening', '--rollback', stdout=StringIO())


class CloseLegacyColonTodosTests(ColonFixtures):

    def setUp(self):
        super().setUp()
        self.patient = self.person('todo_pt', age=60)
        self.old = self.old_row(self.patient)
        self.open = ToDo.objects.create(todo='colonoscopy', patient=self.patient, colon_cancer=self.old,
                                        problem=self.old.problem, due_date=timezone.now() + datetime.timedelta(days=90))
        self.nightly = ToDo.objects.create(todo='patient needs a plan for colorectal cancer screening',
                                           patient=self.patient, colon_cancer=self.old, problem=self.old.problem)
        self.done = ToDo.objects.create(todo='iFOB', patient=self.patient, colon_cancer=self.old,
                                        accomplished=True)
        self.unrelated = ToDo.objects.create(todo='colonoscopy', patient=self.patient, problem=self.old.problem)

    def run_close(self, *args):
        out = StringIO()
        call_command('close_legacy_colon_todos', *args, '--pause', '0', stdout=out)
        return out.getvalue()

    def test_the_dry_run_lists_them_and_writes_nothing(self):
        out = self.run_close()
        self.assertIn(closing('open todos linked to the old module', 2), out)
        self.assertIn(closing('with a due date still ahead', 1), out)
        self.assertIn('      1  colonoscopy', out)
        self.assertFalse(ToDo.objects.get(pk=self.open.pk).accomplished)
        self.assertFalse(TodoActivity.objects.exists())

    def test_apply_waits_for_the_module_to_be_on(self):
        with self.assertRaises(CommandError):
            self.run_close('--apply')
        self.assertFalse(ToDo.objects.get(pk=self.open.pk).accomplished)

    @override_settings(SCREENING_ENABLED=True)
    def test_apply_closes_only_the_open_old_todos_with_an_activity_row(self):
        out = self.run_close('--apply', '--author', 'colon_doc')
        self.assertIn(closing('todos closed', 2), out)
        for todo in (self.open, self.nightly):
            todo.refresh_from_db()
            self.assertTrue(todo.accomplished)
            self.assertIsNotNone(todo.accomplished_at)
            row = TodoActivity.objects.get(todo=todo)
            self.assertEqual((row.activity, row.author_id), (closer.CLOSED_TEXT, self.doctor.id))
        self.assertFalse(ToDo.objects.get(pk=self.unrelated.pk).accomplished)
        self.assertFalse(TodoActivity.objects.filter(todo__in=[self.done, self.unrelated]).exists())
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())
        self.assertEqual(len(self.undo_rows(closer.UNDO_TABLE)), 2)
        self.assertIn(closing('todos closed', 0), self.run_close('--apply'))

    @override_settings(SCREENING_ENABLED=True)
    def test_rollback_reopens_what_nobody_changed(self):
        self.run_close('--apply')
        reopened_by_hand = ToDo.objects.get(pk=self.nightly.pk)
        reopened_by_hand.accomplished = False
        reopened_by_hand.save()
        out = StringIO()
        call_command('close_legacy_colon_todos', '--rollback', stdout=out)
        self.assertIn(closing('todos reopened', 1), out.getvalue())
        self.assertIn(closing('changed since, left alone', 1), out.getvalue())
        self.open.refresh_from_db()
        self.assertEqual((self.open.accomplished, self.open.accomplished_at), (False, None))
        self.assertEqual(sorted(TodoActivity.objects.filter(todo=self.open).values_list('activity', flat=True)),
                         sorted([closer.CLOSED_TEXT, closer.REOPENED_TEXT]))

    def test_an_unknown_author_is_refused(self):
        with self.assertRaises(CommandError):
            self.run_close('--author', 'nobody_here')
