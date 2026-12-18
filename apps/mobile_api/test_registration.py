"""Registration on the check-in iPad (2026-12-03; SBR1
PLAN_REGISTRATION_FORMS_2026-12.md): the forms, what is due, what a
submitted form writes, the staff routes, and the OpenEMR rule."""
import datetime
import io
import json
import re
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from emr import check_in_forms as forms
from emr import registration, registration_forms
from emr.models import (CheckInDevice, CheckInSession, ConsentRecord, ContactPreference, Document, FaxRecipient,
                        MinorCareAdult, OpenEMRPatientLink, OpenEMRSyncItem, PatientAddress, PatientAdvocate,
                        PatientCoverage, PatientParent, PatientPharmacy, PhotoIdRecord, RecordRelease,
                        SharingContact)
from emr import pharmacies

from apps.mobile_api import check_in

from .tests import _HandOffBase, _jpeg

PRACTICE = {'practice_name': 'Test Family Practice', 'office_phone': '(555) 010-0100',
            'office_hours': 'Monday to Friday, 8 to 5', 'after_hours_line': 'Call (555) 010-0199.',
            'privacy_officer': 'Dr. Test', 'privacy_phone': '(555) 010-0100',
            'practice_address': '1 Main St, Testville, MI 49000', 'practice_fax': '(555) 010-0101',
            'physician_name': 'Dr. Test'}
ON = override_settings(REGISTRATION_FORMS_ENABLED=True, PRACTICE_INFO=PRACTICE)
KEYS = ('coverage', 'registration', 'emergency_contacts', 'advocate', 'minor_family', 'sharing',
        'records_from_others', 'release', 'teen_private')
