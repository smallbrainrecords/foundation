"""The diabetic eye exam (2026-12-03; rules version 2; SBR1
PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md, build step 2).

Owner decisions this pins: every year, every 2 years after an exam with no
retinopathy; shown on Fit and well and on the diabetes problem (one server
answer, `diabetes_problem_ids`); its todos count "newly due" from the eye
exam's own launch day. Choices made while building (in CLAUDE.md): adults
18 and older, no upper age; an exam that found retinopathy keeps the yearly
interval instead of waiting for a physician's date; the todo goes on the
diabetes problem.
"""
import datetime
import json
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from emr import screening as rules
from emr import screening_diabetes
from emr import screening_todos as job
from emr.models import PatientController, PhysicianTeam, Problem, ScreeningEvent, ToDo, UserProfile

# The same list as the app's DiabeticEyeTests.diabetesVectors
# (SBR1Tests/DiabeticEyeTests.swift). Change both or neither.
DIABETES_VECTORS = [
    ('Diabetes mellitus type 2 (disorder)', 'E11.9', True),
    ('Diabetic peripheral neuropathy (disorder)', 'E11.42', True),
    ('Diabetes mellitus type 1 (disorder)', 'E10.9', True),
    ('Diabetic foot ulcer (disorder)', 'E13.621', True),
    ('diabetes type ii', '', True),
    ('Diabetes type ii', None, True),
    ('Gestational diabetes mellitus (disorder)', 'O24.419', False),
    ('gestational diabetes mellitus (disorder)', '', False),
    ('Prediabetes', 'R73.03', False),
    ('Prediabetes', '', False),
    ('Blood glucose abnormal (finding)', 'R73.09', False),
    ('Diabetes insipidus', 'E23.2', False),
    ('Diabetes insipidus', '', False),
    ('Hypertension', 'I10', False),
]


def event(performed_on, result, test_type='eye_exam'):
    return SimpleNamespace(screening=rules.DIABETIC_EYE, test_type=test_type, performed_on=performed_on,
                           result=result, source='report', document_id=1, entered_at=None, id=1)


class DiabeticEyeRuleTests(SimpleTestCase):
    TODAY = datetime.date(2026, 12, 3)
    DOB = datetime.date(1960, 4, 1)

    def status(self, events=(), diabetes=True, birth_date=DOB):
        return rules.status(rules.DIABETIC_EYE, self.TODAY, birth_date=birth_date, sex='male',
                            events=events, diabetes=diabetes)

    def test_rules_version(self):
        self.assertEqual(rules.RULE_VERSION, 3)      # the eye exam arrived in 2

    def test_no_retinopathy_covers_two_years(self):
        verdict = self.status([event(datetime.date(2025, 6, 1), rules.NORMAL)])
        self.assertEqual((verdict.status, verdict.due_on), (rules.UP_TO_DATE, datetime.date(2027, 6, 1)))
        self.assertIn('every 2 years', verdict.reason)

    def test_a_result_not_stated_covers_one_year(self):
        verdict = self.status([event(datetime.date(2025, 6, 1), rules.NOT_STATED)])
        self.assertEqual((verdict.status, verdict.due_on), (rules.DUE, datetime.date(2026, 6, 1)))

    def test_retinopathy_keeps_the_yearly_interval(self):
        verdict = self.status([event(datetime.date(2026, 6, 1), rules.ABNORMAL)])
        self.assertEqual((verdict.status, verdict.due_on), (rules.UP_TO_DATE, datetime.date(2027, 6, 1)))
        self.assertEqual(verdict.covering.performed_on, datetime.date(2026, 6, 1))

    def test_retinal_photos_count(self):
        verdict = self.status([event(datetime.date(2026, 3, 1), rules.NORMAL, 'retinal_photo')])
        self.assertEqual(verdict.due_on, datetime.date(2028, 3, 1))

    def test_no_diabetes_no_eye_exam(self):
        for diabetes in (None, False):
            verdict = self.status(diabetes=diabetes)
            self.assertEqual((verdict.status, verdict.reason), (rules.DOES_NOT_APPLY, 'For patients with diabetes.'))

    def test_with_no_exam_it_is_owed_from_the_day_diabetes_reached_the_chart(self):
        verdict = self.status(diabetes=datetime.date(2019, 3, 4))
        self.assertEqual((verdict.status, verdict.due_on), (rules.DUE, datetime.date(2019, 3, 4)))
        self.assertIn('no eye exam on record since 3/4/2019', verdict.reason)

    def test_with_no_known_day_it_is_owed_from_18(self):
        verdict = self.status(diabetes=True, birth_date=datetime.date(2009, 6, 1))
        self.assertEqual((verdict.status, verdict.due_on), (rules.NOT_YET_DUE, datetime.date(2027, 6, 1)))

    def test_off_unless_switched_on(self):
        with override_settings(SCREENING_ENABLED=True, SCREENING_DIABETIC_EYE_ENABLED=False):
            self.assertNotIn(rules.DIABETIC_EYE, rules.enabled_screenings())
            self.assertFalse(rules.is_in_use(rules.DIABETIC_EYE))
        with override_settings(SCREENING_ENABLED=False, SCREENING_DIABETIC_EYE_ENABLED=True):
            self.assertFalse(rules.is_in_use(rules.DIABETIC_EYE))
        with override_settings(SCREENING_ENABLED=True, SCREENING_DIABETIC_EYE_ENABLED=True):
            self.assertEqual(rules.enabled_screenings()[-1], rules.DIABETIC_EYE)

    def test_who_has_diabetes(self):
        for name, icd10, expected in DIABETES_VECTORS:
            with self.subTest(name=name, icd10=icd10):
                self.assertEqual(screening_diabetes.is_diabetes(name, icd10), expected)


