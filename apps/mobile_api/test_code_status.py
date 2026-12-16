"""Code status at the wellness visit (2026-12-15). Invented people only."""
import datetime
import json

from django.test import override_settings
from django.utils import timezone

from emr import check_in_forms as forms
from emr import code_status as rules
from emr.models import (CheckInDevice, CheckInSession, Document, MyStoryTab, MyStoryTextComponent,
                        MyStoryTextComponentEntry, PatientAdvocate, PatientMutationStamp, UserProfile)

from .tests import _HandOffBase

SHOWN = 'CPR and shocks yes, no breathing tube'


class CodeStatusWordsTests(_HandOffBase):

    def test_only_the_exact_wordings_are_read(self):
        for text, kind in (
                ('Full code', 'full'), ('full code, wife', 'full'), ('Full code: husband...', 'full'),
                ('DNR', 'dnr'), ('dnr. Wife', 'dnr'), ('Partial code: cardiac only, wife', 'partial'),
                ('partial, cardiac only', 'partial'), ('Partial code: ' + SHOWN, 'partial'),
                ('DNR. Contact: Ruth Finch, daughter. Present: Ruth', 'dnr')):
            self.assertEqual(rules.plain(text), kind, text)
        for text in ('', None, 'partial code', 'partial code, wife', 'full code, Ruth', 'full code but no tube',
                     'DNR changed to full code', 'not full code', 'full code until March', 'DNR/DNI', 'dnr, not sure',
                     'full codeine', 'partial code: no shocks', 'cardiac only', 'wants DNR'):
            self.assertIsNone(rules.plain(text), text)

    def test_what_a_change_writes_reads_back_as_its_kind(self):
        self.assertEqual(rules.compose('partial', SHOWN, 'Ruth Finch, daughter', 'Ruth'),
                         'Partial code: %s. Contact: Ruth Finch, daughter. Present: Ruth' % SHOWN)
        for kind in ('full', 'dnr'):
            self.assertEqual(rules.plain(rules.compose(kind, contact='Ruth')), kind)
        self.assertEqual(rules.plain(rules.compose('partial', SHOWN)), 'partial')
        self.assertIsNone(rules.plain(rules.compose('partial', 'no shocks')))

    def test_the_caption_is_only_for_partial_cardiac_only(self):
        self.assertEqual(rules.caption('Partial code. Cardiac only, Ruth'), 'In this practice: ' + SHOWN)
        for text in ('Full code', 'DNR', 'cardiac only', 'was partial cardiac only, now DNR'):
            self.assertIsNone(rules.caption(text), text)


class _CodeStatusBase(_HandOffBase):

    def setUp(self):
        super().setUp()
        tab = MyStoryTab.objects.create(name='Advanced Directive', private=False, is_all=True,
                                        patient=self.patient, author=self.attending)
        self.component = MyStoryTextComponent.objects.create(
            name='Code Status', concept_id=rules.CONCEPT_ID, private=False, is_all=True, tab=tab,
            patient=self.patient, author=self.attending)
        self.base = '/api/patient/%d/code-status' % self.patient.id

    def _entry(self, text, days_ago=370, author=None, patient=None):
        row = MyStoryTextComponentEntry.objects.create(
            component=self.component, text=text, patient=patient or self.patient, author=author or self.attending)
        MyStoryTextComponentEntry.objects.filter(pk=row.pk).update(
            datetime=timezone.now() - datetime.timedelta(days=days_ago))
        return row

    def _entries(self):
        return list(MyStoryTextComponentEntry.objects.filter(patient=self.patient, component=self.component)
                    .order_by('id').values_list('text', flat=True))

    def _as(self, user, role=None):
        if role:
            UserProfile.objects.filter(user=user).update(role=role)
        self.client.force_login(user)

    def _get(self):
        response = self.client.get(self.base)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _discussed(self, entry_id):
        return self._post(self.base + '/discussed', {'entry_id': entry_id})

    def _change(self, base, kind='dnr', **extra):
        return self._post(self.base + '/change', dict({'base_entry_id': base, 'kind': kind}, **extra))

    def _ipad(self, form='awv', uuid='cs-1', **answers):
        sid = self._sent_ids([form], client_uuid=uuid)[0]
        opened = self._verify(sid)
        self.assertEqual(opened.status_code, 200, opened.content)
        return sid, opened.json()['session']

    def _answered(self, answer, key='code_status_same', status='submitted', **more):
        """A filled-in form, without walking every required question."""
        entry = rules.current(self.patient.id)
        return CheckInSession.objects.create(
            device=CheckInDevice.objects.get(pk=self.device_id), patient=self.patient, sent_by=self.team_nurse,
            form_key='awv', form_version=forms.FORMS['awv']['version'], client_uuid='a-%s' % timezone.now().timestamp(),
            status=status, submitted_at=timezone.now() if status == 'submitted' else None, closed_at=timezone.now(),
            kiosk_data=json.dumps({'context': {}, 'code_status': {'entry_id': entry.id if entry else None,
                                                                  'shown': SHOWN}}),
            answers=json.dumps(dict({'respondent': 'Me, the patient', key: answer}, **more)))


