"""Registration on the check-in iPad (2026-12-03; SBR1
PLAN_REGISTRATION_FORMS_2026-12.md): the forms, what is due, what a
submitted form writes, the staff routes, and the OpenEMR rule."""
import datetime
import json
import re
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from emr import check_in_forms as forms
from emr import registration
from emr.models import (CheckInDevice, CheckInSession, ConsentRecord, ContactPreference, Document, FaxRecipient,
                        MinorCareAdult, OpenEMRPatientLink, OpenEMRSyncItem, PatientAddress, PatientAdvocate,
                        PatientCoverage, PatientParent, PhotoIdRecord, RecordRelease, SharingContact)

from .tests import _HandOffBase, _jpeg

PRACTICE = {'practice_name': 'Test Family Practice', 'office_phone': '(555) 010-0100',
            'office_hours': 'Monday to Friday, 8 to 5', 'after_hours_line': 'Call (555) 010-0199.',
            'privacy_officer': 'Dr. Test', 'privacy_phone': '(555) 010-0100',
            'practice_address': '1 Main St, Testville, MI 49000', 'practice_fax': '(555) 010-0101',
            'physician_name': 'Dr. Test'}
ON = override_settings(REGISTRATION_FORMS_ENABLED=True, PRACTICE_INFO=PRACTICE)
KEYS = ('coverage', 'registration', 'minor_family', 'sharing', 'records_from_others', 'release', 'teen_private')


class RegistrationFormDefinitionTests(SimpleTestCase):

    def test_every_registration_form_validates(self):
        for key in KEYS:
            with self.subTest(key=key):
                forms.validate_form(forms.FORMS[key])
                self.assertTrue(forms.FORMS[key]['registration'])
                self.assertEqual(forms.FORMS[key]['min_app_build'], 95)

    def test_each_authorization_has_its_own_signature(self):
        """HIPAA 164.508(b)(3): an authorization never shares a signature
        with a consent. Every form that records someone the practice may
        talk to or send records to signs on its own."""
        for key in ('sharing', 'minor_family', 'release', 'records_from_others'):
            types = [f['type'] for f in forms.fields(forms.FORMS[key])]
            self.assertEqual(types.count('signature'), 1, key)
        bundle = {f['key'] for f in forms.fields(forms.FORMS['registration'])}
        self.assertFalse(bundle & {'person1_name', 'release_scope', 'records_consent', 'adult1_name'})

    def test_no_practice_phone_number_is_in_the_public_repository(self):
        """The foundation repository is public: the practice's numbers come
        from PRACTICE_INFO on the server."""
        text = Path(forms.__file__).with_name('registration_forms.py').read_text()
        numbers = set(re.findall(r'\(?\d{3}\)?[ .-]\d{3}-\d{4}', text))
        self.assertEqual(numbers, {'877-696-6775'})          # HHS's Office for Civil Rights
        self.assertNotIn('907', text)

    def test_personalize_fills_facts_and_builds_options(self):
        definition = forms.personalize(forms.FORMS['coverage'],
                                       {'first_name': 'Sam', 'who_brought_options': ['Ann Lee', 'Bob Lee'],
                                        'coverage_line': 'Priority · Member ID ending in 1234'})
        by_key = {f['key']: f for f in forms.fields(definition)}
        self.assertEqual(by_key['who_brought']['label'], 'Who brought Sam today?')
        self.assertEqual(by_key['who_brought']['options'], ['Ann Lee', 'Bob Lee', 'Someone else'])
        self.assertEqual(by_key['coverage_same']['help'], 'Priority · Member ID ending in 1234')
        blank = forms.personalize(forms.FORMS['registration'], {'practice_name': 'X'})
        self.assertNotIn('{', json.dumps(blank['pages'][0]['intro']))

    def test_a_medicare_number_must_have_the_medicare_shape(self):
        definition = forms.personalize(forms.FORMS['coverage'], {'x': 1})
        base = {'coverage_same': 'It changed', 'is_medicare': True, 'plan': 'Medicare', 'in_your_name': True,
                'other_insurance': False, 'injury': 'None of these', 'pharmacy_card': False,
                'card_with_you': "I don't have it with me", 'mail_elsewhere': False, 'address_same': 'Yes'}
        context = {'has_coverage': True, 'has_address': True, 'minor': False}
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(definition, dict(base, member_id='1SB0-AB1-CD23'), context)  # S and B never used
        good = forms.clean_answers(definition, dict(base, member_id='1eg4-te5-mk73'), context)
        self.assertEqual(good['member_id'], '1EG4TE5MK73')
        other = forms.clean_answers(definition, dict(base, is_medicare=False, member_id='ZZZ999'), context)
        self.assertEqual(other['member_id'], 'ZZZ999')

    def test_zip_and_state_are_tidied(self):
        self.assertEqual(forms.normalize_zip('49431 1234'), '49431-1234')
        self.assertIsNone(forms.normalize_zip('4943'))

    def test_a_card_photo_carries_only_the_barcode_fields_it_may(self):
        """The license number is never stored: an answer carrying it, or any
        other field, is refused whole."""
        field = {'key': 'id_back', 'type': 'card_photo', 'required': False, 'barcode': True}
        value = forms._typed(field, {'ref': 'abcdefgh1234', 'barcode': {
            'last_name': 'Vance', 'date_of_birth': '1961-04-09', 'street': ''}})
        self.assertEqual(value['barcode'], {'last_name': 'Vance', 'date_of_birth': '1961-04-09'})
        with self.assertRaises(forms.AnswerError):
            forms._typed(field, {'ref': 'abcdefgh1234', 'barcode': {'license_number': 'V123456789'}})


