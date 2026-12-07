"""Facts the screenings share (2026-12-07, owner decisions).

  * Smoking history is set once for the chart, by any staff member, and both
    the lung and the aortic aneurysm screening read it. A later check-in
    answer still wins. It leaves a "Tobacco" line in My Story's Behaviors,
    which nothing reads back.
  * Prostate cancer screening: a decision, not a standing order. Offered at
    55 to 69; a high-risk man from 40; a PSA every 2 years; listed only
    while switched on; the nightly job never makes its todo.
  * `import_prostate_notes` fills risk and "declined" from the "prostate:"
    notes the practice wrote on Fit and well.
"""
import datetime
import json
from io import StringIO
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from emr import screening as rules
from emr import screening_check_in, screening_orders, screening_todos
from emr import smoking as smoking_record
from emr.management.commands import import_prostate_notes as importer
from emr.models import (CheckInSession, MyStoryTab, MyStoryTextComponent, MyStoryTextComponentEntry,
                        PatientController, PatientMutationStamp, PhysicianTeam, Problem, ProblemNote,
                        ScreeningPlan, SmokingHistory, UserProfile)

TODAY = datetime.date(2026, 12, 7)


def born(age, today=TODAY):
    return rules.add_years(today, -age) - datetime.timedelta(days=10)


def dob(age):
    day = born(age, timezone.localdate())
    return timezone.make_aware(datetime.datetime(day.year, day.month, day.day), timezone.get_default_timezone())


def user(name, role, **profile):
    person = User.objects.create_user(username=name, password='top_secret', email='%s@example.com' % name,
                                      first_name=name.title(), last_name='Test')
    UserProfile.objects.create(user=person, role=role, **profile)
    return person


class ProstateRuleTests(SimpleTestCase):

    def status(self, age, sex='male', plan=None, events=()):
        return rules.status(rules.PROSTATE, TODAY, birth_date=born(age), sex=sex, plan=plan, events=events)

    def plan(self, **fields):
        base = dict(risk='normal', risk_set_at=None, next_due=None, next_due_set_at=None, declined_on=None,
                    not_appropriate_at=None, not_appropriate_reason='', ordered_on=None)
        base.update(fields)
        return SimpleNamespace(**base)

    def psa(self, days_ago, result='normal'):
        return SimpleNamespace(screening=rules.PROSTATE, test_type='psa', result=result, result_detail='',
                               performed_on=TODAY - datetime.timedelta(days=days_ago), entered_at=None, id=1,
                               source='staff', document_id=None)

    def test_the_rule_is_a_shared_decision_with_no_automatic_todo(self):
        rule = rules.RULES[rules.PROSTATE]
        self.assertEqual((rule.sex, rule.min_age, rule.max_age, rule.intervals), ('male', 55, 69, {'psa': 2}))
        self.assertEqual((rule.high_risk_min_age, rule.shared_decision, rule.automatic_todo), (40, True, False))
        self.assertEqual(rule.code, 'Z12.5')
        self.assertEqual(rules.RULE_VERSION, 3)
        # Every other screening still gets its todo.
        self.assertTrue(all(r.automatic_todo for k, r in rules.RULES.items() if k != rules.PROSTATE))

    def test_offered_at_55_to_69(self):
        self.assertEqual(self.status(50).status, rules.NOT_YET_DUE)
        due = self.status(56)
        self.assertEqual(due.status, rules.DUE)
        self.assertIn('a decision to make together', due.reason)
        self.assertEqual(self.status(72).status, rules.DOES_NOT_APPLY)
        self.assertEqual(self.status(60, sex='female').status, rules.DOES_NOT_APPLY)

    def test_high_risk_starts_at_40(self):
        high = self.plan(risk='high')
        young = self.status(38, plan=high)
        self.assertEqual(young.status, rules.NOT_YET_DUE)
        self.assertEqual(young.due_on, rules.add_years(born(38), 40))
        self.assertIn('High risk: starts at 40', young.reason)
        self.assertEqual(self.status(45, plan=high).status, rules.DUE)
        # Normal risk at 45 waits for 55.
        self.assertEqual(self.status(45).status, rules.NOT_YET_DUE)

    def test_a_psa_counts_two_years(self):
        done = self.status(60, events=[self.psa(200)])
        self.assertEqual(done.status, rules.UP_TO_DATE)
        self.assertEqual(done.due_on, rules.add_years(TODAY - datetime.timedelta(days=200), 2))
        self.assertEqual(self.status(60, events=[self.psa(800)]).status, rules.DUE)
        self.assertEqual(self.status(60, events=[self.psa(30, result='abnormal')]).status, rules.ABNORMAL_RESULT)

    def test_declining_comes_back_a_year_later(self):
        declined = self.status(60, plan=self.plan(declined_on=TODAY - datetime.timedelta(days=100)))
        self.assertEqual(declined.status, rules.DECLINED)
        again = self.status(60, plan=self.plan(declined_on=TODAY - datetime.timedelta(days=400)))
        self.assertEqual(again.status, rules.DUE)

    def test_high_risk_elsewhere_is_unchanged(self):
        # Colon has no starting age for high risk: due at once, at any age.
        colon = rules.status(rules.COLON, TODAY, birth_date=born(30), sex='male', plan=self.plan(risk='high'))
        self.assertEqual(colon.status, rules.DUE)

    def test_listed_only_while_switched_on(self):
        with override_settings(SCREENING_ENABLED=True):
            self.assertNotIn(rules.PROSTATE, rules.enabled_screenings())
            self.assertFalse(rules.is_in_use(rules.PROSTATE))
        with override_settings(SCREENING_ENABLED=True, SCREENING_PROSTATE_ENABLED=True):
            self.assertEqual(rules.enabled_screenings()[:7],
                             rules.SCREENINGS + (rules.PROSTATE,))
            self.assertTrue(rules.is_in_use(rules.PROSTATE))
        with override_settings(SCREENING_ENABLED=False, SCREENING_PROSTATE_ENABLED=True):
            self.assertFalse(rules.is_in_use(rules.PROSTATE))


