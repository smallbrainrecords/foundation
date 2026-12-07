"""The screening module's nightly todos (2026-12-02; emr.screening_todos,
emr.screening_orders, `make_screening_todos`).

Owner decisions this pins (SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md):
a todo 30 days before the due date, dated the due date, on Fit and well,
labelled "screening", tagged to the patient's physicians (6); none for a
declined, not appropriate or ordered screening, and none beside an open one
("Todos"); nothing for a screening already overdue or inside its window at
launch, in any month (24).
"""
import datetime
import json
from io import StringIO
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from emr import screening as rules
from emr import screening_orders, screening_todos as job
from emr.models import (
    ColonCancerScreening, Label, PatientController, PatientMutationStamp, Problem, ProblemActivity,
    ScreeningEvent, ScreeningPlan, ScreeningTodo, TaggedToDoOrder, ToDo, TodoActivity, UserProfile,
)

# The same list as the app's ScreeningTests.orderTitleVectors
# (SBR1Tests/ScreeningTests.swift). Change both or neither.
TITLE_VECTORS = [
    ('Colonoscopy', 'colon', 'colonoscopy'),
    ('Screening colonoscopy', 'colon', 'colonoscopy'),
    ('Cologuard', 'colon', 'stool_dna'),
    ('FIT', 'colon', 'fit'),
    ('FIT test', 'colon', 'fit'),
    ('fit for surgery', None, None),
    ('Hemoccult cards x3', 'colon', 'fobt'),
    ('Colon cancer screening due', 'colon', ''),
    ('patient needs a plan for colorectal cancer screening', 'colon', ''),
    ('Screening mammogram', 'breast', 'mammogram'),
    ('Breast cancer screening due', 'breast', ''),
    ('Pap smear', 'cervix', 'cytology'),
    ('Pap with HPV', 'cervix', 'cotest'),
    ('HPV vaccine', None, None),
    ('Cervical cancer screening due', 'cervix', ''),
    ('Low dose CT chest', 'lung', 'ldct'),
    ('Lung cancer screening due', 'lung', 'ldct'),
    ('DEXA scan', 'bone_density', 'dexa'),
    ('dexamethasone taper', None, None),
    ('Bone density screening due', 'bone_density', 'dexa'),
    ('Screening bone density, axial, with VFA if indicated', 'bone_density', 'dexa'),
    ('PSA', 'prostate', 'psa'),
    ('cbc, cmp, lipids, psa screening', 'prostate', 'psa'),
    ('Prostate cancer screening due', 'prostate', 'psa'),
    ('psalm reading', None, None),
    ('AAA ultrasound', 'aaa', 'aaa_ultrasound'),
    ('Abdominal aortic aneurysm screening due', 'aaa', 'aaa_ultrasound'),
    ('Thoracic aortic aneurysm CT', None, None),
    ('Diabetic eye exam', 'diabetic_eye', 'eye_exam'),
    ('annual eye exam', 'diabetic_eye', 'eye_exam'),
    ('Diabetic eye exam due', 'diabetic_eye', 'eye_exam'),
    ('Retinal photos', 'diabetic_eye', 'retinal_photo'),
    ('f/u w ophthalmology', None, None),
    ('eye excision', None, None),
    ('CMP', None, None),
    ('', None, None),
]


class OrderTitleTests(SimpleTestCase):

    def test_the_shared_vectors(self):
        for title, screening, test_type in TITLE_VECTORS:
            with self.subTest(title=title):
                found = screening_orders.match(title)
                self.assertEqual(found, (screening, test_type) if screening else None)

    def test_each_job_title_reads_back_as_its_screening(self):
        for key in rules.RULES:
            self.assertEqual(screening_orders.screening_for(screening_orders.todo_title(key)), key)
        self.assertEqual(screening_orders.todo_title('breast'), 'Breast cancer screening due')
        # Bone density is ordered under the local hospital's own name.
        self.assertEqual(screening_orders.todo_title('bone_density'),
                         'Screening bone density, axial, with VFA if indicated')


def verdict(status, due_on, screening='breast'):
    return rules.Status(screening, status, True, due_on=due_on)