class CodeStatusCardTests(_CodeStatusBase):

    def test_the_card_shows_status_author_contact_and_due(self):
        self._entry('Full code', days_ago=900)
        newest = self._entry('Partial code, cardiac only, Ruth')
        PatientAdvocate.objects.create(patient=self.patient, has_advocate='yes', name='Ruth Finch',
                                       relationship='Daughter', phone='5555550142')
        self._as(self.attending)
        data = self._get()
        self.assertEqual((data['entry']['id'], data['entry']['text']), (newest.id, 'Partial code, cardiac only, Ruth'))
        self.assertIsNone(data['entry']['kind'])
        self.assertEqual(data['entry']['caption'], 'In this practice: ' + SHOWN)
        self.assertTrue(data['due'])
        self.assertEqual((data['may_change'], data['may_confirm']), (True, True))
        self.assertEqual(data['advocate'], {'name': 'Ruth Finch', 'relationship': 'Daughter', 'phone': '5555550142',
                                            'has_document': False})

    def test_a_chart_with_none(self):
        self._as(self.attending)
        data = self._get()
        self.assertIsNone(data['entry'])
        self.assertEqual((data['due'], data['may_confirm']), (True, False))
        self.assertEqual(self._discussed(1).json()['error'], 'no_status')
        self.assertEqual(self._change(None, 'full').status_code, 200)
        self.assertEqual(self._entries(), ['Full code'])

    def test_another_charts_status_is_never_shown_or_confirmed(self):
        other = self._entry('DNR', patient=self.attending)
        self._as(self.attending)
        self.assertIsNone(self._get()['entry'])
        mine = self._entry('Full code')
        self.assertEqual(self._discussed(other.id).json()['error'], 'status_changed')
        self.assertEqual(self._entries(), ['Full code'])
        self.assertEqual(rules.current(self.patient.id).id, mine.id)

    def test_switched_off(self):
        entry = self._entry('DNR')
        self._as(self.attending)
        with override_settings(CODE_STATUS_ENABLED=False):
            self.assertEqual(self._get(), {'success': True, 'enabled': False})
            self.assertEqual(self._discussed(entry.id).status_code, 503)
            self.assertEqual(self._change(entry.id).status_code, 503)


