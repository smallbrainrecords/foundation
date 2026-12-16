"""Common problems on the server (2026-12-15): the routes every Mac reads and
edits, and the one-time command that brings the retired web app's list up to
date. The rules are in `apps/mobile_api/common_problems.py` and
`emr/management/commands/setup_common_problems.py`."""
from io import StringIO
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from emr.management.commands.setup_common_problems import ADD, HEAL
from emr.models import CommonProblem, PhysicianTeam, UserProfile

URL = '/api/common-problems'


def row_url(row):
    return f'/api/common-problem/{row.id}'


class CommonProblemBase(TestCase):
    def setUp(self):
        self.doc = self.user('doc', 'physician')
        self.other_doc = self.user('otherdoc', 'physician')
        self.nurse = self.user('nurse', 'nurse')
        self.admin = self.user('admin', 'admin')
        self.patient = self.user('pt', 'patient')
        PhysicianTeam.objects.create(physician=self.doc, member=self.nurse)
        self.mine = self.common('Hypertensive disorder, systemic arterial (disorder)', '38341003', 'chronic', self.doc)
        self.theirs = self.common('Asthma (disorder)', '195967001', 'chronic', self.other_doc)
        self.shared = self.common('Cough (finding)', '49727002', 'acute', None)
        patcher = mock.patch('apps.mobile_api.common_problems.assignable_icd10_for',
                             side_effect=lambda concept: {'38341003': 'I10', '49727002': 'R05.9'}.get(concept))
        patcher.start()
        self.addCleanup(patcher.stop)

    def user(self, name, role):
        user = User.objects.create_user(username=name, password='pw')
        UserProfile.objects.create(user=user, role=role)
        return user

    def common(self, name, concept, problem_type, author):
        return CommonProblem.objects.create(
            problem_name=name, concept_id=concept, problem_type=problem_type, author=author)

    def as_user(self, user):
        self.client.force_login(user)

    def names(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        return {p['problem_name'] for p in response.json()['problems']}

    def post(self, **body):
        return self.client.post(URL, data=body, content_type='application/json')


class ListTests(CommonProblemBase):

    def test_a_physician_sees_their_own_and_the_shared_ones(self):
        self.as_user(self.doc)
        self.assertEqual(self.names(self.client.get(URL)),
                         {self.mine.problem_name, self.shared.problem_name})

    def test_a_nurse_sees_their_physicians_list(self):
        self.as_user(self.nurse)
        self.assertEqual(self.names(self.client.get(URL)),
                         {self.mine.problem_name, self.shared.problem_name})

    def test_another_physician_sees_only_their_own(self):
        self.as_user(self.other_doc)
        self.assertEqual(self.names(self.client.get(URL)),
                         {self.theirs.problem_name, self.shared.problem_name})

    def test_an_admin_sees_every_row(self):
        self.as_user(self.admin)
        self.assertEqual(len(self.client.get(URL).json()['problems']), 3)

    def test_a_patient_is_refused_with_json_404(self):
        self.as_user(self.patient)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['error'], 'not_found')

    def test_signed_out_is_sent_to_sign_in(self):
        self.assertEqual(self.client.get(URL).status_code, 302)

    def test_each_row_carries_its_code(self):
        self.mine.icd10_code = 'I15.9'
        self.mine.save()
        self.as_user(self.doc)
        rows = {p['concept_id']: p for p in self.client.get(URL).json()['problems']}
        self.assertEqual((rows['38341003']['icd10_code'], rows['38341003']['icd10_code_chosen']), ('I15.9', True))
        self.assertEqual((rows['49727002']['icd10_code'], rows['49727002']['icd10_code_chosen']), ('R05.9', False))
        self.assertEqual(rows['38341003']['problem_type'], 'chronic')
        self.assertEqual(rows['38341003']['author_id'], self.doc.id)


class AddTests(CommonProblemBase):

    def test_a_physician_adds_one(self):
        self.as_user(self.doc)
        response = self.post(problem_name='  Dysuria   (finding) ', concept_id='49650001', problem_type='acute')
        self.assertEqual(response.status_code, 200, response.content)
        row = CommonProblem.objects.get(concept_id='49650001')
        self.assertEqual((row.problem_name, row.problem_type, row.author), ('Dysuria (finding)', 'acute', self.doc))
        self.assertEqual(response.json()['problem']['id'], row.id)

    def test_only_physicians_add(self):
        for user in (self.nurse, self.admin, self.patient):
            self.as_user(user)
            response = self.post(problem_name='Dysuria (finding)', concept_id='49650001', problem_type='acute')
            self.assertEqual(response.status_code, 404, user.username)
        self.assertFalse(CommonProblem.objects.filter(concept_id='49650001').exists())

    def test_adding_one_already_there_answers_with_it(self):
        self.as_user(self.doc)
        response = self.post(problem_name='Cough', concept_id='49727002', problem_type='acute')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'already_common')
        self.assertEqual(response.json()['problem']['id'], self.shared.id)
        self.assertEqual(CommonProblem.objects.filter(concept_id='49727002').count(), 1)

    def test_a_code_another_physician_holds_is_refused(self):
        self.as_user(self.doc)
        response = self.post(problem_name='Asthma (disorder)', concept_id='195967001', problem_type='chronic')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'concept_taken')
        self.assertNotIn('problem', response.json())

    def test_free_text_matches_by_name(self):
        self.as_user(self.doc)
        self.assertEqual(self.post(problem_name='Sugar trouble', problem_type='chronic').status_code, 200)
        response = self.post(problem_name='sugar TROUBLE', problem_type='chronic')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'already_common')

    def test_bad_requests(self):
        self.as_user(self.doc)
        self.assertEqual(self.post(problem_name='', problem_type='acute').json()['error'], 'name_required')
        self.assertEqual(self.post(problem_name='X', problem_type='sometimes').json()['error'],
                         'problem_type_invalid')
        self.assertEqual(self.post(problem_name='X', concept_id='abc', problem_type='acute').json()['error'],
                         'concept_invalid')

    def test_a_chosen_code_is_kept_only_when_billable(self):
        self.as_user(self.doc)
        with mock.patch('apps.mobile_api.common_problems.is_billable', side_effect=lambda c: c == 'R30.0'):
            self.post(problem_name='Dysuria (finding)', concept_id='49650001', problem_type='acute',
                      icd10_code='r30.0')
            self.post(problem_name='Tick bite (disorder)', concept_id='95898004', problem_type='acute',
                      icd10_code='W57')
        self.assertEqual(CommonProblem.objects.get(concept_id='49650001').icd10_code, 'R30.0')
        self.assertEqual(CommonProblem.objects.get(concept_id='95898004').icd10_code, '')