class DecideTests(SimpleTestCase):
    TODAY = datetime.date(2027, 3, 1)

    def decide(self, v, *, launched=datetime.date(2027, 1, 5), orders=(), made=(), plan=None, has_problem=True):
        return job.decide(v, plan, today=self.TODAY, launched=launched, orders=orders, made=set(made),
                          patient_id=7, has_problem=has_problem)

    def test_a_screening_entering_its_window_after_launch_gets_a_todo(self):
        due = self.TODAY + datetime.timedelta(days=20)
        self.assertEqual(self.decide(verdict(rules.COMING_DUE, due)), (job.MAKE, '%s|' % due.isoformat()))

    def test_one_whose_window_opened_before_launch_never_does(self):
        due = datetime.date(2027, 1, 20)   # window opened 12/21/2026, before the 1/5 launch
        self.assertEqual(self.decide(verdict(rules.DUE, due)), (job.BEFORE_LAUNCH, None))

    def test_the_window_opening_on_launch_day_counts(self):
        launched = datetime.date(2027, 1, 5)
        due = launched + datetime.timedelta(days=30)
        self.assertEqual(self.decide(verdict(rules.DUE, due), launched=launched)[0], job.MAKE)

    def test_no_launch_day_makes_nothing(self):
        self.assertEqual(self.decide(verdict(rules.DUE, self.TODAY), launched=None)[0], job.BEFORE_LAUNCH)

    def test_only_due_and_coming_due_act(self):
        due = self.TODAY
        for status in (rules.UP_TO_DATE, rules.DECLINED, rules.NOT_APPROPRIATE, rules.NOT_YET_DUE, rules.ORDERED,
                       rules.ABNORMAL_RESULT, rules.DOES_NOT_APPLY, rules.NEEDS_INFO):
            self.assertEqual(self.decide(verdict(status, due))[0], job.NOT_DUE, status)

    def test_a_blocking_open_order_stops_it_and_a_stale_one_does_not(self):
        due = self.TODAY + datetime.timedelta(days=10)
        fresh = job.OpenOrder(1, 'breast', 'Mammogram', None, self.TODAY, job.MATCHED, True)
        stale = job.OpenOrder(2, 'breast', 'Mammogram', None, datetime.date(2020, 1, 1), job.MATCHED, False)
        self.assertEqual(self.decide(verdict(rules.COMING_DUE, due), orders=[fresh])[0], job.OPEN_ORDER)
        self.assertEqual(self.decide(verdict(rules.COMING_DUE, due), orders=[stale])[0], job.MAKE)

    def test_one_todo_per_cycle(self):
        due = self.TODAY + datetime.timedelta(days=10)
        made = [(7, 'breast', '%s|' % due.isoformat())]
        self.assertEqual(self.decide(verdict(rules.COMING_DUE, due), made=made)[0], job.ALREADY_MADE)

    def test_a_lapsed_order_is_a_new_cycle_on_the_same_due_date(self):
        due = self.TODAY - datetime.timedelta(days=5)
        plan = SimpleNamespace(ordered_on=datetime.date(2026, 11, 1))
        made = [(7, 'breast', '%s|' % due.isoformat())]
        outcome, cycle = self.decide(verdict(rules.DUE, due), made=made, plan=plan, launched=datetime.date(2026, 10, 1))
        self.assertEqual((outcome, cycle), (job.MAKE, '%s|2026-11-01' % due.isoformat()))

    def test_a_chart_without_fit_and_well_gets_none(self):
        due = self.TODAY + datetime.timedelta(days=10)
        self.assertEqual(self.decide(verdict(rules.COMING_DUE, due), has_problem=False)[0], job.NO_FIT_AND_WELL)


class OpenOrderRuleTests(SimpleTestCase):
    TODAY = datetime.date(2027, 3, 1)

    def test_the_jobs_own_todo_always_blocks(self):
        self.assertTrue(job.blocks(job.AUTOMATIC, datetime.date(2019, 1, 1), None, self.TODAY))

    def test_any_other_blocks_while_fresh_or_dated_ahead(self):
        self.assertTrue(job.blocks(job.MATCHED, self.TODAY - datetime.timedelta(days=364), None, self.TODAY))
        self.assertFalse(job.blocks(job.MATCHED, self.TODAY - datetime.timedelta(days=365), None, self.TODAY))
        self.assertTrue(job.blocks(job.LEGACY, None, self.TODAY, self.TODAY))
        self.assertFalse(job.blocks(job.LEGACY, None, self.TODAY - datetime.timedelta(days=1), self.TODAY))
        self.assertFalse(job.blocks(job.MATCHED, None, None, self.TODAY))

    def test_classify(self):
        self.assertEqual(job.classify('anything', linked_screening='colon'), ('colon', job.AUTOMATIC))
        self.assertEqual(job.classify('Screening mammogram'), ('breast', job.MATCHED))
        self.assertEqual(job.classify('review colorectal cancer risk assessment', colon_cancer_id=3),
                         ('colon', job.LEGACY))
        self.assertEqual(job.classify('CMP'), (None, None))