class CodeStatusWriteTests(_CodeStatusBase):

    def test_discussed_writes_the_same_words_with_todays_date_once(self):
        entry = self._entry('Partial code: cardiac only, wife..')
        self._as(self.attending)
        with self.assertLogs('smallbrain.code_status', level='INFO') as logged:
            first = self._discussed(entry.id)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertFalse(first.json()['already'])
        self.assertTrue(first.json()['discussed_today'])
        self.assertFalse(first.json()['due'])
        self.assertEqual(self._entries(), ['Partial code: cardiac only, wife..'] * 2)
        self.assertEqual(rules.current(self.patient.id).author_id, self.attending.id)
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())
        self.assertNotIn('cardiac', ' '.join(logged.output))
        # The same request again (its answer was lost), and a second press.
        self.assertTrue(self._discussed(entry.id).json()['already'])
        self.assertTrue(self._discussed(first.json()['entry']['id']).json()['already'])
        self.assertEqual(len(self._entries()), 2)

    def test_a_mac_that_is_behind_cannot_put_the_old_status_back(self):
        old = self._entry('Full code')
        self._entry('DNR', days_ago=1)
        self._as(self.attending)
        for response in (self._discussed(old.id), self._change(old.id, 'full')):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()['error'], 'status_changed')
            self.assertEqual(response.json()['status']['entry']['text'], 'DNR')
        self.assertEqual(self._entries(), ['Full code', 'DNR'])

    def test_a_nurse_confirms_but_never_changes(self):
        entry = self._entry('Full code')
        self._as(self.team_nurse)
        data = self._get()
        self.assertEqual((data['may_change'], data['may_confirm']), (False, True))
        refused = self._change(entry.id)
        self.assertEqual((refused.status_code, refused.json()['error']), (400, 'may_not_change'))
        self.assertEqual(self._discussed(entry.id).status_code, 200)
        self.assertEqual(self._entries(), ['Full code', 'Full code'])
        self.assertEqual(rules.current(self.patient.id).author_id, self.team_nurse.id)

    def test_a_secretary_sees_it_and_writes_nothing(self):
        entry = self._entry('Full code')
        self._as(self.team_nurse, 'secretary')
        data = self._get()
        self.assertEqual((data['may_change'], data['may_confirm']), (False, False))
        self.assertEqual(self._discussed(entry.id).json()['error'], 'may_not_confirm')
        self.assertEqual(self._change(entry.id).json()['error'], 'may_not_change')
        self.assertEqual(self._entries(), ['Full code'])

    def test_a_mid_level_changes_it(self):
        entry = self._entry('Full code')
        self._as(self.team_nurse, 'mid-level')
        self.assertEqual(self._change(entry.id).status_code, 200)
        self.assertEqual(self._entries()[-1], 'DNR')

    def test_a_patient_neither_reads_nor_writes_here(self):
        entry = self._entry('Full code')
        self._as(self.patient)
        self.assertEqual(self.client.get(self.base).status_code, 404)
        self.assertEqual(self._discussed(entry.id).status_code, 404)
        self.assertEqual(self._change(entry.id).status_code, 404)
        self.assertEqual(self._entries(), ['Full code'])

    def test_a_change_says_what_it_needs(self):
        entry = self._entry('Full code')
        self._as(self.attending)
        for extra, error in (({'kind': 'unknown'}, 'kind_required'), ({'kind': 'partial'}, 'limits_required'),
                             ({'kind': 'dnr', 'limits': 'x'}, 'bad_value'),
                             ({'kind': 'dnr', 'contact': 5}, 'bad_value'),
                             ({'kind': 'partial', 'limits': 'x' * 301}, 'bad_value')):
            response = self._change(entry.id, **extra)
            self.assertEqual((response.status_code, response.json()['error']), (400, error))
        done = self._change(entry.id, 'partial', limits=SHOWN + '.', contact='Ruth Finch, daughter')
        self.assertEqual(done.json()['entry']['text'],
                         'Partial code: %s. Contact: Ruth Finch, daughter' % SHOWN)
        # Sent again: not a second entry.
        again = self._change(entry.id, 'partial', limits=SHOWN, contact='Ruth Finch, daughter')
        self.assertTrue(again.json()['already'])
        self.assertEqual(len(self._entries()), 2)