class _RegistrationBase(_HandOffBase):

    def setUp(self):
        super().setUp()
        ON.enable()
        self.addCleanup(ON.disable)
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=95)

    dob = '1961-04-09'

    def _open(self, keys, **extra):
        ids = self._sent_ids(keys, client_uuid='reg-%s' % '-'.join(keys), **extra)
        response = self._verify(ids[0], dob=self.dob)
        self.assertEqual(response.status_code, 200, response.content)
        return ids, response.json()['session']

    def _upload(self, sid, field_key):
        response = self.kiosk.post('/api/checkin/kiosk/session/%d/drawing/%s' % (sid, field_key),
                                   data={'image': SimpleUploadedFile('i.png', _jpeg(), content_type='image/jpeg')},
                                   **self._auth())
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['ref']

    def _submit_ok(self, sid, answers, client_uuid='reg-sub'):
        response = self._submit(sid, answers, client_uuid=client_uuid)
        self.assertEqual(response.status_code, 200, response.content)
        return CheckInSession.objects.get(pk=sid)

    def _signed(self, sid, extra=None, signer='Me, the patient'):
        answers = {'signer_adult': signer, 'signature': self._upload(sid, 'signature')}
        answers.update(extra or {})
        return answers

    def _make_minor(self, years=10):
        profile = self.patient.profile
        today = timezone.localdate()
        profile.date_of_birth = timezone.make_aware(datetime.datetime(today.year - years, 1, 2))
        profile.save()
        self.dob = '%d-01-02' % (today.year - years)

    REGISTRATION = {'welcome_read': True, 'voicemail': 'Yes', 'texts': True, 'email_ok': False,
                    'emergency_name': 'Ann Vance', 'emergency_relationship': 'Spouse or partner',
                    'emergency_phone': '2315550111', 'advocate': 'No', 'advocate_info': True,
                    'guarantor': False, 'care_consent': 'I agree', 'payment_consent': 'I agree',
                    'privacy_ack': 'I was offered a copy of the notice'}


class RegistrationSwitchTests(_RegistrationBase):

    @override_settings(REGISTRATION_FORMS_ENABLED=False)
    def test_off_unless_switched_on(self):
        response = self._send_many(['registration'])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'unknown_form')
        self._login(self.team_nurse)
        self.assertEqual(self.client.get('/api/patient/%d/registration' % self.patient.id).json(),
                         {'success': True, 'enabled': False})

    def test_an_older_ipad_is_asked_to_update(self):
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=94)
        response = self._send_many(['registration'])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['min_app_build'], 95)

    def test_a_chart_the_caller_cannot_open_is_refused(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self.client.get('/api/patient/%d/registration' % self.patient.id).status_code, 404)


class RegistrationDueTests(_RegistrationBase):

    def _due(self):
        return [d['form'] for d in registration.status(self.patient)['due']]

    def test_a_new_adult_is_due_everything_but_the_childs_forms(self):
        self.assertEqual(self._due(), ['coverage', 'registration', 'sharing', 'records_from_others'])

    def test_a_child_also_needs_the_parents(self):
        self._make_minor()
        self.assertIn('minor_family', self._due())

    def test_a_signed_registration_is_not_due_until_the_child_turns_18(self):
        now = timezone.now()
        ConsentRecord.objects.create(patient=self.patient, kind='registration', form_key='registration',
                                     form_version=1, signed_at=now)
        self.assertNotIn('registration', self._due())
        # Signed when she was 17: due again, with the birthday.
        profile = self.patient.profile
        profile.date_of_birth = timezone.make_aware(datetime.datetime(now.year - 18, 1, 1))
        profile.save()
        ConsentRecord.objects.filter(patient=self.patient).update(signed_at=now.replace(year=now.year - 1))
        status = registration.status(self.patient)
        self.assertTrue(status['turned_18'])
        reason = next(d for d in status['due'] if d['form'] == 'registration')['reason']
        self.assertTrue(reason.startswith('Turned 18 on 1/1/'))

    def test_the_sharing_list_comes_due_when_it_expires(self):
        now = timezone.now()
        ConsentRecord.objects.create(patient=self.patient, kind='registration', form_key='registration',
                                     form_version=1, signed_at=now)
        ConsentRecord.objects.create(patient=self.patient, kind='sharing_people', form_key='sharing',
                                     form_version=1, signed_at=now - datetime.timedelta(days=400),
                                     expires_at=now - datetime.timedelta(days=35))
        reason = next(d for d in registration.status(self.patient)['due'] if d['form'] == 'sharing')['reason']
        self.assertTrue(reason.startswith('The list expired on'))