class RemoveTests(CommonProblemBase):

    def test_a_physician_removes_their_own(self):
        self.as_user(self.doc)
        self.assertEqual(self.client.delete(row_url(self.mine)).status_code, 200)
        self.assertFalse(CommonProblem.objects.filter(id=self.mine.id).exists())

    def test_a_physician_removes_a_shared_one(self):
        self.as_user(self.doc)
        self.assertEqual(self.client.delete(row_url(self.shared)).status_code, 200)

    def test_not_another_physicians(self):
        self.as_user(self.doc)
        response = self.client.delete(row_url(self.theirs))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(CommonProblem.objects.filter(id=self.theirs.id).exists())

    def test_only_physicians_remove(self):
        self.as_user(self.nurse)
        self.assertEqual(self.client.delete(row_url(self.mine)).status_code, 404)
        self.assertTrue(CommonProblem.objects.filter(id=self.mine.id).exists())

    def test_a_row_already_gone_is_json_404(self):
        self.as_user(self.doc)
        url = row_url(self.mine)
        self.mine.delete()
        response = self.client.delete(url)
        self.assertEqual((response.status_code, response.json()['error']), (404, 'not_found'))

    def test_get_is_not_allowed(self):
        self.as_user(self.doc)
        self.assertEqual(self.client.get(row_url(self.mine)).status_code, 405)


class SetupCommandTests(TestCase):
    """`setup_common_problems`: the retired web app's list, moved to current
    codes and names, plus the four most-given problems it lacked."""

    def setUp(self):
        self.doc = User.objects.create_user(username='doc')
        UserProfile.objects.create(user=self.doc, role='physician')

    def old(self, concept, name, problem_type='acute'):
        return CommonProblem.objects.create(
            problem_name=name, concept_id=concept, problem_type=problem_type, author=self.doc)

    def run_command(self, *args):
        out = StringIO()
        call_command('setup_common_problems', *args, stdout=out)
        return out.getvalue()

    def test_a_dry_run_writes_nothing(self):
        shoulder = self.old('203132003', 'Shoulder pain (disorder)')
        self.run_command()
        shoulder.refresh_from_db()
        self.assertEqual(shoulder.concept_id, '203132003')
        self.assertEqual(CommonProblem.objects.count(), 1)

    def test_apply_moves_codes_renames_and_adds(self):
        shoulder = self.old('203132003', 'Shoulder pain (disorder)')
        copd = self.old('13645005', 'Chronic obstructive lung disease (disorder)', 'chronic')
        gerd = self.old('54856001', 'Gastroesophageal reflux disease (disorder)', 'chronic')
        untouched = self.old('54398005', 'Acute upper respiratory infection (disorder)')
        self.run_command('--apply')
        for row in (shoulder, copd, gerd, untouched):
            row.refresh_from_db()
        self.assertEqual((shoulder.concept_id, shoulder.problem_name, shoulder.problem_type),
                         ('45326000', 'Pain of shoulder region (finding)', 'acute'))
        self.assertEqual((copd.concept_id, copd.problem_name),
                         ('13645005', 'Chronic obstructive pulmonary disease (disorder)'))
        self.assertEqual(gerd.concept_id, '235595009')
        self.assertEqual(untouched.problem_name, 'Acute upper respiratory infection (disorder)')
        added = CommonProblem.objects.filter(concept_id__in=[c for c, _, _ in ADD])
        self.assertEqual({(r.concept_id, r.problem_type, r.author_id) for r in added},
                         {(c, t, self.doc.id) for c, _, t in ADD})

    def test_running_again_changes_nothing(self):
        self.old('203132003', 'Shoulder pain (disorder)')
        self.run_command('--apply')
        before = list(CommonProblem.objects.order_by('id').values_list('concept_id', 'problem_name', 'problem_type'))
        out = self.run_command('--apply')
        after = list(CommonProblem.objects.order_by('id').values_list('concept_id', 'problem_name', 'problem_type'))
        self.assertEqual(before, after)
        self.assertIn('already_there=4', out)

    def test_a_code_already_held_is_skipped(self):
        shoulder = self.old('203132003', 'Shoulder pain (disorder)')
        self.old('45326000', 'Pain of shoulder region (finding)')
        out = self.run_command('--apply')
        shoulder.refresh_from_db()
        self.assertEqual(shoulder.concept_id, '203132003')
        self.assertIn('skip_code_taken', out)

    def test_the_tables_name_current_codes_once(self):
        targets = [concept for concept, _ in HEAL.values()] + [c for c, _, _ in ADD]
        self.assertEqual(len(targets), len(set(targets)))
        for concept, name in HEAL.values():
            self.assertTrue(concept.isdigit() and name.endswith(')'), name)