class CodeStatusMyStoryRouteTests(_CodeStatusBase):

    def _story(self, text, component=None):
        return self._post('/api/patient/%d/my-story/%d/entry' % (self.patient.id, (component or self.component).id),
                          {'text': text})

    def test_a_patient_login_can_never_write_it(self):
        self._as(self.patient)
        self.assertEqual(self._story('DNR').status_code, 400)
        self.assertEqual(self._entries(), [])

    def test_the_staff_rule_waits_for_its_switch(self):
        self._entry('Full code')
        self._as(self.team_nurse)
        self.assertEqual(self._story('DNR').status_code, 200)
        self.assertEqual(self._entries()[-1], 'DNR')

    @override_settings(CODE_STATUS_STAFF_RULE=True)
    def test_with_the_rule_on(self):
        self._entry('Full code')
        self._as(self.team_nurse)
        self.assertEqual(self._story('DNR').json()['error'], 'may_not_change')
        self.assertEqual(self._story('Full code').status_code, 200)
        self._as(self.attending)
        self.assertEqual(self._story('DNR').status_code, 200)
        self.assertEqual(self._entries(), ['Full code', 'Full code', 'DNR'])

    @override_settings(CODE_STATUS_STAFF_RULE=True)
    def test_other_components_are_untouched(self):
        other = MyStoryTextComponent.objects.create(name='Hobbies', private=False, is_all=True,
                                                    tab=self.component.tab, patient=self.patient)
        self._as(self.team_nurse, 'secretary')
        self.assertEqual(self._story('Fishing', other).status_code, 200)