CARDS = registration_forms.CARD_OPTIONS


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
                                        'coverage_line': 'We have: Priority · ID ending in 1234'})
        by_key = {f['key']: f for f in forms.fields(definition)}
        self.assertEqual(by_key['who_brought']['label'], 'Who brought Sam today?')
        self.assertEqual(by_key['who_brought']['options'], ['Ann Lee', 'Bob Lee', 'Someone else'])
        self.assertEqual(by_key['insurance_changed']['help'], 'We have: Priority · ID ending in 1234')
        blank = forms.personalize(forms.FORMS['registration'], {'practice_name': 'X'})
        self.assertNotIn('{', json.dumps(blank['pages'][0]['intro']))

    def test_each_card_page_names_the_card_on_file(self):
        """Owner 2026-12-11: after Medicare and the supplement, "Your
        insurance card" read as "Insurance?". Each card's page names the card
        of its kind on file; with none, no line is added, not a blank one."""
        definition = forms.personalize(forms.FORMS['coverage'],
                                       {'card_line_other': 'We have: Blue Cross · ID ending in 9876'})
        by_key = {f['key']: f for f in forms.fields(definition)}
        for key in ('card_other_with_you', 'card_other_on_file'):
            self.assertEqual(by_key[key]['help'], 'We have: Blue Cross · ID ending in 9876')
        for key in ('card_medicare_with_you', 'card_medicare_on_file', 'insurance_changed'):
            self.assertNotIn('help', by_key[key])
        self.assertIn('not a supplement or prescription card', registration_forms.CARD_OTHER)
        pdf = registration.blank_pdf(forms.FORMS['coverage'])          # the paper form asks once a card
        self.assertEqual(pdf.count(b"Let's take a picture of this card."), len(registration.CARD_KINDS))

    def test_only_a_card_due_a_picture_offers_no_longer_having_it(self):
        """"I don't have this card anymore" is offered when nothing changed
        and the card's picture is due. After the patient ticks a card it
        would contradict the tick, so it is not offered there."""
        definition = forms.FORMS['coverage']
        due = {'has_coverage': True, 'has_address': True, 'minor': False, 'photo_due_other': True}
        shown = forms.visible(definition, {'insurance_changed': False}, due)[0]
        self.assertIn('card_other_on_file', shown)
        self.assertNotIn('card_other_with_you', shown)
        self.assertNotIn('card_medicare_on_file', shown)                 # no Medicare picture due
        by_key = {f['key']: f for f in forms.fields(definition)}
        self.assertEqual(by_key['card_other_on_file']['options'],
                         [registration_forms.TAKE_PICTURE, registration_forms.NOT_WITH_ME,
                          registration_forms.NO_LONGER])
        self.assertNotIn(registration_forms.NO_LONGER, by_key['card_other_with_you']['options'])
        picture = forms.visible(definition, {'insurance_changed': False,
                                             'card_other_on_file': registration_forms.TAKE_PICTURE}, due)[0]
        self.assertIn('card_other_front', picture)
        self.assertNotIn('other_plan', picture)                          # nothing changed: the picture only
        ticked = forms.visible(definition, dict(self.BASE, cards=[CARDS['other']]), self.CONTEXT)[0]
        self.assertIn('card_other_with_you', ticked)
        self.assertNotIn('card_other_on_file', ticked)
        with self.assertRaises(forms.AnswerError):
            self._clean(cards=[CARDS['other']], card_other_with_you=registration_forms.NO_LONGER)

    BASE = {'has_insurance': True, 'injury': 'None of these', 'mail_elsewhere': False, 'address_same': 'Yes'}
    CONTEXT = {'has_coverage': False, 'has_address': True, 'minor': False}

    def _clean(self, **answers):
        definition = forms.personalize(forms.FORMS['coverage'], {'x': 1})
        return forms.clean_answers(definition, dict(self.BASE, **answers), self.CONTEXT)

    def test_a_medicare_number_must_have_the_medicare_shape(self):
        base = {'cards': [CARDS['medicare'], CARDS['advantage']], 'advantage_plan': 'Priority Health Medicare',
                'card_medicare_with_you': 'Take a picture', 'card_medicare_front': 'medicare-front',
                'card_advantage_with_you': 'Take a picture', 'card_advantage_front': 'advantage-front'}
        with self.assertRaises(forms.AnswerError):                       # S and B are never used
            self._clean(medicare_member_id='1SB0-AB1-CD23', advantage_member_id='PH 900 412', **base)
        good = self._clean(medicare_member_id='1eg4-te5-mk73', advantage_member_id='PH 900 412', **base)
        self.assertEqual(good['medicare_member_id'], '1EG4TE5MK73')
        # The Advantage card's own ID is whatever the card says (owner 2026-12-05).
        self.assertEqual(good['advantage_member_id'], 'PH 900 412')

    def test_a_number_from_an_old_medicare_card_is_taken(self):
        """2026-12-07, a patient with the pre-2018 card: its number (the
        Social Security number and a letter) is what he has, and the iPad
        refused it with no way past. It is taken as typed; anything else that
        is not an MBI is still refused."""
        base = {'cards': [CARDS['medicare']], 'supplement_ask': 'No',
                'card_medicare_with_you': 'Take a picture', 'card_medicare_front': 'medicare-front'}
        for typed, kept in (('123-45-6789-A', '123456789A'), ('123456789 b1', '123456789B1'),
                            ('123456789TA', '123456789TA')):
            with self.subTest(typed=typed):
                self.assertEqual(self._clean(medicare_member_id=typed, **base)['medicare_member_id'], kept)
        for typed in ('12345678A', '123456789', '123456789-1A', 'PH 900 412', 'MA123456', '1SB0-AB1-CD23'):
            with self.subTest(typed=typed), self.assertRaises(forms.AnswerError):
                self._clean(medicare_member_id=typed, **base)
        self.assertTrue(forms.old_medicare_number('123-45-6789-A'))
        self.assertFalse(forms.old_medicare_number('1EG4-TE5-MK73'))

    def test_the_supplement_is_asked_only_with_medicare_and_no_advantage(self):
        """Owner 2026-12-05: red, white and blue ticked, Advantage not ->
        "Do you have a Medicare supplement?"; Yes asks for that card too."""
        definition = forms.FORMS['coverage']

        def shown(cards, **more):
            return forms.visible(definition, dict(self.BASE, cards=cards, **more), self.CONTEXT)[0]
        self.assertIn('supplement_ask', shown([CARDS['medicare']]))
        self.assertNotIn('supplement_ask', shown([CARDS['medicare'], CARDS['advantage']]))
        self.assertNotIn('supplement_ask', shown([CARDS['medicare'], CARDS['supplement']]))
        self.assertNotIn('supplement_ask', shown([CARDS['other']]))
        in_hand = {'card_supplement_with_you': 'Take a picture'}
        self.assertIn('supplement_member_id', shown([CARDS['medicare']], supplement_ask='Yes', **in_hand))
        self.assertNotIn('supplement_member_id', shown([CARDS['medicare']], supplement_ask='No', **in_hand))
        self.assertIn('card_supplement_with_you', shown([CARDS['medicare']], supplement_ask='Yes'))
        self.assertNotIn('card_supplement_with_you', shown([CARDS['medicare']], supplement_ask='No'))

    def test_every_card_asks_for_its_own_number_and_picture(self):
        definition = forms.FORMS['coverage']
        every = [CARDS[k] for k in registration.CARD_KINDS]
        here = {'card_%s_with_you' % k: 'Take a picture' for k in registration.CARD_KINDS}
        shown = forms.visible(definition, dict(self.BASE, cards=every, **here), self.CONTEXT)[0]
        for kind in registration.CARD_KINDS:
            self.assertIn(kind + '_member_id', shown)
            self.assertIn('card_%s_front' % kind, shown)
            self.assertNotIn(kind + '_plan_known', shown)

    def test_without_the_card_no_number_is_asked(self):
        """2026-12-07: the number came before "I don't have it with me" and
        was required, so a patient with no card typed "Not with me" into it.
        Now the card question comes first; with no card there is no number,
        only the plan name if they know it, and whose name it is in."""
        definition = forms.FORMS['coverage']
        every = [CARDS[k] for k in registration.CARD_KINDS]
        away = {'card_%s_with_you' % k: "I don't have it with me" for k in registration.CARD_KINDS}
        shown = forms.visible(definition, dict(self.BASE, cards=every, **away), self.CONTEXT)[0]
        for kind in registration.CARD_KINDS:
            with self.subTest(kind=kind):
                self.assertNotIn(kind + '_member_id', shown)
                self.assertNotIn(kind + '_plan', shown)
                self.assertNotIn(kind + '_group', shown)
                self.assertEqual(kind + '_plan_known' in shown, kind != 'medicare')
        self.assertIn('other_in_your_name', shown)
        by_key = {f['key']: f for f in forms.fields(definition)}
        for kind in registration.CARD_KINDS:
            self.assertFalse(by_key[kind + '_member_id']['required'])         # staff copy it from the picture
            self.assertFalse(by_key.get(kind + '_plan_known', {}).get('required'))
        # The iPad and the server decide what shows in page order: the card
        # question has to come before everything that depends on it.
        for page in definition['pages']:
            keys = [f['key'] for f in page['fields']]
            card = [k for k in keys if k.startswith('card_') and k.endswith('_with_you')]
            if card:
                self.assertEqual(keys[0], card[0], page['title'])

    def test_check_in_asks_the_every_visit_questions(self):
        """Owner 2026-12-05: hospital or ER since the last appointment
        (PCMH), and any changes to insurance; the insurance pages are the
        Insurance and address form's own, shown only while registration is on."""
        checkin = forms.FORMS['checkin']
        keys = [f['key'] for f in forms.fields(checkin)]
        for key in ('hospital_er', 'hospital_er_where', 'insurance_changed', 'cards', 'address_same'):
            self.assertIn(key, keys)
        # Owner 2026-12-09: no car accident / work injury question on any form.
        self.assertNotIn('injury', keys)
        self.assertNotIn('injury', {f['key'] for f in forms.fields(forms.FORMS['coverage'])})
        # A form open on an iPad when the question went still sends it: dropped, not refused.
        kept = forms.clean_answers(checkin, {'reason': 'Cough', 'injury': 'None of these'}, {}, partial=True)
        self.assertNotIn('injury', kept)
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(checkin, {'reason': 'Cough', 'made_up': 1}, {}, partial=True)
        coverage = {f['key'] for f in forms.fields(forms.FORMS['coverage'])}
        self.assertTrue(coverage <= set(keys))
        off = forms.visible(checkin, {'reason': 'Cough', 'hospital_er': True}, {'has_coverage': True})[0]
        self.assertIn('hospital_er_where', off)
        self.assertFalse({'insurance_changed', 'address_same', 'injury', 'id_kind'} & set(off))
        on = forms.visible(checkin, {'reason': 'Cough', 'insurance_changed': False},
                           {'registration': True, 'has_coverage': True, 'has_address': True})[0]
        self.assertIn('insurance_changed', on)
        self.assertNotIn('cards', on)
        self.assertIn('address_same', on)
        self.assertNotIn('hospital_er_where', on)

    def test_relationships_name_each_person(self):
        """A patient objected to "Child" (owner 2026-12-05)."""
        for word in ('Child', 'Spouse or partner', 'Parent', 'Brother or sister'):
            self.assertNotIn(word, registration_forms.RELATIONSHIPS)
        for word in ('Son', 'Daughter', 'Husband', 'Wife', 'Mother', 'Father', 'Brother', 'Sister'):
            self.assertIn(word, registration_forms.RELATIONSHIPS)

    def test_registration_no_longer_asks_the_contacts_or_the_advocate(self):
        keys = {f['key'] for f in forms.fields(forms.FORMS['registration'])}
        self.assertFalse({k for k in keys if k.startswith(('emergency', 'advocate', 'successor'))})
        self.assertIn('emergency2_name', {f['key'] for f in forms.fields(forms.FORMS['emergency_contacts'])})
        self.assertIn('successor_name', {f['key'] for f in forms.fields(forms.FORMS['advocate'])})

    def test_the_records_form_has_no_end_date(self):
        """Signed once, until the patient cancels (owner 2026-12-05). HIPAA
        wants an end date or event: the text names the event."""
        form = forms.FORMS['records_from_others']
        self.assertNotIn('expires_days', form)
        text = json.dumps(form)
        self.assertIn('until I am no longer a patient of', text)
        self.assertNotIn('one_year_from_today', text)
        self.assertNotIn('for one year', text)

    def test_an_insurance_number_is_filed_by_its_ending_only(self):
        field = {'key': 'x', 'type': 'text', 'mask': True}
        self.assertEqual(forms.answer_text(field, '1EG4TE5MK73'), 'ending in MK73')
        self.assertEqual(forms.answer_text(field, '123'), '(given)')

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
        self.assertEqual(self._due(), ['registration', 'emergency_contacts', 'advocate', 'sharing',
                                       'records_from_others'])

    def test_the_insurance_form_is_never_due_by_itself(self):
        """Check-in asks about insurance and address every visit."""
        self.assertNotIn('coverage', self._due())

    def _registered(self, days_ago):
        when = timezone.now() - datetime.timedelta(days=days_ago)
        ConsentRecord.objects.create(patient=self.patient, kind='registration', form_key='registration',
                                     form_version=2, signed_at=when)
        for key in ('emergency_contacts', 'advocate', 'sharing'):
            CheckInSession.objects.create(device_id=self.device_id, patient=self.patient, form_key=key,
                                          status='submitted', submitted_at=when, client_uuid='old-%s' % key)
        return when

    def test_registration_comes_due_again_after_300_days(self):
        when = self._registered(299)
        status = registration.status(self.patient)
        self.assertEqual([d['form'] for d in status['due']], ['records_from_others'])
        row = next(f for f in status['forms'] if f['form'] == 'registration')
        self.assertFalse(row['due'])
        self.assertTrue(row['guard'])
        self.assertEqual(row['next_due'], (when + datetime.timedelta(days=300)).isoformat())
        ConsentRecord.objects.filter(patient=self.patient).update(signed_at=when - datetime.timedelta(days=2))
        CheckInSession.objects.filter(patient=self.patient).update(submitted_at=when - datetime.timedelta(days=2))
        status = registration.status(self.patient)
        self.assertEqual([d['form'] for d in status['due']],
                         ['registration', 'emergency_contacts', 'advocate', 'sharing', 'records_from_others'])
        reason = next(d for d in status['due'] if d['form'] == 'registration')['reason']
        self.assertIn('asked again every 300 days', reason)

    def test_the_records_form_is_asked_once(self):
        self._registered(10)
        now = timezone.now()
        ConsentRecord.objects.create(patient=self.patient, kind='records_from_others',
                                     form_key='records_from_others', form_version=1,
                                     signed_at=now - datetime.timedelta(days=500),
                                     expires_at=now - datetime.timedelta(days=135))
        status = registration.status(self.patient)
        self.assertEqual(status['due'], [])
        row = next(f for f in status['forms'] if f['form'] == 'records_from_others')
        self.assertTrue(row['once'] and row['guard'] and not row['due'])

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
                                     form_version=1, signed_at=now - datetime.timedelta(days=5))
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
        self.assertNotIn('registration', [d['form'] for d in registration.status(self.patient)['due']])

    def test_talk_to_staff_records_no_consent_and_says_so(self):
        ids, _ = self._open(['registration'])
        self._submit_ok(ids[0], self._signed(ids[0], dict(self.REGISTRATION, payment_consent=forms.CONSENT_OPTIONS[1])))
        self.assertFalse(ConsentRecord.objects.filter(patient=self.patient).exists())
        self._login(self.team_nurse)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Registration not signed: the patient asked to talk to staff first', row['flags'])

    def _card(self, sid, kind, back=False):
        out = {'card_%s_with_you' % kind: 'Take a picture',
               'card_%s_front' % kind: {'ref': self._upload(sid, 'card_%s_front' % kind)}}
        if back:
            out['card_%s_back' % kind] = {'ref': self._upload(sid, 'card_%s_back' % kind)}
        return out

    ADDRESS = {'line1': '12 Oak St', 'city': 'Ludington', 'state': 'mi', 'zip': '49431', 'mail_elsewhere': False}

    def test_insurance_address_and_card_photos(self):
        ids, opened = self._open(['coverage'])
        sid = ids[0]
        answers = dict(self.ADDRESS, **{
            'has_insurance': True, 'cards': [CARDS['other']], 'other_plan': 'Priority Health',
            'other_member_id': 'PH123456', 'other_group': 'G1', 'other_in_your_name': True,
            'injury': 'None of these', 'id_kind': "Driver's license or state ID",
            'id_front': {'ref': self._upload(sid, 'id_front')},
            'id_back': {'ref': self._upload(sid, 'id_back'),
                        'barcode': {'last_name': 'Smith', 'date_of_birth': '1961-04-09', 'issuing_state': 'MI',
                                    'expires_on': '2030-04-09'}}})
        answers.update(self._card(sid, 'other'))
        session = self._submit_ok(sid, answers)
        coverage = PatientCoverage.objects.get(patient=self.patient, rank='primary')
        self.assertEqual((coverage.kind, coverage.plan, coverage.member_id, coverage.source),
                         ('other', 'Priority Health', 'PH123456', 'check_in'))
        self.assertIsNotNone(coverage.card_document_id)
        self.assertTrue(coverage.card_document.labels.filter(name='Registration').exists())
        address = PatientAddress.objects.get(patient=self.patient, kind='home')
        self.assertEqual((address.state, address.zip_code), ('MI', '49431'))
        photo_id = PhotoIdRecord.objects.get(patient=self.patient)
        self.assertEqual((photo_id.issuing_state, photo_id.name_matches, photo_id.dob_matches), ('MI', False, True))
        self.assertNotIn('V123', json.dumps(json.loads(session.answers)))
        # The filed form shows the member ID by its ending only.
        self.assertNotIn('PH123456', session.document.extracted_text)
        self.assertIn('ending in 3456', session.document.extracted_text)
        self._login(self.team_nurse)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Photo ID: the name on the ID does not match the chart', row['flags'])

    def test_medicare_with_an_advantage_plan_keeps_both_cards(self):
        """Owner 2026-12-05: BOTH the red, white and blue card AND the
        Advantage card, each with its number and its pictures. The Advantage
        plan is billed; the Medicare number is kept beside it."""
        ids, _ = self._open(['coverage'])
        sid = ids[0]
        answers = dict(self.ADDRESS, **{
            'has_insurance': True, 'cards': [CARDS['medicare'], CARDS['advantage'], CARDS['rx']],
            'medicare_member_id': '1EG4-TE5-MK73', 'advantage_plan': 'Priority Health Medicare',
            'advantage_member_id': 'PH 900 412 887 01', 'advantage_group': 'MA-20417',
            'rx_plan': 'SilverScript', 'rx_member_id': 'SS 4471 9920',
            'card_rx_with_you': "I don't have it with me", 'injury': 'None of these',
            'id_kind': "I don't have it with me"})
        answers.update(self._card(sid, 'medicare'))
        answers.update(self._card(sid, 'advantage', back=True))
        self._submit_ok(sid, answers)
        rows = {c.kind: c for c in PatientCoverage.objects.filter(patient=self.patient)}
        self.assertEqual({k: r.rank for k, r in rows.items()},
                         {'medicare': 'reference', 'advantage': 'primary', 'rx': 'rx'})
        self.assertEqual(rows['medicare'].member_id, '1EG4TE5MK73')
        self.assertEqual(rows['advantage'].member_id, 'PH 900 412 887 01')
        self.assertIsNotNone(rows['medicare'].card_document_id)
        self.assertIsNotNone(rows['advantage'].card_document_id)
        self.assertNotEqual(rows['medicare'].card_document_id, rows['advantage'].card_document_id)
        self.assertIsNone(rows['rx'].card_document_id)
        status = registration.status(self.patient)
        self.assertEqual([(c['kind'], c['billed']) for c in status['coverages']],
                         [('advantage', True), ('medicare', False), ('rx', False)])
        self._login(self.team_nurse)
        row = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Prescription card: not with them today, no picture', row['flags'])

    def _medicare_only(self, number, **extra):
        ids, _ = self._open(['coverage'])
        sid = ids[0]
        answers = dict(self.ADDRESS, **{
            'has_insurance': True, 'cards': [CARDS['medicare']], 'supplement_ask': 'No',
            'injury': 'None of these', 'id_kind': "I don't have it with me"}, **extra)
        if number:
            answers['medicare_member_id'] = number
        answers.update(self._card(sid, 'medicare'))
        return self._submit_ok(sid, answers)

    def _flags(self):
        self._login(self.team_nurse)
        return self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]['flags']

    @override_settings(OPENEMR_SYNC_ENABLED=True)
    def test_an_old_card_number_is_kept_and_staff_are_asked_for_the_current_one(self):
        OpenEMRPatientLink.objects.create(patient=self.patient, openemr_patient_uuid='abc', confirmed_at=timezone.now())
        session = self._medicare_only('123-45-6789-A')
        row = PatientCoverage.objects.get(patient=self.patient, kind='medicare')
        self.assertEqual((row.member_id, row.active), ('123456789A', True))
        self.assertIsNotNone(row.card_document_id)
        flags = self._flags()
        self.assertIn('Medicare: the number is from an old card (before 2018), which Medicare no longer takes; '
                      'look up the current Medicare number', flags)
        self.assertNotIn('123456789', json.dumps(flags))
        self.assertNotIn('123456789A', session.document.extracted_text)
        # OpenEMR is never sent the old number: it would replace the current one there.
        self.assertFalse(OpenEMRSyncItem.objects.filter(patient=self.patient, kind='coverage').exists())

    def test_an_old_card_number_never_replaces_a_current_one_on_file(self):
        PatientCoverage.objects.create(patient=self.patient, kind='medicare', rank='primary', plan='Medicare',
                                       payer='Medicare', member_id='1EG4TE5MK73', source='staff')
        self._medicare_only('123456789A', insurance_changed=True)
        row = PatientCoverage.objects.get(patient=self.patient, kind='medicare')
        self.assertEqual((row.member_id, row.active), ('1EG4TE5MK73', True))
        self.assertIn('Medicare: the patient typed the number from an old card (before 2018); '
                      'the current Medicare number on file was kept', self._flags())

    @override_settings(OPENEMR_SYNC_ENABLED=True)
    def test_a_current_medicare_number_raises_no_note(self):
        OpenEMRPatientLink.objects.create(patient=self.patient, openemr_patient_uuid='abc', confirmed_at=timezone.now())
        self._medicare_only('1EG4-TE5-MK73')
        self.assertFalse([f for f in self._flags() if f.startswith('Medicare:')])
        self.assertTrue(OpenEMRSyncItem.objects.filter(patient=self.patient, kind='coverage').exists())

    def _work_card(self, on_file=False, **answers):
        """Submit the Insurance and address form with only a work insurance card."""
        if on_file:
            PatientCoverage.objects.create(patient=self.patient, kind='other', rank='primary', plan='Priority Health',
                                           payer='Priority Health', member_id='PH123456', group_number='G1',
                                           source='staff')
        ids, _ = self._open(['coverage'])
        sid = ids[0]
        full = dict(self.ADDRESS, **{'has_insurance': True, 'cards': [CARDS['other']], 'other_in_your_name': True,
                                     'injury': 'None of these', 'id_kind': "I don't have it with me"})
        if on_file:
            full['insurance_changed'] = True
        if answers.pop('picture', False):
            full.update(self._card(sid, 'other'))
        else:
            full['card_other_with_you'] = "I don't have it with me"
        full.update(answers)
        self._submit_ok(sid, full)
        return PatientCoverage.objects.get(patient=self.patient, kind='other'), self._flags()

    def test_no_card_and_nothing_on_file_asks_staff_for_the_card(self):
        row, flags = self._work_card(other_plan_known='Blue Cross')
        self.assertEqual((row.plan, row.member_id, row.active), ('Blue Cross', '', True))
        self.assertIn('Insurance card: not with them today, no picture', flags)
        self.assertIn('Insurance card: no number on file, ask them to bring the card', flags)

    def test_no_card_keeps_what_is_on_file(self):
        row, flags = self._work_card(on_file=True)
        self.assertEqual((row.plan, row.member_id, row.group_number), ('Priority Health', 'PH123456', 'G1'))
        self.assertFalse([f for f in flags if 'number' in f])

    def test_no_card_naming_the_same_plan_keeps_what_is_on_file(self):
        row, flags = self._work_card(on_file=True, other_plan_known='  priority  health ')
        self.assertEqual((row.plan, row.member_id, row.group_number), ('Priority Health', 'PH123456', 'G1'))
        self.assertFalse([f for f in flags if 'number' in f])

    def test_no_card_with_another_plan_named_drops_the_old_number(self):
        row, flags = self._work_card(on_file=True, other_plan_known='Blue Cross')
        self.assertEqual((row.plan, row.member_id), ('Blue Cross', ''))
        self.assertIn('Insurance card: they named Blue Cross, the record had Priority Health; no number for it, '
                      'ask them to bring the card', flags)

    def test_filler_is_no_answer(self):
        for typed in ('Not with me', 'not with me.', "don\u2019t know", 'N/A', 'none', '?', 'at home', 'thme', ''):
            with self.subTest(typed=typed):
                self.assertFalse(forms.member_id_given(typed))
        for typed in ('PH123456', '0012345678', 'W1234 5678', 'XYZ 900 412 887 01'):
            with self.subTest(typed=typed):
                self.assertTrue(forms.member_id_given(typed))
        self.assertTrue(forms.filler_answer('Not with me'))
        self.assertFalse(forms.filler_answer('Priority Health'))
        self.assertFalse(forms.filler_answer('Nonesuch Health Plan'))

    def test_a_number_left_blank_is_copied_from_the_picture(self):
        """Owner 2026-12-07: with the card photographed, typing the number is
        optional; staff copy it from the picture."""
        row, flags = self._work_card(picture=True, other_plan='Blue Cross')
        self.assertEqual((row.plan, row.member_id), ('Blue Cross', ''))
        self.assertIsNotNone(row.card_document_id)
        self.assertIn('Insurance card: number not typed; copy it from the picture', flags)

    def test_filler_typed_as_the_number_is_never_saved(self):
        row, flags = self._work_card(picture=True, other_plan='Blue Cross', other_member_id='Not with me',
                                     other_group='n/a')
        self.assertEqual((row.plan, row.member_id, row.group_number), ('Blue Cross', '', ''))
        self.assertIn('Insurance card: number not typed; copy it from the picture', flags)

    def test_a_blank_number_keeps_the_one_on_file_for_the_same_plan(self):
        row, flags = self._work_card(on_file=True, picture=True, other_plan='Priority Health')
        self.assertEqual(row.member_id, 'PH123456')
        self.assertIn('Insurance card: number not typed; the number on file was kept, check it against the picture',
                      flags)

    def test_a_blank_number_for_a_new_plan_is_not_the_old_plans(self):
        row, flags = self._work_card(on_file=True, picture=True, other_plan='Blue Cross')
        self.assertEqual((row.plan, row.member_id), ('Blue Cross', ''))
        self.assertIn('Insurance card: number not typed; copy it from the picture', flags)

    def test_a_medicare_number_left_blank_keeps_the_current_one_on_file(self):
        PatientCoverage.objects.create(patient=self.patient, kind='medicare', rank='primary', plan='Medicare',
                                       payer='Medicare', member_id='1EG4TE5MK73', source='staff')
        self._medicare_only('', insurance_changed=True)
        self.assertEqual(PatientCoverage.objects.get(patient=self.patient, kind='medicare').member_id, '1EG4TE5MK73')
        self.assertIn('Medicare card: number not typed; the number on file was kept, check it against the picture',
                      self._flags())

    def test_a_supplement_follows_medicare_and_a_dropped_card_is_kept_as_past(self):
        ids, _ = self._open(['coverage'])
        base = dict(self.ADDRESS, injury='None of these', id_kind="I don't have it with me",
                    card_medicare_with_you="I don't have it with me",
                    card_supplement_with_you="I don't have it with me")
        self._submit_ok(ids[0], dict(base, has_insurance=True, cards=[CARDS['medicare']], supplement_ask='Yes',
                                     medicare_member_id='1EG4TE5MK73', supplement_plan='Blue Cross',
                                     supplement_member_id='XYL884'))
        ranks = dict(PatientCoverage.objects.filter(patient=self.patient).values_list('kind', 'rank'))
        self.assertEqual(ranks, {'medicare': 'primary', 'supplement': 'secondary'})
        # Next visit: an Advantage plan now, no supplement.
        ids = self._sent_ids(['coverage'], client_uuid='cov-2')
        opened = self._verify(ids[0], dob=self.dob).json()['session']
        self.assertTrue(opened['context']['has_coverage'])
        self.assertTrue(opened['context']['photo_due_medicare'])
        del base['card_supplement_with_you']
        self._submit_ok(ids[0], dict(base, address_same='Yes', insurance_changed=True, has_insurance=True,
                                     cards=[CARDS['medicare'], CARDS['advantage']],
                                     medicare_member_id='1EG4TE5MK73', advantage_plan='Humana Gold',
                                     advantage_member_id='H123', card_advantage_with_you="I don't have it with me",
                                     line1=None, city=None, state=None, zip=None), client_uuid='cov-sub-2')
        rows = {c.kind: c for c in PatientCoverage.objects.filter(patient=self.patient)}
        self.assertEqual((rows['advantage'].rank, rows['medicare'].rank), ('primary', 'reference'))
        self.assertFalse(rows['supplement'].active)
        self.assertTrue(rows['supplement'].rank.startswith('x:'))

    def test_nothing_changed_confirms_what_is_on_file(self):
        row = PatientCoverage.objects.create(patient=self.patient, rank='primary', kind='other',
                                             plan='Priority Health', member_id='PH123456', source='staff',
                                             card_photographed_at=timezone.now())
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='12 Oak St', city='Ludington',
                                      state='MI', zip_code='49431')
        ids, opened = self._open(['coverage'])
        self.assertTrue(opened['context']['photo_due_other'])       # no picture on file
        self._submit_ok(ids[0], {'insurance_changed': False, 'card_other_on_file': "I don't have it with me",
                                 'injury': 'None of these', 'id_kind': "I don't have it with me",
                                 'address_same': 'Yes', 'mail_elsewhere': False})
        row.refresh_from_db()
        self.assertEqual((row.source, row.active, row.rank), ('check_in', True, 'primary'))
        self.assertIsNotNone(row.confirmed_at)
        self.assertIn('Insurance card: not with them today, no picture', self._flags())

    def test_a_card_they_no_longer_have_is_marked_no_longer_held(self):
        """Owner 2026-12-11: nothing changed, but a card's picture is due and
        the patient no longer has that card. "I don't have this card anymore"
        marks it no longer held, the cards after it move up, and staff are
        asked to check it and whether a new card replaced it."""
        on_file = {'medicare': ('primary', 'Medicare', '1EG4TE5MK73'),
                   'other': ('secondary', 'Blue Cross', 'BC559876'),
                   'supplement': ('third', 'AARP Medigap', 'AA1234')}
        for kind, (rank, plan, number) in on_file.items():
            PatientCoverage.objects.create(patient=self.patient, kind=kind, rank=rank, plan=plan, payer=plan,
                                           member_id=number, source='staff')
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='12 Oak St', city='Ludington',
                                      state='MI', zip_code='49431')
        ids, opened = self._open(['coverage'])
        sid = ids[0]
        for kind in on_file:
            self.assertTrue(opened['context']['photo_due_' + kind])     # no picture on file
        by_key = {f['key']: f for page in opened['form']['pages'] for f in page['fields']}
        self.assertEqual(by_key['card_other_on_file']['help'], 'We have: Blue Cross · ID ending in 9876')
        self.assertEqual(by_key['card_medicare_on_file']['help'], 'We have: Medicare · ID ending in MK73')
        self.assertNotIn('help', by_key['card_medicaid_on_file'])         # no Medicaid card on file
        self._submit_ok(sid, {'insurance_changed': False, 'card_medicare_on_file': 'Take a picture',
                              'card_medicare_front': {'ref': self._upload(sid, 'card_medicare_front')},
                              'card_supplement_on_file': "I don't have it with me",
                              'card_other_on_file': "I don't have this card anymore",
                              'id_kind': "I don't have it with me", 'address_same': 'Yes', 'mail_elsewhere': False})
        rows = {c.kind: c for c in PatientCoverage.objects.filter(patient=self.patient)}
        self.assertEqual({k: r.rank for k, r in rows.items()},
                         {'medicare': 'primary', 'supplement': 'secondary', 'other': 'x:1'})
        self.assertEqual((rows['other'].active, rows['other'].source), (False, 'check_in'))
        self.assertTrue(rows['supplement'].active and rows['medicare'].active)
        self.assertIsNotNone(rows['medicare'].card_document_id)
        flags = self._flags()
        self.assertIn('Insurance card: they no longer have Blue Cross, so it is marked no longer held; check, '
                      'and ask whether a new card replaced it', flags)
        self.assertIn('Medicare supplement card: not with them today, no picture', flags)
        self.assertNotIn('BC559876', json.dumps(flags))

    def test_check_in_records_the_insurance_and_files_no_registration_label(self):
        ids, opened = self._open(['checkin'])
        self.assertTrue(opened['context']['registration'])
        sid = ids[0]
        answers = dict(self.ADDRESS, **{
            'reason': 'Cough', 'meds_changed': False, 'new_allergies': False, 'hospital_er': True,
            'hospital_er_kind': 'An emergency room visit', 'hospital_er_where': 'Corewell Ludington',
            'injury': 'None of these', 'has_insurance': True, 'cards': [CARDS['medicaid']],
            'medicaid_plan_known': 'Meridian',
            'card_medicaid_with_you': "I don't have it with me", 'id_kind': "I don't have it with me",
            'pharmacy_pick': pharmacies.NO_LOCAL, 'mail_order': False})
        session = self._submit_ok(sid, answers)
        row = PatientCoverage.objects.get(patient=self.patient)
        self.assertEqual((row.kind, row.rank, row.plan, row.member_id), ('medicaid', 'primary', 'Meridian', ''))
        self.assertTrue(PatientAddress.objects.filter(patient=self.patient, kind='home').exists())
        self.assertFalse(session.document.labels.filter(name='Registration').exists())
        self._login(self.team_nurse)
        flags = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]['flags']
        self.assertTrue(any(f.startswith('Hospital stay or ER visit since the last appointment') for f in flags))

    def test_emergency_contacts_and_the_advocate_have_forms_of_their_own(self):
        ids, opened = self._open(['emergency_contacts', 'advocate'])
        self.assertFalse(opened['context']['has_emergency'])
        self._submit_ok(ids[0], {'emergency1_name': 'Dan Vance', 'emergency1_relationship': 'Son',
                                 'emergency1_phone': '2315550142', 'emergency2_add': True,
                                 'emergency2_name': 'Ruth Ames', 'emergency2_relationship': 'Sister',
                                 'emergency2_phone': '2315550177'})
        # The two people just named are buttons on the next form of the hand-off.
        self._submit_ok(ids[1], {'advocate': 'Yes', 'advocate_pick': 'Dan Vance · Son · 231-555-0142',
                                 'successor': True, 'successor_pick': 'Ruth Ames · Sister · 231-555-0177'},
                        client_uuid='reg-sub-adv')
        status = registration.status(self.patient)
        self.assertEqual([c['name'] for c in status['emergency_contacts']['contacts']], ['Dan Vance', 'Ruth Ames'])
        self.assertEqual(status['contact']['emergency_name'], 'Dan Vance')          # older Mac builds read this
        self.assertEqual(status['advocate']['successor']['name'], 'Ruth Ames')
        # Next time they are offered back to confirm.
        ids = self._sent_ids(['emergency_contacts'], client_uuid='em-2')
        opened = self._verify(ids[0], dob=self.dob).json()['session']
        self.assertTrue(opened['context']['has_emergency'])
        self.assertEqual(opened['prefill']['emergency2_pick'], 'Ruth Ames · Sister · 231-555-0177')
        self._submit_ok(ids[0], {'emergency_same': 'Still the same'}, client_uuid='em-sub-2')
        self.assertEqual(len(registration.status(self.patient)['emergency_contacts']['contacts']), 2)

    def test_an_old_relationship_word_is_asked_again(self):
        contact = ContactPreference.objects.create(patient=self.patient, emergency_name='Dan Vance',
                                                   emergency_relationship='Child', emergency_phone='231-555-0142')
        _, opened = self._open(['emergency_contacts'])
        # The person is a button, without the word the forms no longer use.
        self.assertEqual(opened['prefill']['emergency1_pick'], 'Dan Vance · 231-555-0142')
        self.assertEqual(contact.emergency_relationship, 'Child')

    def test_what_small_brain_holds_is_offered_to_confirm(self):
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='12 Oak St', city='Ludington',
                                      state='MI', zip_code='49431', source='openemr')
        PatientCoverage.objects.create(patient=self.patient, rank='primary', plan='Priority Health',
                                       member_id='PH123456', source='openemr')
        _, opened = self._open(['coverage'])
        # A card from before kinds were recorded: the patient is asked which
        # cards they carry, once, with the plan offered.
        self.assertTrue(opened['context']['has_address'])
        self.assertFalse(opened['context']['has_coverage'])
        self.assertEqual(opened['prefill']['other_plan'], 'Priority Health')
        self.assertEqual(opened['prefill']['line1'], '12 Oak St')
        help_text = {f['key']: f.get('help') for p in opened['form']['pages'] for f in p['fields']}
        self.assertEqual(help_text['address_same'], '12 Oak St, Ludington, MI 49431')
        PatientCoverage.objects.filter(patient=self.patient).update(kind='other')
        ids = self._sent_ids(['coverage'], client_uuid='cov-known')
        opened = self._verify(ids[0], dob=self.dob).json()['session']
        help_text = {f['key']: f.get('help') for p in opened['form']['pages'] for f in p['fields']}
        self.assertEqual(help_text['insurance_changed'], 'We have: Priority Health · ID ending in 3456')

    def test_the_sharing_list_replaces_the_last_one(self):
        ids, _ = self._open(['sharing'])
        self._submit_ok(ids[0], self._signed(ids[0], {
            'person1_name': 'Ann Vance', 'person1_relationship': 'Wife', 'person1_hears': 'Everything',
            'person1_voicemail': True, 'person1_pickup': True, 'add_person2': False}))
        first = SharingContact.objects.get(patient=self.patient)
        self.assertEqual(first.consent.expires_at.date(), (timezone.now() + datetime.timedelta(days=365)).date())
        ids, _ = self._open(['records_from_others'])
        self._submit_ok(ids[0], self._signed(ids[0], {'records_consent': 'I agree', 'copy_email': 'No thanks'}),
                        client_uuid='reg-sub-2')
        # Signed once, until the patient cancels it: no end date.
        self.assertTrue(ConsentRecord.objects.filter(patient=self.patient, kind='records_from_others',
                                                     expires_at__isnull=True, form_version=2).exists())
        ids = self._sent_ids(['sharing'], client_uuid='reg-sharing-2')
        self._verify(ids[0], dob=self.dob)
        self._submit_ok(ids[0], {'person1_pick': 'No one'}, client_uuid='reg-sub-3')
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