class SmokingRecordWordsTests(SimpleTestCase):

    def test_the_record_in_words(self):
        self.assertEqual(smoking_record.words('never', None, None), 'Never smoked')
        self.assertEqual(smoking_record.words('former', 30, 2010), 'Former smoker, 30 pack-years, quit 2010')
        self.assertEqual(smoking_record.words('former', None, None), 'Former smoker')
        self.assertEqual(smoking_record.words('current', 22.5, None), 'Current smoker, 22.5 pack-years')

    def test_what_it_stores(self):
        today = datetime.date(2026, 12, 7)
        self.assertEqual(smoking_record.clean('never', 40, 2001, today), ('never', None, None))
        self.assertEqual(smoking_record.clean('current', 20, 2001, today), ('current', 20.0, None))
        self.assertEqual(smoking_record.clean('former', 20, 2001, today), ('former', 20.0, 2001))
        for bad, error in ((('sometimes', None, None), 'status_invalid'),
                           (('former', -1, None), 'pack_years_invalid'),
                           (('former', 'lots', None), 'pack_years_invalid'),
                           (('former', 10, 2027), 'quit_year_invalid'),
                           (('former', 10, 1999.5), 'quit_year_invalid')):
            with self.subTest(bad=bad):
                with self.assertRaises(smoking_record.Refused) as raised:
                    smoking_record.clean(*bad, today=today)
                self.assertEqual(raised.exception.error, error)


