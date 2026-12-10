"""What matters most to the patient, asked on Check-in and filed by itself,
and a birth date one day from the chart's (owner decisions 2026-12-10).

Invented people only."""
import datetime
import json

from django.test import override_settings
from django.utils import timezone

from emr import check_in_forms as forms
from emr.models import (CheckInSession, MyStoryTab, MyStoryTextComponentEntry, PatientValue, UserProfile)

from .tests import _CheckInBase, _HandOffBase

FAMILY = 'Being with family and friends'
HOME = 'Staying in my own home'


class CheckInValueTests(_HandOffBase):

    PHYSICAL = {'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
                'gad7_1': 'Not at all', 'gad7_2': 'Not at all'}

    def _day(self, day=None):
        day = day or timezone.localdate()
        return '%d/%d/%d' % (day.month, day.day, day.year)

    def _opened(self, keys=('checkin',), client_uuid='value-1', **extra):
        ids = self._sent_ids(list(keys), client_uuid=client_uuid, **extra)
        opened = self._verify(ids[0])
        self.assertEqual(opened.status_code, 200, opened.content)
        return ids, opened.json()['session']

    def _send_in(self, sid, client_uuid='sub-value-1', **answers):
        response = self._submit(sid, answers=dict(self.GOOD, **answers), client_uuid=client_uuid)
        self.assertEqual(response.status_code, 200, response.content)

    def _on_file(self, text=FAMILY, days_ago=30):
        day = timezone.localdate() - datetime.timedelta(days=days_ago)
        return PatientValue.objects.create(patient=self.patient, text=text, asked_on=day, confirmed_on=day)

    def _summary(self):
        return UserProfile.objects.get(user=self.patient).summary

    def _shown(self, session, answers=None):
        """The keys the patient is shown on the form as sent."""
        shown, _ = forms.visible(session['form'], answers or {}, session['context'])
        return [k for k in ('value_same', 'value_pick', 'value_other', 'what_matters', 'matters_most') if k in shown]

    # -- the first time ----------------------------------------------------
    def test_it_is_the_first_page_and_asks_the_full_question_when_none_is_on_file(self):
        _, session = self._opened()
        self.assertEqual(session['form']['pages'][0]['title'], 'What matters to you')
        self.assertEqual({k: session['context'][k] for k in ('value_page', 'has_value', 'value_due', 'value_today')},
                         {'value_page': True, 'has_value': False, 'value_due': True, 'value_today': False})
        self.assertEqual(self._shown(session), ['value_pick'])
        self.assertEqual(self._shown(session, {'value_pick': 'Something else'}), ['value_pick', 'value_other'])
        pick = [f for f in forms.fields(session['form']) if f['key'] == 'value_pick'][0]
        self.assertEqual((pick['type'], pick['required'], pick['options'][-1]), ('choice', False, 'Something else'))

    def test_an_answer_files_itself(self):
        UserProfile.objects.filter(user=self.patient).update(summary='Retired teacher.')
        ids, _ = self._opened()
        with self.assertLogs('smallbrain.checkin', level='INFO') as logged:
            self._send_in(ids[0], value_pick=FAMILY)
        row = PatientValue.objects.get(patient=self.patient)
        today = timezone.localdate()
        self.assertEqual((row.text, row.asked_on, row.confirmed_on, row.session_id), (FAMILY, today, today, ids[0]))
        self.assertEqual(self._summary(), 'Retired teacher.\nWhat matters to me (%s): %s' % (self._day(), FAMILY))
        entry = MyStoryTextComponentEntry.objects.get(patient=self.patient)
        # In the name of the staff member who sent the form, as the filed form is.
        self.assertEqual((entry.component.name, entry.text, entry.author_id),
                         ('What matters most to me', FAMILY, self.team_nurse.id))
        self.assertEqual(MyStoryTab.objects.get(name='Values').author_id, self.attending.id)
        # The words never reach the log.
        filed = [line for line in logged.output if 'checkin_value_filed' in line]
        self.assertEqual(len(filed), 1)
        self.assertNotIn('family', ' '.join(logged.output).lower())
        # Review has nothing left to tick, and a tick sent by an older Mac adds nothing.
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertTrue(review['values_filed'])
        self.assertNotIn('values', review)
        applied = self._post('/api/checkin/session/%d/apply' % ids[0],
                             {'photo': False, 'phone': False, 'email': False, 'values': True})
        self.assertEqual(applied.json()['session']['applied'], [])
        self.assertEqual(MyStoryTextComponentEntry.objects.filter(patient=self.patient).count(), 1)

    def test_their_own_words_are_kept_and_a_non_answer_is_not(self):
        ids, _ = self._opened()
        self._send_in(ids[0], value_pick='Something else', value_other='  Seeing my  grandson graduate ')
        self.assertEqual(PatientValue.objects.get(patient=self.patient).text, 'Seeing my grandson graduate')
        self.assertIn('Seeing my grandson graduate', self._summary())

    def test_something_else_with_nothing_typed_or_filler_files_nothing(self):
        for n, typed in enumerate(('', 'n/a', "don't know")):
            ids, _ = self._opened(client_uuid='filler-%d' % n)
            self._send_in(ids[0], client_uuid='sub-filler-%d' % n, value_pick='Something else', value_other=typed)
        self.assertFalse(PatientValue.objects.exists())
        self.assertFalse(MyStoryTextComponentEntry.objects.exists())

    def test_skipping_the_page_files_nothing(self):
        ids, _ = self._opened()
        self._send_in(ids[0])
        self.assertFalse(PatientValue.objects.exists())
        self.assertEqual(self._summary() or '', '')

    # -- later visits ------------------------------------------------------
    def test_a_later_visit_shows_it_back_for_one_tap(self):
        self._on_file()
        _, session = self._opened()
        self.assertEqual((session['context']['has_value'], session['context']['value_due']), (True, False))
        self.assertEqual(self._shown(session), ['value_same'])
        same = [f for f in forms.fields(session['form']) if f['key'] == 'value_same'][0]
        self.assertEqual(same['label'], 'You told us what matters most to you is “%s”. Is that still true?'
                         % FAMILY)
        self.assertEqual(same['options'], ['Yes', 'No, it changed'])
        self.assertEqual(self._shown(session, {'value_same': 'No, it changed'}), ['value_same', 'value_pick'])

    def test_still_true_records_the_day_and_writes_nothing_else(self):
        row = self._on_file()
        asked = row.asked_on
        ids, _ = self._opened()
        self._send_in(ids[0], value_same='Yes')
        row.refresh_from_db()
        self.assertEqual((row.text, row.asked_on, row.confirmed_on), (FAMILY, asked, timezone.localdate()))
        self.assertFalse(MyStoryTextComponentEntry.objects.exists())
        self.assertEqual(self._summary() or '', '')

    def test_a_changed_value_replaces_the_line(self):
        self._on_file()
        old_day = timezone.localdate() - datetime.timedelta(days=30)
        UserProfile.objects.filter(user=self.patient).update(
            summary='Retired.\nWhat matters to me (%s): %s\nLikes tea.' % (self._day(old_day), FAMILY))
        ids, _ = self._opened()
        self._send_in(ids[0], value_same='No, it changed', value_pick=HOME)
        row = PatientValue.objects.get(patient=self.patient)
        self.assertEqual((row.text, row.asked_on), (HOME, timezone.localdate()))
        self.assertEqual(self._summary(), 'Retired.\nWhat matters to me (%s): %s\nLikes tea.' % (self._day(), HOME))

    def test_after_a_year_the_full_question_is_asked_again(self):
        self._on_file(days_ago=365)
        _, session = self._opened()
        self.assertTrue(session['context']['value_due'])
        self.assertEqual(self._shown(session), ['value_pick'])
        self._on_file_days(364)
        _, session = self._opened(client_uuid='value-2')
        self.assertFalse(session['context']['value_due'])

    def _on_file_days(self, days_ago):
        day = timezone.localdate() - datetime.timedelta(days=days_ago)
        PatientValue.objects.filter(patient=self.patient).update(asked_on=day, confirmed_on=day)

    def test_it_is_asked_once_a_day(self):
        ids, _ = self._opened()
        self._send_in(ids[0], value_pick=FAMILY)
        _, session = self._opened(client_uuid='value-2')
        self.assertTrue(session['context']['value_today'])
        self.assertEqual(self._shown(session), [])

    # -- who is asked ------------------------------------------------------
    def test_a_patient_under_18_or_with_no_birth_date_is_not_asked(self):
        profile = self.patient.profile
        today = timezone.localdate()
        profile.date_of_birth = timezone.make_aware(datetime.datetime(today.year - 17, 1, 1))
        profile.save()
        ids = self._sent_ids(['checkin'], client_uuid='teen')
        session = self._verify(ids[0], dob='%d-01-01' % (today.year - 17)).json()['session']
        self.assertFalse(session['context']['value_page'])
        self.assertEqual(self._shown(session), [])
        # An answer sent anyway is dropped with the hidden page.
        self._send_in(ids[0], value_pick=FAMILY)
        self.assertFalse(PatientValue.objects.exists())
        profile.date_of_birth = None
        profile.save()
        ids = self._sent_ids(['checkin'], client_uuid='no-dob')
        self.assertFalse(json.loads(CheckInSession.objects.get(pk=ids[0]).kiosk_data)['context']['value_page'])

    @override_settings(CHECK_IN_VALUE_ENABLED=False)
    def test_switched_off_it_is_not_asked_and_nothing_files_itself(self):
        ids, session = self._opened()
        self.assertFalse(session['context']['value_page'])
        self.assertEqual(self._shown(session), [])
        self._send_in(ids[0], value_pick=FAMILY)
        self.assertFalse(PatientValue.objects.exists())

    # -- with a wellness form ----------------------------------------------
    def test_answered_on_check_in_the_wellness_form_does_not_ask_again(self):
        ids, first = self._opened(keys=('checkin', 'physical'))
        self.assertFalse(first['context']['value_today'])
        self._send_in(ids[0], value_pick=FAMILY)
        second = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual((second['id'], second['form']['key']), (ids[1], 'physical'))
        self.assertTrue(second['context']['value_today'])
        self.assertEqual(self._shown(second), [])

    def test_confirmed_on_check_in_the_wellness_form_does_not_ask_again(self):
        self._on_file()
        ids, _ = self._opened(keys=('checkin', 'physical'))
        self._send_in(ids[0], value_same='Yes')
        second = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(self._shown(second), [])

    def test_skipped_on_check_in_the_wellness_form_asks_and_files_the_answer(self):
        ids, _ = self._opened(keys=('checkin', 'physical'))
        self._send_in(ids[0])
        second = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertFalse(second['context']['value_today'])
        self.assertEqual(self._shown(second), ['what_matters', 'matters_most'])
        response = self._submit(ids[1], client_uuid='sub-physical', answers=dict(
            self.PHYSICAL, what_matters='Walking my dog', matters_most=[FAMILY, HOME]))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PatientValue.objects.get(patient=self.patient).text, 'Walking my dog')
        self.assertEqual(self._summary(), 'What matters to me (%s): Walking my dog. Most important to me: %s; %s'
                         % (self._day(), FAMILY, HOME))
        self.assertEqual(sorted(MyStoryTextComponentEntry.objects.filter(patient=self.patient)
                                .values_list('component__name', flat=True)),
                         ['Most important to me', 'What matters most to me'])

    def test_a_wellness_form_sent_alone_after_an_answer_today_does_not_ask(self):
        ids, _ = self._opened()
        self._send_in(ids[0], value_pick=FAMILY)
        _, session = self._opened(keys=('physical',), client_uuid='later')
        self.assertEqual(self._shown(session), [])

    def test_a_wellness_form_with_only_picks_uses_them_as_the_value(self):
        ids, _ = self._opened(keys=('physical',))
        self._submit(ids[0], client_uuid='sub-picks', answers=dict(self.PHYSICAL, matters_most=[HOME]))
        self.assertEqual(PatientValue.objects.get(patient=self.patient).text, HOME)