class RegistrationPeopleListTests(_RegistrationBase):
    """People already on file are buttons wherever a form asks for a person
    (owner 2026-12-17), so nobody types the same name and number twice."""

    ANN = 'Ann Vance · Wife · 231-555-0142'

    def _fields(self, opened):
        return {f['key']: f for p in opened['form']['pages'] for f in p['fields']}

    def _emergency(self, **extra):
        values = dict(emergency_name='Ann Vance', emergency_relationship='Wife', emergency_phone='231-555-0142')
        values.update(extra)
        return ContactPreference.objects.create(patient=self.patient, **values)

    def test_a_chart_that_names_no_one_sees_the_forms_as_before(self):
        ids, opened = self._open(['emergency_contacts', 'advocate', 'sharing'])
        self.assertFalse(opened['context']['has_people'])
        self.assertEqual(self._fields(opened)['emergency1_pick']['options'], ['Someone else', 'No one'])
        self._submit_ok(ids[0], {'emergency1_name': 'Ann Vance', 'emergency1_relationship': 'Wife',
                                 'emergency1_phone': '2315550142', 'emergency2_add': False})
        self.assertEqual(registration.status(self.patient)['contact']['emergency_name'], 'Ann Vance')

    def test_a_person_typed_once_is_a_button_on_every_later_form(self):
        ids, _ = self._open(['emergency_contacts', 'advocate', 'sharing'])
        self._submit_ok(ids[0], {'emergency1_name': 'Ann Vance', 'emergency1_relationship': 'Wife',
                                 'emergency1_phone': '2315550142', 'emergency2_add': False})
        opened = self.kiosk.get('/api/checkin/kiosk/current', **self._auth()).json()['session']
        self.assertEqual(opened['form']['key'], 'advocate')
        self.assertTrue(opened['context']['has_people'])
        self.assertEqual(self._fields(opened)['advocate_pick']['options'], [self.ANN, 'Someone else'])
        # Nothing is chosen for a role she does not hold.
        self.assertNotIn('advocate_pick', opened['prefill'])
        self._submit_ok(ids[1], {'advocate': 'Yes', 'advocate_pick': self.ANN, 'successor': False},
                        client_uuid='people-adv')
        advocate = PatientAdvocate.objects.get(patient=self.patient)
        self.assertEqual((advocate.name, advocate.relationship, advocate.phone),
                         ('Ann Vance', 'Wife', '231-555-0142'))
        # What she may hear is asked for this role; a tap gives only who she is.
        response = self._submit(ids[2], self._signed(ids[2], {'person1_pick': self.ANN}), client_uuid='people-sh')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()['field'], 'person1_hears')
        self._submit_ok(ids[2], self._signed(ids[2], {
            'person1_pick': self.ANN, 'person1_hears': 'Only appointments and billing',
            'person1_voicemail': False, 'person1_pickup': True, 'add_person2': False}), client_uuid='people-sh2')
        person = SharingContact.objects.get(patient=self.patient)
        self.assertEqual((person.name, person.phone, person.hears, person.voicemail, person.pickup),
                         ('Ann Vance', '231-555-0142', 'appointments_billing', False, True))

    def test_the_person_who_holds_a_role_opens_already_chosen(self):
        self._emergency()
        _, opened = self._open(['emergency_contacts', 'advocate'])
        self.assertEqual(opened['prefill']['emergency1_pick'], self.ANN)
        self.assertNotIn('emergency1_name', opened['prefill'])
        self.assertNotIn('emergency1_phone', opened['prefill'])

    def test_the_person_behind_a_button_never_goes_to_the_ipad_as_data(self):
        self._emergency()
        ids, opened = self._open(['emergency_contacts'])
        self.assertNotIn('people_choices', json.dumps(opened))
        kiosk = json.loads(CheckInSession.objects.get(pk=ids[0]).kiosk_data)
        self.assertEqual(kiosk['facts']['people_choices'][self.ANN]['name'], 'Ann Vance')

    def test_a_button_that_is_not_on_the_list_is_refused(self):
        self._emergency()
        ids, _ = self._open(['emergency_contacts'])
        response = self._submit(ids[0], {'emergency_same': 'Something changed',
                                         'emergency1_pick': 'Mallory Other · Wife · 231-555-0000'})
        self.assertEqual(response.status_code, 400, response.content)

    def test_someone_else_is_typed_and_no_one_clears_the_list(self):
        self._emergency()
        ids, _ = self._open(['emergency_contacts'])
        self._submit_ok(ids[0], {'emergency_same': 'Something changed', 'emergency1_pick': 'Someone else',
                                 'emergency1_name': 'Dan Vance', 'emergency1_relationship': 'Son',
                                 'emergency1_phone': '2315550177', 'emergency2_add': True,
                                 'emergency2_pick': self.ANN})
        self.assertEqual([(c['name'], c['phone']) for c in
                          registration.status(self.patient)['emergency_contacts']['contacts']],
                         [('Dan Vance', '231-555-0177'), ('Ann Vance', '231-555-0142')])
        ids = self._sent_ids(['emergency_contacts'], client_uuid='people-none')
        self._verify(ids[0], dob=self.dob)
        self._submit_ok(ids[0], {'emergency_same': 'Something changed', 'emergency1_pick': 'No one'},
                        client_uuid='people-none-sub')
        self.assertEqual(registration.status(self.patient)['emergency_contacts']['contacts'], [])

    def test_the_same_person_tapped_twice_is_listed_once(self):
        self._emergency()
        ids, _ = self._open(['emergency_contacts'])
        self._submit_ok(ids[0], {'emergency_same': 'Something changed', 'emergency1_pick': self.ANN,
                                 'emergency2_add': True, 'emergency2_pick': self.ANN})
        self.assertEqual(len(registration.status(self.patient)['emergency_contacts']['contacts']), 1)

    def test_a_number_typed_again_changes_that_role_only_and_staff_are_told(self):
        self._emergency()
        ids, _ = self._open(['advocate'])
        session = self._submit_ok(ids[0], {
            'advocate': 'Yes', 'advocate_pick': 'Someone else', 'advocate_name': 'ann  vance',
            'advocate_relationship': 'Wife', 'advocate_phone': '2315550199', 'successor': False})
        self.assertEqual(PatientAdvocate.objects.get(patient=self.patient).phone, '231-555-0199')
        self.assertEqual(ContactPreference.objects.get(patient=self.patient).emergency_phone, '231-555-0142')
        self.assertEqual(json.loads(session.kiosk_data)['registration_notes'][0],
                         'ann vance is on file with two phone numbers: check which is right')

    def test_one_button_per_name_with_the_newer_number(self):
        now = timezone.now()
        self._emergency(confirmed_at=now - datetime.timedelta(days=400))
        PatientAdvocate.objects.create(patient=self.patient, has_advocate='yes', name='ANN VANCE',
                                       relationship='', phone='231-555-0199', confirmed_at=now)
        people = registration.known_people(self.patient, now)
        self.assertEqual(people, [{'name': 'ANN VANCE', 'relationship': 'Wife', 'phone': '231-555-0199'}])

    def test_the_patients_own_name_and_filler_are_never_buttons(self):
        self._emergency(emergency_name='n/a')
        PatientCoverage.objects.create(patient=self.patient, rank='primary', kind='other', plan='Priority Health',
                                       subscriber_name='%s %s' % (self.patient.first_name, self.patient.last_name))
        self.assertEqual(registration.known_people(self.patient, timezone.now()), [])

    def test_the_bill_payer_and_the_insurance_holder_take_a_tap(self):
        self._emergency()
        ids, opened = self._open(['registration'])
        fields = self._fields(opened)
        self.assertEqual(fields['guarantor_pick']['options'], [self.ANN, 'Someone else'])
        facts = json.loads(CheckInSession.objects.get(pk=ids[0]).kiosk_data)['facts']
        person = registration.person_answer({'guarantor_pick': self.ANN}, facts, 'guarantor')
        self.assertEqual(person, {'name': 'Ann Vance', 'relationship': 'Wife', 'phone': '231-555-0142'})
        values = {'subscriber_name': '', 'subscriber_relationship': ''}
        registration._card_subscriber('other', values, {'other_in_your_name': False,
                                                        'other_subscriber_pick': self.ANN}, facts, [])
        self.assertEqual(values, {'subscriber_name': 'Ann Vance', 'subscriber_relationship': 'Wife'})

    def test_a_minors_parents_are_offered_as_emergency_contacts(self):
        self._make_minor()
        PatientParent.objects.create(patient=self.patient, position=1, name='Ann Vance', relationship='Mother',
                                     phone='231-555-0142')
        _, opened = self._open(['emergency_contacts'])
        self.assertEqual(self._fields(opened)['emergency1_pick']['options'][0], 'Ann Vance · Mother · 231-555-0142')

    def test_a_form_with_answers_of_its_own_keeps_the_buttons_it_was_sent_with(self):
        ids, _ = self._open(['advocate'])
        self._emergency()
        session = CheckInSession.objects.get(pk=ids[0])
        session.answers = json.dumps({'advocate': 'Yes'})
        self.assertFalse(check_in._refresh_people(session, timezone.now()))
        session.answers = '{}'
        self.assertTrue(check_in._refresh_people(session, timezone.now()))