class RegistrationSubmitTests(_RegistrationBase):

    def test_the_bundle_records_one_consent_with_the_text_it_showed(self):
        ids, opened = self._open(['registration'])
        intro = opened['form']['pages'][0]['intro']
        self.assertIn('(555) 010-0100', intro)              # from PRACTICE_INFO
        session = self._submit_ok(ids[0], self._signed(ids[0], self.REGISTRATION))
        consent = ConsentRecord.objects.get(patient=self.patient, kind='registration')
        self.assertEqual((consent.signer_name, consent.signer_relationship), ('Nora Vance', 'Patient'))
        self.assertEqual(len(consent.text_sha256), 64)
        self.assertEqual(consent.document_id, session.document_id)
        self.assertTrue(session.document.labels.filter(name='Registration', css_class='todo-label-outline').exists())
        contact = ContactPreference.objects.get(patient=self.patient)
        self.assertTrue(contact.detailed_voicemail and contact.texts and not contact.email_ok)
        self.assertEqual(contact.emergency_phone, '231-555-0111')
        self.assertEqual(PatientAdvocate.objects.get(patient=self.patient).has_advocate, 'no')
        self.assertNotIn('registration', [d['form'] for d in registration.status(self.patient)['due']])

    def test_talk_to_staff_records_no_consent_and_says_so(self):
        ids, _ = self._open(['registration'])
        self._submit_ok(ids[0], self._signed(ids[0], dict(self.REGISTRATION, payment_consent=forms.CONSENT_OPTIONS[1])))
        self.assertFalse(ConsentRecord.objects.filter(patient=self.patient).exists())
        self._login(self.team_nurse)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Registration not signed: the patient asked to talk to staff first', row['flags'])

    def test_insurance_address_and_card_photos(self):
        ids, opened = self._open(['coverage'])
        sid = ids[0]
        answers = {
            'has_insurance': True, 'is_medicare': False, 'plan': 'Priority Health', 'member_id': 'PH123456',
            'group_number': 'G1', 'in_your_name': True, 'other_insurance': False, 'injury': 'None of these',
            'card_with_you': 'Take a picture', 'insurance_card_front': {'ref': self._upload(sid, 'insurance_card_front')},
            'pharmacy_card': False, 'id_kind': "Driver's license or state ID",
            'id_front': {'ref': self._upload(sid, 'id_front')},
            'id_back': {'ref': self._upload(sid, 'id_back'),
                        'barcode': {'last_name': 'Smith', 'date_of_birth': '1961-04-09', 'issuing_state': 'MI',
                                    'expires_on': '2030-04-09'}},
            'line1': '12 Oak St', 'city': 'Ludington', 'state': 'mi', 'zip': '49431', 'mail_elsewhere': False}
        session = self._submit_ok(sid, answers)
        coverage = PatientCoverage.objects.get(patient=self.patient, rank='primary')
        self.assertEqual((coverage.plan, coverage.member_id, coverage.source), ('Priority Health', 'PH123456', 'check_in'))
        self.assertIsNotNone(coverage.card_document_id)
        self.assertTrue(coverage.card_document.labels.filter(name='Registration').exists())
        address = PatientAddress.objects.get(patient=self.patient, kind='home')
        self.assertEqual((address.state, address.zip_code), ('MI', '49431'))
        photo_id = PhotoIdRecord.objects.get(patient=self.patient)
        self.assertEqual((photo_id.issuing_state, photo_id.name_matches, photo_id.dob_matches), ('MI', False, True))
        self.assertNotIn('V123', json.dumps(json.loads(session.answers)))
        self._login(self.team_nurse)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Photo ID: the name on the ID does not match the chart', row['flags'])

    def test_what_small_brain_holds_is_offered_to_confirm(self):
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='12 Oak St', city='Ludington',
                                      state='MI', zip_code='49431', source='openemr')
        PatientCoverage.objects.create(patient=self.patient, rank='primary', plan='Priority Health',
                                       member_id='PH123456', source='openemr')
        _, opened = self._open(['coverage'])
        self.assertTrue(opened['context']['has_address'] and opened['context']['has_coverage'])
        self.assertEqual(opened['prefill']['line1'], '12 Oak St')
        help_text = {f['key']: f.get('help') for p in opened['form']['pages'] for f in p['fields']}
        self.assertEqual(help_text['coverage_same'], 'Priority Health · Member ID ending in 3456')
        self.assertEqual(help_text['address_same'], '12 Oak St, Ludington, MI 49431')

    def test_the_sharing_list_replaces_the_last_one(self):
        ids, _ = self._open(['sharing'])
        self._submit_ok(ids[0], self._signed(ids[0], {
            'person1_name': 'Ann Vance', 'person1_relationship': 'Spouse or partner', 'person1_hears': 'Everything',
            'person1_voicemail': True, 'person1_pickup': True, 'add_person2': False}))
        first = SharingContact.objects.get(patient=self.patient)
        self.assertEqual(first.consent.expires_at.date(), (timezone.now() + datetime.timedelta(days=365)).date())
        ids, _ = self._open(['records_from_others'])
        self._submit_ok(ids[0], self._signed(ids[0], {'records_consent': 'I agree', 'copy_email': 'No thanks'}),
                        client_uuid='reg-sub-2')
        self.assertTrue(ConsentRecord.objects.filter(patient=self.patient, kind='records_from_others',
                                                     expires_at__isnull=False).exists())
        ids = self._sent_ids(['sharing'], client_uuid='reg-sharing-2')
        self._verify(ids[0], dob=self.dob)
        self._submit_ok(ids[0], {'person1_name': ''}, client_uuid='reg-sub-3')
        first.refresh_from_db()
        self.assertEqual(first.revoke_note, 'Replaced by a newer list')

    def test_a_childs_parents_and_the_adults_who_may_bring_them(self):
        self._make_minor()
        ids, opened = self._open(['minor_family'])
        self.assertEqual(opened['form']['title'], "Nora's parents")
        parent = {'parent1_name': 'Ann Vance', 'parent1_relationship': 'Mother', 'parent1_legal': True,
                  'parent1_lives': 'Yes', 'parent1_insurance': True, 'parent1_bills': True, 'add_parent2': True,
                  'parent2_name': 'Tom Reed', 'parent2_relationship': 'Step-father', 'parent2_legal': True,
                  'parent2_lives': 'Yes', 'parent2_insurance': False, 'parent2_bills': False, 'add_parent3': False,
                  'court_order': False, 'foster': False, 'wants_adults': True,
                  'adult1_name': 'Joan Vance', 'adult1_relationship': 'Grandparent', 'adult1_may': ['Sick visits'],
                  'add_adult2': False, 'signer_minor': 'Legal parent', 'signer_name': 'Ann Vance',
                  'signature': self._upload(ids[0], 'signature')}
        self._submit_ok(ids[0], parent)
        self.assertEqual(list(PatientParent.objects.filter(patient=self.patient).values_list('name', flat=True)),
                         ['Ann Vance', 'Tom Reed'])
        adult = MinorCareAdult.objects.get(patient=self.patient)
        self.assertEqual((adult.expires_at - adult.consent.signed_at).days, 180)   # MCL 700.5103
        self._login(self.team_nurse)
        flags = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]['flags']
        self.assertTrue(any('step-parent and a legal parent' in f for f in flags))

    def test_only_a_legal_parent_or_guardian_may_list_adults(self):
        self._make_minor()
        ids, _ = self._open(['minor_family'])
        self._submit_ok(ids[0], {
            'parent1_name': 'Ann Vance', 'parent1_relationship': 'Mother', 'parent1_legal': True,
            'parent1_lives': 'Yes', 'parent1_insurance': True, 'parent1_bills': True, 'add_parent2': False,
            'court_order': False, 'foster': True, 'wants_adults': True, 'adult1_name': 'Joan Vance',
            'adult1_relationship': 'Grandparent', 'adult1_may': ['Checkups'], 'add_adult2': False,
            'signer_minor': 'Foster parent', 'signer_name': 'Kim Hart', 'signature': self._upload(ids[0], 'signature')})
        self.assertFalse(MinorCareAdult.objects.filter(patient=self.patient).exists())

    def test_a_release_names_where_the_records_go(self):
        self.assertEqual(self._send_many(['release'], client_uuid='rel-0').json()['error'], 'recipient_required')
        entry = FaxRecipient.objects.create(name='Lakeshore Ortho', fax_number='15555550142')
        ids, opened = self._open(['release'], release_recipient={'fax_recipient_id': entry.id})
        self.assertEqual(opened['form']['intro'], 'You asked us to send your records to: Lakeshore Ortho · Fax 555-555-0142')
        self._submit_ok(ids[0], self._signed(ids[0], {
            'release_scope': 'My whole record', 'release_purpose': 'At my request', 'release_ends': 'One year after I sign',
            'release_terms': 'I agree', 'copy_email': 'Print it at the front desk'}))
        release = RecordRelease.objects.get(patient=self.patient)
        self.assertEqual((release.recipient_name, release.fax_recipient_id), ('Lakeshore Ortho', entry.id))