def dob(age, days_after_birthday=10):
    day = rules.add_years(timezone.localdate(), -age) - datetime.timedelta(days=days_after_birthday)
    return timezone.make_aware(datetime.datetime(day.year, day.month, day.day), timezone.get_default_timezone())


@override_settings(SCREENING_ENABLED=True)
class NightlyJobTests(TestCase):
    """A 56-year-old woman whose last mammogram was 2 years less 20 days ago:
    her mammogram is due in 20 days, so its window opened 10 days ago."""

    def setUp(self):
        self.today = timezone.localdate()
        self.doctor = self.person('nj_doc', 'physician', first='Ann', last='Doe')
        self.patient = self.person('nj_pt', 'patient')
        UserProfile.objects.filter(user=self.patient).update(sex='female', date_of_birth=dob(56))
        PatientController.objects.create(physician=self.doctor, patient=self.patient)
        self.fit_and_well = Problem.objects.create(patient=self.patient, problem_name='Fit and well',
                                                   concept_id=job.FIT_AND_WELL)
        self.mammogram_on = rules.add_years(self.today + datetime.timedelta(days=20), -2)
        ScreeningEvent.objects.create(patient=self.patient, screening='breast', test_type='mammogram',
                                      performed_on=self.mammogram_on, result='normal', source='staff')
        # Colon, cervix: done recently, so only breast acts.
        ScreeningEvent.objects.create(patient=self.patient, screening='colon', test_type='colonoscopy',
                                      performed_on=self.today - datetime.timedelta(days=100), result='normal',
                                      source='staff')
        ScreeningEvent.objects.create(patient=self.patient, screening='cervix', test_type='cotest',
                                      performed_on=self.today - datetime.timedelta(days=100), result='normal',
                                      source='staff')
        self.launched = self.today - datetime.timedelta(days=60)

    def person(self, name, role, first='', last=''):
        user = User.objects.create_user(username=name, password='x', first_name=first, last_name=last)
        UserProfile.objects.create(user=user, role=role)
        return user

    def run_job(self, apply=True, **kwargs):
        kwargs.setdefault('launched', self.launched)
        return job.run(today=self.today, apply=apply, **kwargs)

    def test_it_makes_the_todo_the_plan_describes(self):
        summary = self.run_job()
        self.assertEqual((summary['made'], summary['by_screening']), (1, {'breast': 1}))
        todo = ToDo.objects.get(patient=self.patient)
        due = self.mammogram_on.replace(year=self.mammogram_on.year + 2)
        self.assertEqual(todo.todo, 'Breast cancer screening due')
        self.assertEqual(todo.problem, self.fit_and_well)
        self.assertEqual(timezone.localtime(todo.due_date).date(), due)
        self.assertIsNone(todo.user)
        self.assertFalse(todo.accomplished)
        self.assertEqual([l.name for l in todo.labels.all()], ['screening'])
        self.assertEqual(list(TaggedToDoOrder.objects.filter(todo=todo).values_list('user_id', flat=True)),
                         [self.doctor.id])
        rows = list(TodoActivity.objects.filter(todo=todo).order_by('id').values_list('activity', 'author_id'))
        self.assertEqual(rows, [
            ('Added todo: Breast cancer screening due (made automatically, 30 days before the due date)', None),
            ('Tagged Ann Doe', None),
        ])
        link = ScreeningTodo.objects.get()
        self.assertEqual((link.todo_id, link.screening, link.due_on, link.cycle),
                         (todo.id, 'breast', due, '%s|' % due.isoformat()))
        self.assertEqual(summary['todo_ids'], [todo.id])

    def test_it_writes_nothing_on_the_problem_and_moves_the_stamp(self):
        PatientMutationStamp.objects.all().delete()
        authenticated = Problem.objects.get(id=self.fit_and_well.id).authenticated
        self.run_job()
        self.assertFalse(ProblemActivity.objects.filter(problem=self.fit_and_well).exists())
        self.assertEqual(Problem.objects.get(id=self.fit_and_well.id).authenticated, authenticated)
        self.assertTrue(PatientMutationStamp.objects.filter(patient_id=self.patient.id).exists())

    def test_it_reuses_the_shared_screening_label(self):
        shared = Label.objects.create(name='screening', css_class='todo-label-yellow', is_all=True)
        Label.objects.create(name='Screening', css_class='', is_all=False)
        self.run_job()
        self.assertEqual(list(ToDo.objects.get(patient=self.patient).labels.all()), [shared])
        self.assertEqual(Label.objects.filter(name__iexact='screening').count(), 2)

    def test_a_dry_run_makes_nothing(self):
        summary = self.run_job(apply=False)
        self.assertEqual(summary['would_make'], 1)
        self.assertFalse(ToDo.objects.exists())
        self.assertFalse(ScreeningTodo.objects.exists())

    def test_the_second_night_makes_nothing_more(self):
        self.run_job()
        summary = self.run_job()
        self.assertEqual(summary['made'], 0)
        self.assertEqual(summary['skipped'][job.OPEN_ORDER], 1)
        self.assertEqual(ToDo.objects.count(), 1)

    def test_a_checked_off_todo_is_not_made_again_for_the_same_cycle(self):
        self.run_job()
        ToDo.objects.filter(patient=self.patient).update(accomplished=True)
        summary = self.run_job()
        self.assertEqual((summary['made'], summary['skipped'][job.ALREADY_MADE]), (0, 1))

    def test_a_deleted_todo_is_not_made_again_either(self):
        self.run_job()
        ToDo.objects.filter(patient=self.patient).delete()
        self.assertIsNone(ScreeningTodo.objects.get().todo)
        self.assertEqual(self.run_job()['made'], 0)

    def test_a_screening_already_in_its_window_at_launch_never_gets_one(self):
        summary = self.run_job(launched=self.today - datetime.timedelta(days=5))
        self.assertEqual((summary['made'], summary['skipped'][job.BEFORE_LAUNCH] >= 1), (0, True))
        self.assertFalse(ToDo.objects.exists())

    def test_an_overdue_screening_at_launch_is_backlog_not_a_todo(self):
        ScreeningEvent.objects.filter(screening='breast').update(performed_on=self.today - datetime.timedelta(days=900))
        found = job.review(self.today, self.today - datetime.timedelta(days=5))
        self.assertEqual(found.candidates, [])
        self.assertEqual([(p, k) for p, k, _, _ in found.backlog], [(self.patient.id, 'breast')])

    def test_a_fresh_open_mammogram_order_blocks_and_a_stale_one_does_not(self):
        order = ToDo.objects.create(patient=self.patient, problem=self.fit_and_well, todo='Mammogram')
        self.assertEqual(self.run_job(apply=False)['skipped'][job.OPEN_ORDER], 1)
        ToDo.objects.filter(id=order.id).update(created_on=timezone.now() - datetime.timedelta(days=400))
        self.assertEqual(self.run_job(apply=False)['would_make'], 1)

    def test_an_old_colon_module_todo_blocks_colon(self):
        ScreeningEvent.objects.filter(screening='colon').update(
            performed_on=rules.add_years(self.today + datetime.timedelta(days=15), -10))
        colon = ColonCancerScreening.objects.create(patient=self.patient, problem=self.fit_and_well)
        ToDo.objects.create(patient=self.patient, problem=self.fit_and_well, colon_cancer=colon,
                            todo='review colorectal cancer risk assessment',
                            due_date=timezone.now() + datetime.timedelta(days=200))
        summary = self.run_job(apply=False)
        self.assertEqual(summary['by_screening'], {'breast': 1})
        self.assertEqual(summary['skipped'][job.OPEN_ORDER], 1)

    def test_declined_ordered_and_not_appropriate_get_none(self):
        for fields in ({'declined_on': self.today}, {'ordered_on': self.today},
                       {'not_appropriate_at': timezone.now()}):
            ScreeningPlan.objects.update_or_create(patient=self.patient, screening='breast', defaults=dict(
                {'declined_on': None, 'ordered_on': None, 'not_appropriate_at': None}, **fields))
            self.assertEqual(self.run_job(apply=False)['would_make'], 0, fields)

    def test_a_lapsed_order_brings_a_new_todo(self):
        self.run_job()
        ToDo.objects.filter(patient=self.patient).update(accomplished=True)
        ScreeningPlan.objects.create(patient=self.patient, screening='breast',
                                     ordered_on=self.today - datetime.timedelta(days=91))
        summary = self.run_job()
        self.assertEqual(summary['made'], 1)
        self.assertEqual(ScreeningTodo.objects.count(), 2)

    def test_inactive_patients_and_charts_without_fit_and_well(self):
        self.fit_and_well.delete()
        summary = self.run_job()
        self.assertEqual((summary['made'], summary['skipped'][job.NO_FIT_AND_WELL]), (0, 1))
        User.objects.filter(id=self.patient.id).update(is_active=False)
        self.assertEqual(self.run_job(apply=False)['patients'], 0)

    def test_an_untagged_todo_when_the_physician_left(self):
        User.objects.filter(id=self.doctor.id).update(is_active=False)
        summary = self.run_job()
        self.assertEqual((summary['made'], summary['untagged']), (1, 1))
        self.assertFalse(TaggedToDoOrder.objects.exists())

    def test_the_cap_leaves_the_rest_for_the_next_night(self):
        second = self.person('nj_pt2', 'patient')
        UserProfile.objects.filter(user=second).update(sex='female', date_of_birth=dob(60))
        Problem.objects.create(patient=second, problem_name='Fit and well', concept_id=job.FIT_AND_WELL)
        ScreeningEvent.objects.create(patient=second, screening='breast', test_type='mammogram', result='normal',
                                      performed_on=self.mammogram_on - datetime.timedelta(days=3), source='staff')
        summary = self.run_job(limit=1)
        self.assertEqual((summary['made'], summary['waiting_for_cap']), (1, 1))
        # Oldest due date first: the second patient's mammogram is due 3 days sooner.
        self.assertEqual(ToDo.objects.get().patient_id, second.id)

    def test_the_forecast_counts_the_night_each_window_opens(self):
        ScreeningEvent.objects.filter(screening='breast').update(
            performed_on=rules.add_years(self.today + datetime.timedelta(days=40), -2))
        nights = job.forecast(self.today, self.launched, 15)
        made = [(day, counts) for day, counts in nights if counts]
        self.assertEqual(made, [(self.today + datetime.timedelta(days=10), {'breast': 1})])
        self.assertFalse(ToDo.objects.exists())