class CoverageFillerReportTests(_RegistrationBase):

    def test_lists_non_answers_by_field_name_never_by_value(self):
        def card(kind, rank, **values):
            return PatientCoverage.objects.create(patient=self.patient, kind=kind, rank=rank, source='check_in',
                                                  **values)
        junk = card('other', 'primary', plan='Not with me', member_id='Not with me', group_number='n/a')
        old = card('medicare', 'reference', plan='Medicare', member_id='123456789A')
        card('rx', 'rx', plan='SilverScript', member_id='SS 4471 9920')
        early = card('medicaid', 'secondary', plan='none', member_id='?')
        PatientCoverage.objects.filter(pk=early.pk).update(updated_at=timezone.now() - datetime.timedelta(days=30))
        out = io.StringIO()
        call_command('report_coverage_filler', '--since', str(timezone.localdate() - datetime.timedelta(days=3)),
                     stdout=out)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        rows = {r['coverage_id']: r for r in lines if r['kind'] == 'coverage'}
        self.assertEqual(set(rows), {junk.id, old.id})
        self.assertEqual(rows[junk.id]['needs_a_look'], ['plan', 'member_id', 'group_number'])
        self.assertEqual(rows[old.id]['needs_a_look'], ['old_medicare_number'])
        summary = lines[-1]
        self.assertEqual((summary['kind'], summary['checked'], summary['needing_a_look']), ('summary', 3, 2))
        self.assertNotIn('123456789', out.getvalue())
        self.assertNotIn('Not with me', out.getvalue())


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

    # --- My Data (2026-12-05): one card at a time, contacts, the advocate

    def test_staff_enter_each_card_and_the_billing_order_follows(self):
        self._login(self.team_nurse)
        bad = self._edit({'type': 'coverage', 'kind': 'medicare', 'member_id': '123'})
        self.assertEqual(bad.json(), {'error': 'bad_value', 'field': 'member_id'})
        self.assertEqual(self._edit({'type': 'coverage', 'kind': 'medicare',
                                     'member_id': '1eg4-te5-mk73'}).status_code, 200)
        body = self._edit({'type': 'coverage', 'kind': 'advantage', 'plan': 'Priority Health Medicare',
                           'member_id': 'PH 900'}).json()
        self.assertEqual([(c['kind'], c['rank'], c['billed']) for c in body['coverages']],
                         [('advantage', 'primary', True), ('medicare', 'reference', False)])
        body = self._edit({'type': 'coverage', 'kind': 'rx', 'plan': 'SilverScript', 'member_id': 'SS1',
                           'rx_bin': '004336', 'rx_pcn': 'MEDDADV', 'rx_group': 'RX8125'}).json()
        self.assertEqual(body['coverages'][-1]['rx_bin'], '004336')
        # Ending the Advantage plan makes Medicare the one that is billed.
        body = self._edit({'type': 'coverage', 'kind': 'advantage', 'active': False}).json()
        active = [(c['kind'], c['rank']) for c in body['coverages'] if c['active']]
        self.assertEqual(active, [('medicare', 'primary'), ('rx', 'rx')])
        self.assertEqual(self._edit({'type': 'coverage', 'kind': 'vision', 'member_id': '1'}).json()['field'], 'kind')

    def test_a_card_from_before_kinds_is_told_which_card_it_is(self):
        old = PatientCoverage.objects.create(patient=self.patient, rank='primary', plan='Priority Health',
                                             member_id='PH123', source='openemr')
        self._login(self.team_nurse)
        body = self._edit({'type': 'coverage', 'kind': 'other', 'id': old.id, 'plan': 'Priority Health',
                           'member_id': 'PH123'}).json()
        self.assertEqual([(c['id'], c['kind'], c['rank']) for c in body['coverages']], [(old.id, 'other', 'primary')])

    def test_staff_edit_the_emergency_contacts_the_advocate_and_how_we_contact(self):
        self._login(self.team_nurse)
        body = self._edit({'type': 'emergency', 'contacts': [
            {'name': 'Dan Vance', 'relationship': 'Son', 'phone': '2315550142'},
            {'name': 'Ruth Ames', 'relationship': 'Sister', 'phone': ''}]}).json()
        self.assertEqual(body['changed'], ['contacts'])
        self.assertEqual(body['emergency_contacts']['contacts'][0],
                         {'name': 'Dan Vance', 'relationship': 'Son', 'phone': '231-555-0142'})
        three = [{'name': 'A'}, {'name': 'B'}, {'name': 'C'}]
        self.assertEqual(self._edit({'type': 'emergency', 'contacts': three}).json()['field'], 'contacts')
        body = self._edit({'type': 'advocate', 'has_advocate': 'yes', 'name': 'Dan Vance', 'relationship': 'Son',
                           'successor': {'name': 'Ruth Ames', 'relationship': 'Sister'}}).json()
        self.assertEqual((body['advocate']['name'], body['advocate']['successor']['name']),
                         ('Dan Vance', 'Ruth Ames'))
        self.assertEqual(self._edit({'type': 'advocate', 'has_advocate': 'yes'}).json()['field'], 'name')
        body = self._edit({'type': 'advocate', 'has_advocate': 'no'}).json()
        self.assertEqual((body['advocate']['name'], body['advocate']['successor']), ('', None))
        body = self._edit({'type': 'contact', 'texts': True}).json()
        self.assertEqual((body['changed'], body['contact']['texts']), (['texts'], True))
        self.assertEqual(body['contact']['emergency_name'], 'Dan Vance')

    def test_a_patient_reads_their_own_data_and_nothing_about_what_is_due(self):
        PatientCoverage.objects.create(patient=self.patient, rank='primary', kind='other', plan='Priority Health',
                                       member_id='PH123')
        self._login(self.patient, password='x')
        body = self.client.get('/api/patient/%d/registration' % self.patient.id).json()
        self.assertTrue(body['read_only'])
        self.assertEqual(body['due'], [])
        self.assertEqual(body['coverages'][0]['plan'], 'Priority Health')
        self.assertEqual(self.client.get('/api/patient/%d/registration' % self.stranger_doc.id).status_code, 404)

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