@override_settings(SCREENING_ENABLED=True)
class SmokingHistoryRouteTests(TestCase):

    def setUp(self):
        self.doctor = user('smk_doc', 'physician')
        self.nurse = user('smk_nurse', 'nurse')
        self.secretary = user('smk_sec', 'secretary')
        self.outsider = user('smk_other', 'nurse')
        self.patient = user('smk_pt', 'patient', sex='male', date_of_birth=dob(66))
        self.stranger = user('smk_pt2', 'patient', sex='male', date_of_birth=dob(66))
        for member in (self.nurse, self.secretary):
            PhysicianTeam.objects.create(physician=self.doctor, member=member)
        PatientController.objects.create(physician=self.doctor, patient=self.patient)

    def send(self, who, method, tail, body=None, patient=None):
        client = Client()
        if who is not None:
            client.force_login(who)
        return client.generic(method, '/api/patient/%d/%s' % ((patient or self.patient).id, tail),
                              json.dumps(body or {}), content_type='application/json')

    def set(self, who=None, **body):
        return self.send(who or self.nurse, 'POST', 'smoking-history', body)

    def rows(self, response):
        return {row['screening']: row for row in response.json()['screenings']}

    def behaviors(self):
        tab = MyStoryTab.objects.create(name='Behaviors', patient=self.stranger, author=self.doctor,
                                        is_all=True, private=False)
        MyStoryTextComponent.objects.create(name='Substance Use', tab=tab, patient=self.stranger,
                                            author=self.doctor, is_all=True, private=False)
        return tab

    def test_never_smoked_is_said_once_for_lung_and_the_aneurysm(self):
        before = self.rows(self.send(self.nurse, 'GET', 'screenings'))
        self.assertEqual((before['lung']['status'], before['aaa']['status']), ('needs_info', 'needs_info'))
        response = self.set(status='never')
        self.assertEqual(response.status_code, 200, response.content)
        after = self.rows(response)
        self.assertEqual((after['lung']['status'], after['aaa']['status']), ('does_not_apply', 'does_not_apply'))
        self.assertEqual(after['aaa']['reason'], 'Never smoked.')
        facts = response.json()['patient']['smoking']
        self.assertEqual((facts['status'], facts['words']), ('never', 'Never smoked'))
        self.assertTrue(facts['from'].startswith('Smk_Nurse Test, '))
        row = SmokingHistory.objects.get(patient=self.patient)
        self.assertEqual((row.status, row.set_by_id), ('never', self.nurse.id))

    def test_any_staff_role_may_set_it_and_setting_again_replaces(self):
        self.assertEqual(self.set(self.secretary, status='current', pack_years=25).status_code, 200)
        answer = self.set(self.doctor, status='former', pack_years=25, quit_year=2020)
        rows = self.rows(answer)
        self.assertEqual(rows['aaa']['status'], 'due')
        self.assertEqual(rows['lung']['status'], 'due')
        self.assertEqual(SmokingHistory.objects.filter(patient=self.patient).count(), 1)
        self.assertEqual(answer.json()['patient']['smoking']['words'], 'Former smoker, 25 pack-years, quit 2020')

    def test_who_is_refused(self):
        self.assertEqual(self.set(self.patient, status='never').status_code, 404)
        # A nurse on no team of this chart's physician.
        refused = self.set(self.outsider, status='never')
        self.assertEqual(refused.status_code, 404)
        self.assertIn(self.send(None, 'POST', 'smoking-history', {'status': 'never'}).status_code, (302, 401))
        self.assertEqual(self.send(self.nurse, 'GET', 'smoking-history').status_code, 405)
        with override_settings(SCREENING_ENABLED=False):
            off = self.set(status='never')
            self.assertEqual((off.status_code, off.json()), (503, {'error': 'screening_disabled'}))
        self.assertFalse(SmokingHistory.objects.exists())

    def test_a_bad_value_writes_nothing(self):
        for body, error in (({'status': 'no'}, 'status_invalid'), ({}, 'status_invalid'),
                            ({'status': 'former', 'pack_years': 900}, 'pack_years_invalid'),
                            ({'status': 'former', 'quit_year': 1492}, 'quit_year_invalid')):
            with self.subTest(body=body):
                refused = self.set(**body)
                self.assertEqual((refused.status_code, refused.json()), (400, {'error': error}))
        self.assertFalse(SmokingHistory.objects.exists())

    def test_it_moves_the_charts_stamp(self):
        self.assertFalse(PatientMutationStamp.objects.filter(patient=self.patient).exists())
        self.set(status='never')
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_my_story_gets_a_tobacco_line_under_behaviors(self):
        tab = self.behaviors()
        response = self.set(status='former', pack_years=30, quit_year=2010)
        self.assertTrue(response.json()['in_my_story'])
        component = MyStoryTextComponent.objects.get(tab=tab, name='Tobacco')
        self.assertEqual((component.is_all, component.private, component.author_id, component.concept_id),
                         (True, False, self.doctor.id, '229819007'))
        entry = MyStoryTextComponentEntry.objects.get(component=component)
        self.assertEqual((entry.text, entry.patient_id, entry.author_id),
                         ('Former smoker, 30 pack-years, quit 2010', self.patient.id, self.nurse.id))
        # A second change adds an entry (My Story keeps the history) and no second line.
        self.set(status='never')
        self.assertEqual(MyStoryTextComponent.objects.filter(name='Tobacco').count(), 1)
        self.assertEqual(list(MyStoryTextComponentEntry.objects.filter(component=component)
                              .order_by('id').values_list('text', flat=True)),
                         ['Former smoker, 30 pack-years, quit 2010', 'Never smoked'])
        # The other habits' line is untouched.
        self.assertFalse(MyStoryTextComponentEntry.objects.filter(component__name='Substance Use').exists())

    def test_a_chart_with_no_behaviors_section_still_records_it(self):
        response = self.set(status='never')
        self.assertFalse(response.json()['in_my_story'])
        self.assertTrue(SmokingHistory.objects.filter(patient=self.patient).exists())
        self.assertFalse(MyStoryTextComponent.objects.exists())

    def test_my_story_is_never_read_back(self):
        tab = self.behaviors()
        component = MyStoryTextComponent.objects.create(name='Tobacco', tab=tab, patient=self.patient,
                                                        author=self.doctor, is_all=True, private=False)
        MyStoryTextComponentEntry.objects.create(component=component, text='Never smoked', patient=self.patient,
                                                 author=self.doctor)
        self.assertIsNone(screening_check_in.smoking_history(self.patient.id).status)

    def form(self, days_ago, answers, key='x'):
        return CheckInSession.objects.create(
            patient=self.patient, form_key='physical', status='submitted', client_uuid=key,
            submitted_at=timezone.now() - datetime.timedelta(days=days_ago), answers=json.dumps(answers))

    def test_the_newer_of_the_record_and_a_form_wins(self):
        self.form(30, {screening_check_in.TOBACCO: 'Yes, every day', screening_check_in.PACK_YEARS: 40}, 'old')
        self.set(status='never')
        smoking = screening_check_in.smoking_history(self.patient.id)
        # The record stands whole: no pack-years borrowed from the older form.
        self.assertEqual((smoking.status, smoking.pack_years), ('never', None))
        SmokingHistory.objects.filter(patient=self.patient).update(
            set_at=timezone.now() - datetime.timedelta(days=10))
        self.form(1, {screening_check_in.TOBACCO: 'Yes, every day'}, 'new')
        smoking = screening_check_in.smoking_history(self.patient.id)
        self.assertEqual(smoking.status, 'current')
        self.assertIn('Yearly physical form', smoking.source)
        many = screening_check_in.smoking_histories([self.patient.id, self.stranger.id])
        self.assertEqual(many[self.patient.id], smoking)
        self.assertNotIn(self.stranger.id, many)

    def test_the_nightly_job_reads_a_record_with_no_form(self):
        self.set(status='former', pack_years=10, quit_year=2015)
        many = screening_check_in.smoking_histories([self.patient.id])
        self.assertEqual((many[self.patient.id].status, many[self.patient.id].quit_year), ('former', 2015))