class RegistrationStaffRouteTests(_RegistrationBase):

    def _consent_with_contact(self):
        consent = ConsentRecord.objects.create(patient=self.patient, kind='sharing_people', form_key='sharing',
                                               form_version=1, signed_at=timezone.now())
        SharingContact.objects.create(patient=self.patient, consent=consent, name='Ann Vance')
        return consent

    def test_revoking_a_consent_ends_its_people_and_moves_the_stamp(self):
        consent = self._consent_with_contact()
        before = self._stamp()
        self._login(self.team_nurse)
        response = self._post('/api/patient/%d/registration/revoke' % self.patient.id,
                              {'kind': 'consent', 'id': consent.id, 'note': 'Patient asked at the desk'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['sharing'], [])
        self.assertIsNotNone(SharingContact.objects.get(consent=consent).revoked_at)
        self.assertNotEqual(self._stamp(), before)

    def test_a_row_on_another_chart_is_not_found(self):
        consent = self._consent_with_contact()
        self._login(self.attending)
        other = self.stranger_doc   # any other user id the attending may not open
        self.assertEqual(self._post('/api/patient/%d/registration/revoke' % other.id,
                                    {'kind': 'consent', 'id': consent.id}).status_code, 404)

    def test_a_paper_form_must_be_this_charts_document(self):
        self._login(self.team_nurse)
        doc = Document.objects.create(document_name='Scan', author=self.team_nurse, patient=self.attending)
        response = self._post('/api/patient/%d/registration/paper' % self.patient.id,
                              {'kind': 'registration', 'document_id': doc.id, 'signer_name': 'Nora Vance'})
        self.assertEqual(response.json()['error'], 'document_not_on_chart')
        doc = Document.objects.create(document_name='Scan', author=self.team_nurse, patient=self.patient)
        response = self._post('/api/patient/%d/registration/paper' % self.patient.id,
                              {'kind': 'registration', 'document_id': doc.id, 'signer_name': 'Nora Vance'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(ConsentRecord.objects.get(patient=self.patient).paper)

    def test_the_changes_list_and_the_blank_form(self):
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='12 Oak St', source='check_in',
                                      confirmed_at=timezone.now())
        self._login(self.team_nurse)
        rows = self.client.get('/api/registration/changes').json()['changes']
        self.assertEqual([(r['type'], r['line1']) for r in rows], [('address', '12 Oak St')])
        pdf = self.client.get('/api/registration/blank?form=registration')
        self.assertEqual(pdf['Content-Type'], 'application/pdf')
        self.assertTrue(pdf.content.startswith(b'%PDF'))


class RegistrationStaffEditTests(_RegistrationBase):
    """A new address or insurance taken over the phone, or a typing mistake
    corrected against the card photo (owner, 2026-12-03)."""

    HOME = {'type': 'address', 'kind': 'home', 'line1': ' 40  Elm St ', 'line2': '', 'city': 'Scottville',
            'state': 'mi', 'zip': '494541234'}
    PLAN = {'type': 'coverage', 'rank': 'primary', 'plan': 'Priority Health', 'member_id': 'PH 999',
            'group_number': 'G2'}

    def _edit(self, body):
        return self._post('/api/patient/%d/registration/edit' % self.patient.id, body)

    def test_an_address_staff_enter_is_tidied_confirmed_and_listed(self):
        before = self._stamp()
        self._login(self.team_nurse)
        response = self._edit(self.HOME)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(set(body['changed']), {'line1', 'city', 'state', 'zip_code'})
        self.assertEqual((body['addresses'][0]['line1'], body['addresses'][0]['zip'], body['addresses'][0]['state']),
                         ('40 Elm St', '49454-1234', 'MI'))
        row = PatientAddress.objects.get(patient=self.patient, kind='home')
        self.assertEqual((row.source, row.updated_by), ('staff', self.team_nurse))
        self.assertIsNotNone(row.confirmed_at)
        self.assertNotEqual(self._stamp(), before)
        rows = self.client.get('/api/registration/changes').json()['changes']
        self.assertEqual([(r['type'], r['source']) for r in rows], [('address', 'staff')])
        # The same values again change nothing, but count as confirmed now.
        self.assertEqual(self._edit(self.HOME).json()['changed'], [])

    def test_bad_values_are_refused_naming_the_field(self):
        self._login(self.team_nurse)
        for change, field, error in ((dict(state='XX'), 'state', 'bad_value'), (dict(zip='4943'), 'zip', 'bad_value'),
                                     (dict(line1=''), 'line1', 'required'), (dict(kind='work'), 'kind', 'bad_value'),
                                     (dict(remove=True), 'remove', 'bad_value')):
            response = self._edit(dict(self.HOME, **change))
            self.assertEqual(response.status_code, 400, change)
            self.assertEqual(response.json(), {'error': error, 'field': field})
        self.assertFalse(PatientAddress.objects.filter(patient=self.patient).exists())

    def test_a_second_or_mailing_address_can_be_removed(self):
        self._login(self.team_nurse)
        self.assertEqual(self._edit({'type': 'address', 'kind': 'mailing', 'remove': True}).json()['changed'], [])
        self.assertFalse(PatientAddress.objects.filter(patient=self.patient).exists())
        self._edit(dict(self.HOME, kind='mailing', line1='PO Box 7'))
        response = self._edit({'type': 'address', 'kind': 'mailing', 'remove': True})
        self.assertEqual(response.json()['addresses'], [])
        self.assertEqual(PatientAddress.objects.get(patient=self.patient, kind='mailing').line1, '')

    def test_insurance_staff_enter_and_end(self):
        PatientCoverage.objects.create(patient=self.patient, rank='primary', payer='Priority', plan='Priority Health',
                                       member_id='PH123', source='openemr')
        self._login(self.team_nurse)
        response = self._edit(dict(self.PLAN, payer='Priority', subscriber_dob='1990-02-03'))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(set(response.json()['changed']), {'member_id', 'group_number', 'subscriber_dob'})
        row = PatientCoverage.objects.get(patient=self.patient, rank='primary')
        self.assertEqual((row.member_id, row.source, row.subscriber_dob), ('PH 999', 'staff', datetime.date(1990, 2, 3)))
        response = self._edit({'type': 'coverage', 'rank': 'primary', 'active': False})
        self.assertEqual(response.json()['changed'], ['active'])
        self.assertFalse(PatientCoverage.objects.get(patient=self.patient, rank='primary').active)
        # Ending insurance that was never on file is refused.
        response = self._edit({'type': 'coverage', 'rank': 'secondary', 'active': False})
        self.assertEqual(response.json(), {'error': 'bad_value', 'field': 'active'})

    def test_a_medicare_number_must_have_the_medicare_shape(self):
        self._login(self.team_nurse)
        bad = self._edit(dict(self.PLAN, plan='Medicare', member_id='123', is_medicare=True))
        self.assertEqual(bad.json(), {'error': 'bad_value', 'field': 'member_id'})
        good = self._edit(dict(self.PLAN, plan='Medicare', member_id='1eg4-te5-mk73', is_medicare=True))
        self.assertEqual(good.status_code, 200, good.content)
        self.assertEqual(PatientCoverage.objects.get(patient=self.patient).member_id, '1EG4TE5MK73')

    def test_an_edit_is_queued_for_openemr_only_when_linked_and_never_logs_values(self):
        self._login(self.team_nurse)
        with override_settings(OPENEMR_SYNC_ENABLED=True):
            self._edit(self.HOME)
            self.assertFalse(OpenEMRSyncItem.objects.exists())
            OpenEMRPatientLink.objects.create(patient=self.patient, openemr_patient_uuid='abc',
                                              confirmed_at=timezone.now())
            with self.assertLogs('smallbrain.registration', level='INFO') as logs:
                self._edit(dict(self.HOME, line1='7 Pine St'))
        item = OpenEMRSyncItem.objects.get()
        self.assertEqual((item.kind, json.loads(item.fields)), ('address', ['line1']))
        self.assertEqual(json.loads(item.payload)['kind'], 'home')
        self.assertNotIn('Pine', '\n'.join(logs.output))

    def test_another_chart_and_a_patient_login_are_refused(self):
        self._login(self.attending)
        self.assertEqual(self._post('/api/patient/%d/registration/edit' % self.stranger_doc.id,
                                    self.HOME).status_code, 404)
        self._login(self.patient, password='x')
        self.assertEqual(self._edit(self.HOME).status_code, 404)
        self.assertFalse(PatientAddress.objects.exists())

    @override_settings(REGISTRATION_FORMS_ENABLED=False)
    def test_switched_off_writes_nothing(self):
        self._login(self.team_nurse)
        self.assertEqual(self._edit(self.HOME).status_code, 503)
        self.assertFalse(PatientAddress.objects.exists())


class RegistrationUnfinishedTests(_RegistrationBase):

    def test_an_unfinished_registration_form_is_never_filed(self):
        ids, _ = self._open(['registration'])
        draft = self.kiosk.post('/api/checkin/kiosk/session/%d/draft' % ids[0],
                                data=json.dumps({'answers': {'welcome_read': True, 'voicemail': 'Yes'}}),
                                content_type='application/json', **self._auth())
        self.assertEqual(draft.status_code, 200, draft.content)
        self._login(self.team_nurse)
        cancelled = self._post('/api/checkin/session/%d/cancel' % ids[0], {}).json()['session']
        self.assertFalse(cancelled['unfinished_fileable'])
        refused = self._post('/api/checkin/session/%d/file-unfinished' % ids[0], {})
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'not_fileable'))
        self.assertFalse(Document.objects.filter(patient=self.patient).exists())
        self.assertFalse(ConsentRecord.objects.exists())