def _dob(age):
    day = rules.add_years(timezone.localdate(), -age) - datetime.timedelta(days=10)
    return timezone.make_aware(datetime.datetime(day.year, day.month, day.day), timezone.get_default_timezone())


@override_settings(SCREENING_ENABLED=True, SCREENING_DIABETIC_EYE_ENABLED=True)
class DiabeticEyeChartTests(TestCase):

    def setUp(self):
        self.today = timezone.localdate()

        def person(name, role):
            user = User.objects.create_user(username=name, password='x', first_name=name, last_name='Test')
            UserProfile.objects.create(user=user, role=role)
            return user
        self.doctor = person('eye_doc', 'physician')
        self.nurse = person('eye_nurse', 'nurse')
        PhysicianTeam.objects.create(physician=self.doctor, member=self.nurse)
        self.patient = person('eye_pt', 'patient')
        self.plain = person('eye_plain', 'patient')
        for patient in (self.patient, self.plain):
            UserProfile.objects.filter(user=patient).update(sex='male', date_of_birth=_dob(60))
            PatientController.objects.create(physician=self.doctor, patient=patient)
            Problem.objects.create(patient=patient, problem_name='Fit and well', concept_id=job.FIT_AND_WELL)
        self.neuropathy = Problem.objects.create(patient=self.patient, problem_name='Diabetic neuropathy (disorder)',
                                                 icd10_code='E11.40', concept_id='230572002')
        self.diabetes = Problem.objects.create(patient=self.patient, problem_name='Diabetes mellitus type 2 (disorder)',
                                               icd10_code='E11.9', concept_id='44054006')
        Problem.objects.create(patient=self.patient, problem_name='Prediabetes', icd10_code='R73.03')
        Problem.objects.create(patient=self.plain, problem_name='Prediabetes', icd10_code='R73.03')
        added = timezone.make_aware(datetime.datetime(2019, 3, 4, 12))
        Problem.objects.filter(id__in=[self.neuropathy.id, self.diabetes.id]).update(start_date=added)

    def screenings(self, patient):
        client = Client()
        client.force_login(self.nurse)
        response = client.get('/api/patient/%d/screenings' % patient.id)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_the_diabetes_problem_comes_first(self):
        found = screening_diabetes.diabetes_problems([self.patient.id, self.plain.id])
        self.assertEqual([p.problem_id for p in found[self.patient.id]], [self.diabetes.id, self.neuropathy.id])
        self.assertNotIn(self.plain.id, found)
        self.assertEqual(screening_diabetes.since(found[self.patient.id]), datetime.date(2019, 3, 4))

    def test_listed_with_the_diabetes_problems_for_a_patient_with_diabetes(self):
        answer = self.screenings(self.patient)
        keys = [row['screening'] for row in answer['screenings']]
        self.assertEqual(keys[-1], 'diabetic_eye')
        self.assertEqual(answer['rule_version'], 3)
        self.assertEqual(answer['patient']['diabetes_problem_ids'], [self.diabetes.id, self.neuropathy.id])
        eye = answer['screenings'][-1]
        self.assertEqual(eye['status'], 'due')
        self.assertEqual(eye['rule']['result_words'], {'normal': 'no retinopathy', 'abnormal': 'retinopathy'})
        self.assertEqual((eye['rule']['normal_years'], eye['rule']['abnormal_years']), (2, 1))
        self.assertEqual(eye['rule']['code'], '')

    def test_not_listed_for_a_patient_without_diabetes(self):
        answer = self.screenings(self.plain)
        self.assertNotIn('diabetic_eye', [row['screening'] for row in answer['screenings']])
        self.assertEqual(answer['patient']['diabetes_problem_ids'], [])

    def test_switched_off_it_is_not_listed_and_its_routes_refuse(self):
        with override_settings(SCREENING_DIABETIC_EYE_ENABLED=False):
            answer = self.screenings(self.patient)
            self.assertNotIn('diabetic_eye', [row['screening'] for row in answer['screenings']])
            self.assertEqual(answer['patient']['diabetes_problem_ids'], [])
            client = Client()
            client.force_login(self.nurse)
            refused = client.post('/api/patient/%d/screening/diabetic_eye/event' % self.patient.id,
                                  json.dumps({'test_type': 'eye_exam', 'performed_on': '2026-01-05'}),
                                  content_type='application/json')
            self.assertEqual((refused.status_code, refused.json()['error']), (404, 'unknown_screening'))

    def test_recording_an_exam_with_no_retinopathy(self):
        client = Client()
        client.force_login(self.nurse)
        done = self.today - datetime.timedelta(days=200)
        response = client.post('/api/patient/%d/screening/diabetic_eye/event' % self.patient.id,
                               json.dumps({'test_type': 'eye_exam', 'performed_on': done.isoformat(),
                                           'result': 'normal'}),
                               content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['screening']
        self.assertEqual(row['status'], 'up_to_date')
        self.assertEqual(row['due_on'], rules.add_years(done, 2).isoformat())

    def test_the_todo_goes_on_the_diabetes_problem_from_the_eye_launch_day(self):
        ScreeningEvent.objects.create(patient=self.patient, screening='diabetic_eye', test_type='eye_exam',
                                      performed_on=rules.add_years(self.today + datetime.timedelta(days=20), -1),
                                      result='not_stated', source='staff')
        launched = self.today - datetime.timedelta(days=60)
        with override_settings(SCREENING_DIABETIC_EYE_LAUNCHED_ON=''):
            summary = job.run(today=self.today, launched=launched, apply=True, patient_ids=[self.patient.id])
            self.assertNotIn('diabetic_eye', summary['by_screening'])
        with override_settings(SCREENING_DIABETIC_EYE_LAUNCHED_ON=launched.isoformat()):
            summary = job.run(today=self.today, launched=launched, apply=True, patient_ids=[self.patient.id])
        self.assertEqual(summary['by_screening'].get('diabetic_eye'), 1)
        todo = ToDo.objects.get(patient=self.patient, todo='Diabetic eye exam due')
        self.assertEqual(todo.problem_id, self.diabetes.id)

    def test_a_patient_without_diabetes_gets_no_eye_todo(self):
        launched = self.today - datetime.timedelta(days=400)
        with override_settings(SCREENING_DIABETIC_EYE_LAUNCHED_ON=launched.isoformat()):
            summary = job.run(today=self.today, launched=launched, apply=False, patient_ids=[self.plain.id])
        self.assertNotIn('diabetic_eye', summary['by_screening'])