@override_settings(SCREENING_ENABLED=True, SCREENING_PROSTATE_ENABLED=True)
class ProstateRouteTests(TestCase):

    def setUp(self):
        self.doctor = user('pro_doc', 'physician')
        self.nurse = user('pro_nurse', 'nurse')
        PhysicianTeam.objects.create(physician=self.doctor, member=self.nurse)
        self.man = user('pro_pt', 'patient', sex='male', date_of_birth=dob(50))
        PatientController.objects.create(physician=self.doctor, patient=self.man)

    def send(self, who, method, tail, body=None):
        client = Client()
        client.force_login(who)
        return client.generic(method, '/api/patient/%d/%s' % (self.man.id, tail), json.dumps(body or {}),
                              content_type='application/json')

    def prostate(self):
        rows = self.send(self.nurse, 'GET', 'screenings').json()['screenings']
        return {r['screening']: r for r in rows}.get('prostate')

    def test_listed_with_its_rule_and_switched_off_it_is_gone(self):
        row = self.prostate()
        self.assertEqual((row['status'], row['title']), ('not_yet_due', 'Prostate cancer screening'))
        self.assertEqual((row['rule']['shared_decision'], row['rule']['high_risk_min_age'],
                          row['rule']['automatic_todo'], row['rule']['code']), (True, 40, False, 'Z12.5'))
        with override_settings(SCREENING_PROSTATE_ENABLED=False):
            self.assertIsNone(self.prostate())
            refused = self.send(self.doctor, 'POST', 'screening/prostate/plan', {'risk': 'high'})
            self.assertEqual(refused.status_code, 404)

    def test_high_risk_makes_a_fifty_year_old_due_and_a_psa_settles_it(self):
        answer = self.send(self.doctor, 'POST', 'screening/prostate/plan',
                           {'risk': 'high', 'risk_factors': 'father dx early 60s'})
        self.assertEqual(answer.status_code, 200, answer.content)
        row = self.prostate()
        self.assertEqual((row['status'], row['plan']['risk'], row['plan']['risk_factors']),
                         ('due', 'high', 'father dx early 60s'))
        recorded = self.send(self.nurse, 'POST', 'screening/prostate/event',
                             {'test_type': 'psa', 'result': 'normal',
                              'performed_on': (timezone.localdate() - datetime.timedelta(days=20)).isoformat()})
        self.assertEqual(recorded.status_code, 200, recorded.content)
        self.assertEqual(self.prostate()['status'], 'up_to_date')

    def test_the_nightly_job_never_makes_its_todo(self):
        ScreeningPlan.objects.create(patient=self.man, screening='prostate', risk='high',
                                     risk_set_at=timezone.now())
        Problem.objects.create(patient=self.man, problem_name='Fit and well (finding)', concept_id='102499006')
        today = timezone.localdate()
        found = screening_todos.review(today, today - datetime.timedelta(days=30), patient_ids=[self.man.id])
        self.assertFalse([c for c in found.candidates if c.screening == 'prostate'])
        self.assertFalse([b for b in found.backlog if b[1] == 'prostate'])

    def test_an_order_naming_the_psa_is_its_order(self):
        self.assertEqual(screening_orders.match('cbc, cmp, lipids, psa screening'), ('prostate', 'psa'))
        self.assertIsNone(screening_orders.match('psalm reading'))