class CodeStatusIPadTests(_CodeStatusBase):

    def _shown(self, session, answers=None):
        shown, _ = forms.visible(session['form'], answers or {}, session['context'])
        return [k for k in shown if k.startswith('code_status')]

    def _label(self, session, key):
        return next(f['label'] for f in forms.fields(session['form']) if f['key'] == key)

    def test_the_patient_is_shown_what_is_on_file_in_plain_words(self):
        entry = self._entry('Partial code: cardiac only, wife')
        sid, session = self._ipad()
        self.assertEqual(self._shown(session), ['code_status_same'])
        self.assertEqual(self._label(session, 'code_status_same'),
                         'Our records say this about CPR: %s. Is this still what you want?' % SHOWN)
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=sid).kiosk_data)['code_status'],
                         {'entry_id': entry.id, 'shown': SHOWN})

    def test_text_that_cannot_be_put_plainly_never_reaches_the_ipad(self):
        self._entry('DNR per son Zebulon')
        _, session = self._ipad()
        self.assertEqual(self._shown(session), ['code_status_thought'])
        self.assertNotIn('Zebulon', json.dumps(session))
        self.assertNotIn('on file', self._label(session, 'code_status_thought'))

    def test_a_chart_with_none_and_the_switch(self):
        _, session = self._ipad('physical')
        self.assertEqual(self._shown(session), ['code_status_thought'])
        self.assertEqual(self._shown(session, {'code_status_thought': 'Not yet'}),
                         ['code_status_thought', 'code_status_who'])
        with override_settings(CHECK_IN_CODE_STATUS_ENABLED=False):
            _, session = self._ipad('physical', uuid='cs-2')
            self.assertEqual(self._shown(session), [])

    def test_nothing_about_it_is_sent_before_the_date_of_birth(self):
        self._entry('DNR')
        self._sent_ids(['awv'], client_uuid='early')
        self.assertNotIn('CPR', self._kiosk_get('/api/checkin/kiosk/current').content.decode())

    def test_an_answer_writes_no_status_and_the_filed_form_says_what_it_is(self):
        self._entry('Full code')
        sid, _ = self._ipad('physical')
        response = self._submit(sid, client_uuid='sub-cs', answers={
            'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
            'gad7_1': 'Not at all', 'gad7_2': 'Not at all', 'code_status_same': rules.WANTS_CHANGE, 'code_status_who': rules.HELPER})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self._entries(), ['Full code'])
        text = Document.objects.get(pk=CheckInSession.objects.get(pk=sid).document_id).extracted_text
        self.assertIn("%s (patient's answer, not a code status order)" % rules.WANTS_CHANGE, ' '.join(text.split()))
        self.assertIn(rules.FLAG, text)
        self._as(self.team_nurse)
        data = self._get()
        self.assertTrue(data['patient_answers'][0]['helper'])
        self.assertTrue(data['patient_answers'][0]['shown_is_current'])

    def test_wants_to_talk_waits_for_a_clinician(self):
        for answer in rules.WANTS_TALK:
            with self.subTest(answer=answer):
                CheckInSession.objects.all().delete()
                MyStoryTextComponentEntry.objects.all().delete()
                entry = self._entry('Full code')
                self._answered(answer)
                self._as(self.team_nurse)
                data = self._get()
                self.assertEqual((data['waits_for_clinician'], data['may_confirm']), (True, False))
                refused = self._discussed(entry.id)
                self.assertEqual((refused.status_code, refused.json()['error']), (409, 'clinician_needed'))
                self._as(self.attending)
                self.assertEqual(self._discussed(entry.id).status_code, 200)
                self.assertFalse(self._get()['waits_for_clinician'])
                self.assertEqual(self._entries(), ['Full code', 'Full code'])

    def test_still_what_i_want_leaves_the_nurse_able_to_confirm(self):
        entry = self._entry('Full code')
        self._answered('Yes')
        self._as(self.team_nurse)
        data = self._get()
        self.assertEqual((data['patient_answers'][0]['answer'], data['may_confirm'], data['discussed_today']),
                         ('Yes', True, False))
        self.assertEqual(self._discussed(entry.id).status_code, 200)

    def test_a_later_yes_or_an_unfinished_form_does_not_clear_it(self):
        self._entry('Full code')
        self._answered(rules.WANTS_CHANGE, status='abandoned')
        self._answered('Yes')
        self._as(self.team_nurse)
        self.assertFalse(self._get()['may_confirm'])

    def test_an_answer_after_todays_entry_asks_again(self):
        entry = self._entry('Full code', days_ago=0)
        self._answered(rules.RATHER_TALK)
        self._as(self.team_nurse)
        self.assertEqual(self._discussed(entry.id).json()['error'], 'clinician_needed')
        self._as(self.attending)
        self.assertFalse(self._get()['discussed_today'])
        self.assertFalse(self._discussed(entry.id).json()['already'])

    def test_the_card_notices_the_status_changed_after_the_patient_saw_it(self):
        self._entry('Full code')
        row = self._answered('Yes')
        self._entry('DNR', days_ago=0.5)
        CheckInSession.objects.filter(pk=row.pk).update(submitted_at=timezone.now())
        self._as(self.attending)
        answer = self._get()['patient_answers'][0]
        self.assertEqual((answer['shown'], answer['shown_is_current']), (SHOWN, False))

    def test_the_question_is_asked_again_on_a_form_that_is_sent_again(self):
        self._entry('Full code')
        sid, _ = self._ipad()
        self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': {
            'respondent': 'Me, the patient', 'code_status_same': 'Yes', 'health_worry': 'Falling'}})
        self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid, {})
        _, session = self._ipad(uuid='cs-again')
        self.assertEqual(session['draft'].get('health_worry'), 'Falling')
        self.assertNotIn('code_status_same', session['draft'])

    def test_it_is_never_carried_from_last_year(self):
        for key in ('awv', 'physical'):
            for field in forms.fields(forms.form(key)):
                if field['key'].startswith('code_status'):
                    self.assertFalse(field.get('carry'))
                    self.assertFalse(field['required'])

    def test_planning_answers_reach_the_card(self):
        self._entry('Full code')
        self._answered('Yes', advance_directive='Yes', mi_post='No', advance_directive_talk=True)
        self._as(self.attending)
        lines = {x['key']: x['answer'] for x in self._get()['planning']['answers']}
        self.assertEqual(lines, {'advance_directive': 'Yes', 'mi_post': 'No', 'advance_directive_talk': 'Yes'})