class CheckInBirthDateOneDayOffTests(_CheckInBase):
    """The retired web form saved some birth dates a day early, so those
    patients typed the right date and were refused. One day either side of
    the chart's date opens the form, and staff are told on review."""

    def _flags(self):
        self._login(self.team_nurse)
        return self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]['flags']

    def test_a_day_either_side_opens_the_form_and_tells_staff(self):
        for n, (typed, words) in enumerate((('1961-04-10', '4/10/1961'), ('1961-04-08', '4/8/1961'))):
            sid = self._sent_session_id()
            with self.assertLogs('smallbrain.checkin', level='INFO') as logged:
                opened = self._verify(sid, typed)
            self.assertEqual(opened.status_code, 200, opened.content)
            self.assertEqual(opened.json()['session']['status'], 'verified')
            # The log says it happened, never the dates.
            row = json.loads([line for line in logged.output if 'checkin_verified' in line][0].split(':', 2)[2])
            self.assertTrue(row['one_day_off'])
            self.assertNotIn('1961', ' '.join(logged.output))
            self.assertEqual(self._submit(sid, client_uuid='sub-day-%d' % n).status_code, 200)
            self.assertIn('Birth date: the patient entered %s and the chart has 4/9/1961, one day apart. '
                          'Ask the patient and correct the chart if it is wrong.' % words, self._flags())
            CheckInSession.objects.filter(pk=sid).update(status='reviewed')

    def test_the_exact_date_leaves_no_note(self):
        sid = self._sent_session_id()
        with self.assertLogs('smallbrain.checkin', level='INFO') as logged:
            self._verify(sid)
        row = json.loads([line for line in logged.output if 'checkin_verified' in line][0].split(':', 2)[2])
        self.assertFalse(row['one_day_off'])
        self._submit(sid)
        self.assertFalse([f for f in self._flags() if f.startswith('Birth date')])

    def test_two_days_off_or_another_month_or_year_is_still_refused(self):
        sid = self._sent_session_id()
        for typed, left in (('1961-04-11', 2), ('1961-05-09', 1)):
            self.assertEqual(self._verify(sid, typed).json(),
                             {'success': False, 'error': 'no_match', 'attempts_left': left})
        self.assertEqual(self._verify(sid, '1962-04-10').json()['error'], 'locked')

    def test_todays_date_is_never_let_in(self):
        """A newborn's chart a day early: today's date still costs nothing
        and opens nothing."""
        profile = self.patient.profile
        yesterday = timezone.localdate() - datetime.timedelta(days=1)
        profile.date_of_birth = timezone.make_aware(datetime.datetime.combine(yesterday, datetime.time.min))
        profile.save()
        sid = self._sent_session_id()
        self.assertEqual(self._verify(sid, timezone.localdate().isoformat()).json(),
                         {'success': False, 'error': 'no_match', 'attempts_left': 3})

    @override_settings(CHECK_IN_DOB_ONE_DAY_OFF=False)
    def test_switched_off_a_day_off_is_refused(self):
        sid = self._sent_session_id()
        self.assertEqual(self._verify(sid, '1961-04-10').json(),
                         {'success': False, 'error': 'no_match', 'attempts_left': 2})