class PharmacyListTests(SimpleTestCase):
    """The area list Check-in offers (owner 2026-12-08)."""

    def test_the_nearest_stores_come_first_and_closed_ones_never(self):
        ludington = pharmacies.nearby('49431')
        self.assertEqual(len(ludington), pharmacies.NEARBY_COUNT)
        self.assertEqual({r['city'] for r in ludington[:3]}, {'Ludington'})
        self.assertEqual(pharmacies.nearby('49660')[0]['city'], 'Manistee')
        self.assertEqual(pharmacies.home_zip(''), '49431')                  # no address: the practice
        self.assertEqual(pharmacies.home_zip('90210'), '49431')             # not in Michigan
        npis = {r['npi'] for r in pharmacies.area_list()}
        self.assertNotIn('1548379092', npis)       # Rite Aid, Ludington: closed with every Rite Aid in 2024
        self.assertNotIn('1164449070', npis)       # Nichols Drug, Scottville: closed
        self.assertIn('1710992821', npis)          # Walgreens, Ludington
        self.assertTrue(all(r['name'] and r['address'] and r['city'] for r in pharmacies.area_list()))

    def test_every_choice_reads_differently_and_finds_its_store(self):
        options, by_option = pharmacies.choices('49431')
        self.assertEqual(len(set(options)), len(options))
        for text in options:
            self.assertEqual(pharmacies.option(pharmacies.find(by_option[text])).split(' 4')[0], text.split(' 4')[0])

    def test_the_insurances_own_mail_order_pharmacy_comes_first(self):
        self.assertEqual(pharmacies.mail_options(['Humana Gold Plus HMO'])[0], 'CenterWell Pharmacy')
        self.assertEqual(pharmacies.mail_options(['AARP Medicare Advantage'])[0], 'Optum Home Delivery')
        self.assertEqual(pharmacies.mail_options(['Aetna Medicare'])[0], 'CVS Caremark Mail Service Pharmacy')
        self.assertEqual(pharmacies.mail_options(['Cigna'])[0], 'Express Scripts Pharmacy')
        plain = pharmacies.mail_options(['Blue Care Network'])
        self.assertEqual(plain, [name for name, _ in pharmacies.MAIL_ORDER])     # no guess
        self.assertEqual(len(pharmacies.mail_options(['Humana'])), len(pharmacies.MAIL_ORDER))