class SmokingFromReasonsTests(TestCase):
    """`smoking_from_screening_reasons`: a physician's typed "never smoked"
    on lung or the aneurysm becomes the chart's smoking record."""

    def setUp(self):
        self.doctor = user('rsn_doc', 'physician')

    def chart(self, name, screening, reason):
        patient = user(name, 'patient', sex='male', date_of_birth=dob(66))
        ScreeningPlan.objects.create(patient=patient, screening=screening, not_appropriate_at=timezone.now(),
                                     not_appropriate_by=self.doctor, not_appropriate_reason=reason)
        return patient

    def test_only_a_plain_never_smoked_counts(self):
        from emr.management.commands import smoking_from_screening_reasons as command
        for text in ('pt never smoked', 'Never smoked.', 'never a smoker', 'non-smoker', 'nonsmoker'):
            self.assertTrue(command.says_never_smoked(text), text)
        for text in ('no tobacco', 'quit 1990', 'limited life expectancy', 'never smoked much', ''):
            self.assertFalse(command.says_never_smoked(text), text)

    def test_it_records_never_smoked_once_per_chart(self):
        never = self.chart('rsn_never', 'lung', 'pt never smoked')
        other = self.chart('rsn_other', 'lung', 'limited life expectancy')
        colon = self.chart('rsn_colon', 'colon', 'never smoked')
        known = self.chart('rsn_known', 'aaa', 'never smoker')
        SmokingHistory.objects.create(patient=known, status='former', pack_years=40)
        out = StringIO()
        call_command('smoking_from_screening_reasons', stdout=out)
        self.assertIn('patients to record as never smoked: 1', out.getvalue())
        self.assertIn('DRY RUN', out.getvalue())
        self.assertEqual(SmokingHistory.objects.count(), 1)
        call_command('smoking_from_screening_reasons', '--apply', stdout=StringIO())
        row = SmokingHistory.objects.get(patient=never)
        self.assertEqual((row.status, row.set_by_id), ('never', self.doctor.id))
        self.assertTrue(PatientMutationStamp.objects.filter(patient=never).exists())
        for untouched in (other, colon):
            self.assertFalse(SmokingHistory.objects.filter(patient=untouched).exists())
        self.assertEqual(SmokingHistory.objects.get(patient=known).status, 'former')
        # The mark itself stays, and the aneurysm screening no longer asks.
        self.assertIsNotNone(ScreeningPlan.objects.get(patient=never).not_appropriate_at)
        aaa = rules.status(rules.AAA, timezone.localdate(), birth_date=born(66, timezone.localdate()), sex='male',
                           smoking=screening_check_in.smoking_history(never.id))
        self.assertEqual(aaa.status, rules.DOES_NOT_APPLY)
        call_command('smoking_from_screening_reasons', '--apply', stdout=out)
        self.assertEqual(SmokingHistory.objects.count(), 2)