class RegistrationOpenEMRTests(_RegistrationBase):
    """OpenEMR's value until the patient confirms one; the patient's value
    after that, unless OpenEMR changed since the last import; both changed:
    a conflict for staff."""

    OLD = {'line1': '12 Oak St', 'city': 'Ludington', 'state': 'MI', 'zip': '49431'}
    NEW = {'line1': '40 Elm St', 'city': 'Scottville', 'state': 'MI', 'zip': '49454'}

    def _import(self, address):
        return registration.apply_openemr_snapshot(self.patient, {'address': address}, self.team_nurse)

    def _confirm(self, **values):
        PatientAddress.objects.filter(patient=self.patient).update(source='check_in', confirmed_at=timezone.now(),
                                                                  **values)

    def test_the_fingerprint_rule(self):
        self.assertEqual(self._import(self.OLD)['created'], 1)
        self._confirm()                                       # the patient said "Yes"
        self.assertEqual(self._import(self.OLD)['kept'], 1)
        self._import(self.NEW)                                # staff changed it in OpenEMR
        row = PatientAddress.objects.get(patient=self.patient)
        self.assertEqual((row.line1, row.source), ('40 Elm St', 'openemr'))
        self._confirm(line1='7 Pine St')                      # the patient corrected it
        self.assertEqual(self._import(self.NEW)['kept'], 1)   # OpenEMR unchanged: the patient's stands
        status = registration.status(self.patient)
        self.assertTrue(status['addresses'][0]['differs_from_openemr'])
        self.assertEqual(self._import(dict(self.NEW, line1='9 Birch St'))['conflicts'], 1)
        item = OpenEMRSyncItem.objects.get(status='conflict')
        registration.resolve_conflict(self.patient, item.id, 'openemr', self.team_nurse)
        self.assertEqual(PatientAddress.objects.get(patient=self.patient).line1, '9 Birch St')

    def test_nothing_is_queued_for_openemr_until_sync_is_on_and_the_chart_is_linked(self):
        self.assertIsNone(registration.enqueue(self.patient, 'address', {}, ['line1']))
        with override_settings(OPENEMR_SYNC_ENABLED=True):
            self.assertIsNone(registration.enqueue(self.patient, 'address', {}, ['line1']))
            OpenEMRPatientLink.objects.create(patient=self.patient, openemr_patient_uuid='abc', confirmed_at=timezone.now())
            self.assertIsNotNone(registration.enqueue(self.patient, 'address', {'line1': 'x'}, ['line1']))

    def test_an_address_confirmed_before_openemr_was_read_is_kept(self):
        """2026-12-04: the patient typed a new address on the iPad before
        anyone read OpenEMR for them. The first import used to replace it
        with OpenEMR's (the 11-18 Practice Fusion copy) and unconfirm it."""
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='40 Elm St', city='Scottville',
                                      state='MI', zip_code='49454', source='check_in', confirmed_at=timezone.now())
        self.assertEqual(self._import(self.OLD)['kept'], 1)
        row = PatientAddress.objects.get(patient=self.patient)
        self.assertEqual((row.line1, row.source), ('40 Elm St', 'check_in'))
        self.assertIsNotNone(row.confirmed_at)
        self.assertTrue(row.openemr_fingerprint)                   # OpenEMR's value is the baseline now
        self.assertTrue(registration.status(self.patient)['addresses'][0]['differs_from_openemr'])
        self.assertEqual(self._import(self.OLD)['kept'], 1)          # OpenEMR unchanged: still the patient's
        # OpenEMR changes as well: both sides differ from the baseline.
        self.assertEqual(self._import(dict(self.OLD, line1='5 Lake St'))['conflicts'], 1)
        self.assertEqual(PatientAddress.objects.get(patient=self.patient).line1, '40 Elm St')

    def test_an_insurance_entered_by_staff_before_openemr_was_read_is_kept(self):
        PatientCoverage.objects.create(patient=self.patient, rank='primary', plan='Priority Health',
                                       member_id='PH123', source='staff', confirmed_at=timezone.now())
        counts = registration.apply_openemr_snapshot(
            self.patient, {'coverages': [{'rank': 'primary', 'plan': 'Blue Care Network', 'member_id': 'BCN9'}]},
            self.team_nurse)
        self.assertEqual(counts['kept'], 1)
        row = PatientCoverage.objects.get(patient=self.patient, rank='primary')
        self.assertEqual((row.plan, row.member_id, row.source), ('Priority Health', 'PH123', 'staff'))
        self.assertTrue(row.openemr_fingerprint)

    def test_the_status_says_whether_macs_may_bring_openemr_in(self):
        self.assertTrue(registration.status(self.patient)['openemr_auto_import'])
        with override_settings(OPENEMR_AUTO_IMPORT_ENABLED=False):
            self.assertFalse(registration.status(self.patient)['openemr_auto_import'])