class RegistrationPharmacyTests(_RegistrationBase):
    """Check-in asks for the pharmacy once and then to confirm it (owner
    2026-12-08); staff can set it on My Data."""

    VISIT = {'reason': 'Cough', 'meds_changed': False, 'new_allergies': False, 'hospital_er': False,
             'injury': 'None of these', 'has_insurance': False, 'id_kind': "I don't have it with me",
             'line1': '12 Oak St', 'city': 'Ludington', 'state': 'mi', 'zip': '49431', 'mail_elsewhere': False}

    def _fields(self, opened):
        return {f['key']: f for p in opened['form']['pages'] for f in p['fields']}

    def test_check_in_offers_the_nearest_stores_and_keeps_the_choice(self):
        PatientAddress.objects.create(patient=self.patient, kind='home', line1='12 Oak St', city='Ludington',
                                      state='MI', zip_code='49431')
        ids, opened = self._open(['checkin'])
        self.assertFalse(opened['context']['has_pharmacy'])
        offered = self._fields(opened)['pharmacy_pick']['options']
        self.assertEqual(offered[-2:], [pharmacies.SOMEWHERE_ELSE, pharmacies.NO_LOCAL])
        self.assertEqual(len(offered), pharmacies.NEARBY_COUNT + 2)
        walgreens = next(o for o in offered if o.startswith('Walgreens · 33 S Pere Marquette'))
        answers = dict(self.VISIT, address_same='Yes', pharmacy_pick=walgreens, mail_order=True,
                       mail_order_pick='Amazon Pharmacy')
        self._submit_ok(ids[0], answers)
        local = PatientPharmacy.objects.get(patient=self.patient, kind='local')
        self.assertEqual((local.npi, local.name, local.city, local.source, local.session_id),
                         ('1710992821', 'Walgreens', 'Ludington', 'check_in', ids[0]))
        self.assertIsNotNone(local.confirmed_at)
        status = registration.status(self.patient)
        self.assertEqual(status['pharmacies']['local']['name'], 'Walgreens')
        self.assertTrue(status['pharmacies']['local']['on_list'])
        self.assertEqual(status['pharmacies']['mail']['name'], 'Amazon Pharmacy')
        self.assertEqual(status['pharmacy_choices']['nearby'][0]['city'], 'Ludington')

        # Next visit: confirm it; mail order stopped.
        ids = self._sent_ids(['checkin'], client_uuid='rx-2')
        opened = self._verify(ids[0], dob=self.dob).json()['session']
        self.assertTrue(opened['context']['has_pharmacy'])
        fields = self._fields(opened)
        self.assertEqual(fields['pharmacy_same']['help'], 'Walgreens, 33 S Pere Marquette Hwy, Ludington')
        self.assertEqual(fields['mail_order_same']['help'], 'Amazon Pharmacy')
        self._submit_ok(ids[0], dict(self.VISIT, address_same='Yes', pharmacy_same='Yes', mail_order_same='No',
                                     mail_order=False), client_uuid='rx-sub-2')
        self.assertEqual(PatientPharmacy.objects.get(patient=self.patient, kind='local').session_id, ids[0])
        self.assertFalse(PatientPharmacy.objects.get(patient=self.patient, kind='mail').active)
        self.assertIsNone(registration.status(self.patient)['pharmacies']['mail'])

    def test_a_store_not_on_the_list_is_typed_and_noted_for_staff(self):
        ids, opened = self._open(['checkin'])
        self._submit_ok(ids[0], dict(self.VISIT, pharmacy_pick=pharmacies.SOMEWHERE_ELSE,
                                     pharmacy_other="  Bonser's   Pharmacy, Custer ", mail_order=False))
        local = PatientPharmacy.objects.get(patient=self.patient, kind='local')
        self.assertEqual((local.npi, local.name), ('', "Bonser's Pharmacy, Custer"))
        self.assertFalse(registration.status(self.patient)['pharmacies']['local']['on_list'])
        notes = json.loads(CheckInSession.objects.get(pk=ids[0]).kiosk_data)['registration_notes']
        self.assertIn('Pharmacy typed in, not on the list: "Bonser\'s Pharmacy, Custer"', notes)
        # "I don't use a local pharmacy" ends it; the row stays.
        ids = self._sent_ids(['checkin'], client_uuid='rx-none')
        self._verify(ids[0], dob=self.dob)
        self._submit_ok(ids[0], dict(self.VISIT, address_same='Yes', pharmacy_same='No, it changed',
                                     pharmacy_pick=pharmacies.NO_LOCAL, mail_order=False), client_uuid='rx-sub-n')
        self.assertFalse(PatientPharmacy.objects.get(patient=self.patient, kind='local').active)

    def test_a_typed_dont_know_is_not_saved_as_a_pharmacy(self):
        ids, _ = self._open(['checkin'])
        self._submit_ok(ids[0], dict(self.VISIT, pharmacy_pick=pharmacies.SOMEWHERE_ELSE,
                                     pharmacy_other="I don't know", mail_order=True,
                                     mail_order_pick=pharmacies.ANOTHER_MAIL, mail_order_other='n/a'))
        self.assertFalse(PatientPharmacy.objects.filter(patient=self.patient).exists())
        notes = json.loads(CheckInSession.objects.get(pk=ids[0]).kiosk_data)['registration_notes']
        self.assertTrue(any(n.startswith('Pharmacy not named') for n in notes))
        self.assertTrue(any(n.startswith('Mail-order pharmacy not named') for n in notes))

    def test_the_mail_order_list_starts_with_the_insurances_own(self):
        PatientCoverage.objects.create(patient=self.patient, rank='primary', kind='advantage',
                                       plan='Humana Gold Plus HMO', member_id='H123', source='staff')
        _, opened = self._open(['checkin'])
        self.assertEqual(self._fields(opened)['mail_order_pick']['options'][0], 'CenterWell Pharmacy')

    def test_the_page_needs_registration_on(self):
        ON.disable()
        self.addCleanup(ON.enable)
        sid = self._sent_ids(['checkin'], client_uuid='rx-off')[0]
        opened = self._verify(sid, dob=self.dob).json()['session']
        shown = forms.visible(opened['form'], {}, opened['context'])[0]
        self.assertFalse({'pharmacy_pick', 'pharmacy_same', 'mail_order'} & set(shown))

    def test_staff_set_and_remove_the_pharmacy_on_my_data(self):
        self._login(self.team_nurse)
        url = '/api/patient/%d/registration/edit' % self.patient.id
        response = self._post(url, {'type': 'pharmacy', 'kind': 'local', 'npi': '1710992821'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['pharmacies']['local']['name'], 'Walgreens')
        row = PatientPharmacy.objects.get(patient=self.patient, kind='local')
        self.assertEqual((row.source, row.updated_by), ('staff', self.team_nurse))
        response = self._post(url, {'type': 'pharmacy', 'kind': 'mail', 'name': ' Express Scripts Pharmacy '})
        self.assertEqual(response.json()['pharmacies']['mail']['name'], 'Express Scripts Pharmacy')
        response = self._post(url, {'type': 'pharmacy', 'kind': 'local', 'name': 'Bonser\'s Pharmacy',
                                    'city': 'Custer'})
        self.assertEqual(response.json()['pharmacies']['local']['npi'], '')
        self.assertEqual(self._post(url, {'type': 'pharmacy', 'kind': 'local', 'npi': '1548379092'}).json()['field'],
                         'npi')                                       # a closed store is not on the list
        self.assertEqual(self._post(url, {'type': 'pharmacy', 'kind': 'local', 'remove': True}).status_code, 200)
        self.assertIsNone(registration.status(self.patient)['pharmacies']['local'])