class ReadingProstateNotesTests(SimpleTestCase):

    def test_each_shape_of_note(self):
        cases = [
            ('prostate: high (father dx: early 60s)', ('high', False, 'high (father dx: early 60s)')),
            ('Prostate:  normal (refusing psa)', ('normal', True, 'normal (refusing psa)')),
            ('prostate: normal (will do psa)', ('normal', False, 'normal (will do psa)')),
            ('prostate: high, brother. declined psa', ('high', True, 'high, brother. declined psa')),
            ('prostate: seeing urology', (None, False, 'seeing urology')),
            ('prostate:\nnormal', ('normal', False, 'normal')),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(importer.read_note(text), expected)
        self.assertIsNone(importer.read_note('breast: high'))
        self.assertIsNone(importer.read_note('prostatectomy 2019'))


class ImportProstateNotesTests(TransactionTestCase):
    """TransactionTestCase: the command makes its undo table with DDL, which
    commits implicitly on MySQL."""

    def setUp(self):
        self.doctor = user('imp_doc', 'physician')
        self.addCleanup(self.drop_undo)

    def drop_undo(self):
        with connection.cursor() as cursor:
            cursor.execute('DROP TABLE IF EXISTS %s' % connection.ops.quote_name(importer.UNDO_TABLE))

    def chart(self, name, *notes):
        patient = user(name, 'patient', sex='male')
        problem = Problem.objects.create(patient=patient, problem_name='Fit and well (finding)',
                                         concept_id='102499006')
        for days_ago, text in notes:
            note = ProblemNote.objects.create(problem=problem, author=self.doctor, note=text, note_type='history')
            ProblemNote.objects.filter(id=note.id).update(
                created_on=timezone.now() - datetime.timedelta(days=days_ago))
        return patient

    def run_command(self, *args):
        out = StringIO()
        call_command('import_prostate_notes', *args, stdout=out)
        return out.getvalue()

    def test_the_newest_note_decides_and_a_dry_run_writes_nothing(self):
        high = self.chart('imp_high', (900, 'prostate: normal (will do psa)'),
                          (30, 'prostate: high (father dx: early 60s)'))
        was_high = self.chart('imp_was_high', (900, 'prostate: high (brother)'), (30, 'prostate: normal'))
        refused = self.chart('imp_refused', (40, 'prostate: normal (refusing psa)'))
        unclear = self.chart('imp_unclear', (40, 'prostate: seeing urology'))
        kept = self.chart('imp_kept', (40, 'prostate: high (father)'))
        ScreeningPlan.objects.create(patient=kept, screening='prostate', risk='normal')
        elsewhere = user('imp_else', 'patient')
        other = Problem.objects.create(patient=elsewhere, problem_name='Hypertension', concept_id='38341003')
        ProblemNote.objects.create(problem=other, author=self.doctor, note='prostate: high', note_type='history')

        report = self.run_command()
        self.assertIn('DRY RUN', report)
        self.assertIn('plans to write             2', report)
        self.assertEqual(ScreeningPlan.objects.count(), 1)
        self.assertNotIn('urology', report)        # ids only, never a note's words

        report = self.run_command('--apply')
        self.assertIn('plans written              2', report)
        plan = ScreeningPlan.objects.get(patient=high, screening='prostate')
        self.assertEqual((plan.risk, plan.risk_set_by_id, plan.declined_on), ('high', self.doctor.id, None))
        self.assertIn('high (father dx: early 60s)', plan.risk_factors)
        self.assertTrue(plan.risk_factors.startswith('From the Fit and well note of '))
        declined = ScreeningPlan.objects.get(patient=refused, screening='prostate')
        self.assertEqual((declined.risk, declined.declined_by_id), ('normal', self.doctor.id))
        self.assertEqual(declined.declined_on, timezone.localdate() - datetime.timedelta(days=40))
        for untouched in (was_high, unclear, elsewhere):
            self.assertFalse(ScreeningPlan.objects.filter(patient=untouched).exists())
        self.assertEqual(ScreeningPlan.objects.get(patient=kept).risk, 'normal')
        # Notes stay where they are.
        self.assertEqual(ProblemNote.objects.count(), 8)

        # Again: nothing new. Then take it back, except a plan someone changed.
        self.assertIn('plans written              0', self.run_command('--apply'))
        changed = ScreeningPlan.objects.get(patient=refused, screening='prostate')
        changed.risk_factors = 'edited by a person'
        changed.save()
        ScreeningPlan.objects.filter(id=changed.id).update(
            updated_at=timezone.now() + datetime.timedelta(minutes=5))
        report = self.run_command('--rollback')
        self.assertIn('plans deleted: 1', report)
        self.assertFalse(ScreeningPlan.objects.filter(patient=high).exists())
        self.assertTrue(ScreeningPlan.objects.filter(patient=refused).exists())
        self.assertTrue(ScreeningPlan.objects.filter(patient=kept).exists())