class RegistrationOpenEMRLinkTests(_RegistrationBase):
    """2026-12-04: removing or replacing a chart's OpenEMR link takes what
    was brought in from the old chart, and never confirmed, with it."""

    FIRST = '6f9619ff-8b86-4011-b42d-00c04fc964ff'
    SECOND = '0e8c1f2a-3b4d-4e5f-8a9b-0c1d2e3f4a5b'
    SNAPSHOT = {'address': {'line1': '12 Oak St', 'city': 'Ludington', 'state': 'MI', 'zip': '49431'},
                'coverages': [{'rank': 'primary', 'plan': 'Blue Care Network', 'member_id': 'BCN9'}]}

    def _url(self):
        return '/api/patient/%d/openemr-link' % self.patient.id

    def _link(self, uuid):
        self._login(self.team_nurse)
        response = self.client.put(self._url(), data=json.dumps({'openemr_patient_uuid': uuid}),
                                   content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _bring_in(self):
        registration.apply_openemr_snapshot(self.patient, self.SNAPSHOT, self.team_nurse)

    def test_removing_the_link_forgets_unconfirmed_imports_and_keeps_confirmed_values(self):
        self._link(self.FIRST)
        self._bring_in()
        confirmed = PatientCoverage.objects.create(patient=self.patient, rank='secondary', plan='Medigap Plan G',
                                                   source='check_in', confirmed_at=timezone.now(),
                                                   openemr_fingerprint='a' * 64)
        OpenEMRSyncItem.objects.create(patient=self.patient, kind='address', status='conflict', payload='{}')
        response = self.client.delete(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['linked'])
        self.assertFalse(PatientAddress.objects.filter(patient=self.patient).exists())
        self.assertFalse(PatientCoverage.objects.filter(patient=self.patient, rank='primary').exists())
        confirmed.refresh_from_db()
        self.assertEqual((confirmed.plan, confirmed.openemr_fingerprint), ('Medigap Plan G', ''))
        self.assertFalse(OpenEMRSyncItem.objects.filter(patient=self.patient, status='conflict').exists())
        status = registration.status(self.patient)
        self.assertEqual(status['addresses'], [])
        _, _, prefill = registration.send_extras(self.patient, self.patient.profile, ['coverage'], timezone.now())
        self.assertNotIn('line1', prefill)
        self.assertNotIn('group_number', prefill)

    def test_another_chart_replaces_the_first_and_relinking_the_same_chart_forgets_nothing(self):
        self._link(self.FIRST)
        self._bring_in()
        self._link(self.FIRST)                                       # the same chart: nothing changes
        self.assertTrue(PatientAddress.objects.filter(patient=self.patient).exists())
        body = self._link(self.SECOND)
        self.assertEqual(body['openemr_patient_uuid'], self.SECOND)
        self.assertFalse(PatientAddress.objects.filter(patient=self.patient).exists())
        self.assertFalse(PatientCoverage.objects.filter(patient=self.patient).exists())

    def test_removing_no_link_changes_nothing(self):
        self._bring_in()                                             # imported, never linked here
        self._login(self.team_nurse)
        self.assertEqual(self.client.delete(self._url()).status_code, 200)
        self.assertTrue(PatientAddress.objects.filter(patient=self.patient).exists())

    def test_the_stamp_moves_only_when_registration_rows_were_forgotten(self):
        from emr.models import PatientMutationStamp

        def stamp():
            row = PatientMutationStamp.objects.filter(patient_id=self.patient.id).first()
            return row.last_mutation_at if row else None

        PatientMutationStamp.objects.filter(patient_id=self.patient.id).delete()
        self._link(self.FIRST)                                       # a link alone is not chart data
        self.assertIsNone(stamp())
        self.assertEqual(self.client.delete(self._url()).status_code, 200)
        self.assertIsNone(stamp())                                   # nothing brought in, nothing forgotten
        self._link(self.FIRST)
        self._bring_in()
        self.assertEqual(self.client.delete(self._url()).status_code, 200)
        self.assertIsNotNone(stamp())
        PatientMutationStamp.objects.filter(patient_id=self.patient.id).delete()
        self._link(self.FIRST)
        self._bring_in()
        self._link(self.SECOND)                                      # replacing forgets, so it stamps too
        self.assertIsNotNone(stamp())


class RegistrationPrivateTests(_RegistrationBase):

    @override_settings(TEEN_PRIVATE_FORM_ENABLED=True)
    def test_a_teens_private_answers_are_for_the_doctor(self):
        self._make_minor(years=15)
        ids, _ = self._open(['teen_private'])
        self._submit_ok(ids[0], {'teen_time_alone': True})
        self._login(self.team_nurse)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertTrue(row['private'])
        self.assertNotIn('answers', row)
        self._login(self.attending)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Teen would like time alone with the doctor', row['flags'])


class RegistrationOutboxCommandTests(_RegistrationBase):

    def test_the_outbox_says_what_is_queued_and_sends_nothing_without_a_client(self):
        import io
        from django.core.management import call_command
        OpenEMRSyncItem.objects.create(patient=self.patient, kind='address', fields='["line1"]', payload='{}')
        out = io.StringIO()
        call_command('sync_openemr_registration', '--apply', stdout=out)
        summary = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual((summary['queued'], summary['sent']), (1, 0))
        self.assertIn('no OpenEMR server-to-server credential', summary['problem'])
        self.assertEqual(OpenEMRSyncItem.objects.get().status, 'queued')