@override_settings(SCREENING_ENABLED=True)
class CommandTests(TestCase):

    def call(self, *args):
        out = StringIO()
        call_command('make_screening_todos', *args, stdout=out)
        return out.getvalue()

    def test_apply_needs_the_module_on_and_a_launch_day(self):
        with override_settings(SCREENING_LAUNCHED_ON=''):
            with self.assertRaises(CommandError):
                self.call('--apply')
        with override_settings(SCREENING_ENABLED=False, SCREENING_LAUNCHED_ON='2027-01-05'):
            with self.assertRaises(CommandError):
                self.call('--apply')

    def test_apply_refuses_dry_run_options(self):
        with override_settings(SCREENING_LAUNCHED_ON='2027-01-05'):
            with self.assertRaises(CommandError):
                self.call('--apply', '--launch', '2027-01-05')

    def test_a_dry_run_prints_one_json_summary_line(self):
        out = self.call('--launch', '2027-01-05', '--today', '2027-03-01')
        summary = json.loads(out.splitlines()[0])
        self.assertEqual((summary['event'], summary['apply'], summary['would_make']), ('screening_todos', False, 0))

    def test_the_forecast_and_backlog_run(self):
        forecast = json.loads(self.call('--launch', '2027-01-05', '--days', '3').splitlines()[0])
        self.assertEqual((forecast['event'], len(forecast['nights'])), ('screening_todo_forecast', 3))
        backlog = json.loads(self.call('--backlog').splitlines()[0])
        self.assertEqual(backlog['event'], 'screening_backlog')
