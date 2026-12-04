"""Screening history from the check-in iPad (emr.screening_check_in), 2026-11-30.

The questions belong to segment A (the Yearly physical form), so these tests
answer with fixture answers under the keys the module expects.
"""
import datetime
import json

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from emr import screening as rules
from emr import screening_check_in as mapping
from emr.models import CheckInSession, ScreeningEvent, ScreeningNote, UserProfile

ON = datetime.date(2026, 11, 30)

#: What a patient might answer on a Yearly physical (fixture wording; segment
#: A writes the real options, and they are read by their words).
ANSWERS = {
    mapping.COLON_SCREENED: True,
    mapping.COLON_TEST: 'A stool test, such as FIT or Cologuard',
    mapping.COLON_WHEN: '1–3 years ago',
    mapping.MAMMOGRAM_LAST: 'In the past year',
    mapping.CERVIX_LAST: 'More than 5 years ago',
    mapping.HYSTERECTOMY: True,
    mapping.LUNG_CT: True,
    mapping.TOBACCO: 'I used to, but I quit',
    mapping.PACK_YEARS: 25,
    mapping.QUIT_YEAR: 2016,
}


class ReadingTheWordsTests(SimpleTestCase):

    def test_a_time_range_counts_as_its_older_end(self):
        cases = {
            'In the past year': 1, 'Within the past year': 1, 'Less than a year ago': 1,
            '1–2 years ago': 2, '1-3 years ago': 3, '3–5 years ago': 5, '5 to 10 years ago': 10,
            'More than 10 years ago': 10, 'More than 2 years ago': 2, 'In the past 3 years': 3,
            '2 years ago': 2, 'In the last 12 months': 1,
            'Never': mapping.NEVER, 'Not sure': mapping.UNSURE, "I don't know": mapping.UNSURE,
            'Some time': None, None: None, 7: None,
        }
        for text, years in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mapping.time_ago(text), years)

    def test_the_colon_test_by_its_words(self):
        cases = {
            'A colonoscopy': 'colonoscopy',
            'A stool test, such as FIT or Cologuard': 'stool_test',
            'A stool test': 'stool_test',
            'FIT': 'fit', 'A fecal immunochemical test': 'fit',
            'Cologuard': 'stool_dna', 'A stool DNA test': 'stool_dna',
            'A CT colonography': 'ct_colonography', 'A virtual colonoscopy': 'ct_colonography',
            'Flexible sigmoidoscopy': 'flexible_sigmoidoscopy',
            'Not sure': '', 'Something else': '', None: '',
        }
        for text, test_type in cases.items():
            with self.subTest(text=text):
                self.assertEqual(mapping.colon_test_type(text), test_type)
        for test_type in set(cases.values()) - {''}:
            self.assertEqual(rules.TEST_SCREENING[test_type], 'colon')

    def test_the_yearly_physical_s_own_wording(self):
        """The options segment A wrote (feat/yearly-physical, 2026-11-30)."""
        ranges = {'In the past year': 1, '1 to 3 years ago': 3, '3 to 5 years ago': 5, '5 to 10 years ago': 10,
                  'More than 10 years ago': 10, '1 to 2 years ago': 2, 'More than 2 years ago': 2,
                  'In the past 3 years': 3, 'More than 5 years ago': 5,
                  'Never': mapping.NEVER, 'Not sure': mapping.UNSURE}
        for text, years in ranges.items():
            with self.subTest(text=text):
                self.assertEqual(mapping.time_ago(text), years)
        tests = {'Colonoscopy': 'colonoscopy', 'Stool test, such as FIT or Cologuard': 'stool_test',
                 'CT colonography': 'ct_colonography', 'Not sure': ''}
        for text, test_type in tests.items():
            with self.subTest(text=text):
                self.assertEqual(mapping.colon_test_type(text), test_type)

    def test_smoking(self):
        self.assertEqual(mapping.smoking_from_answers(ANSWERS), rules.Smoking('former', 25.0, 2016))
        self.assertEqual(mapping.smoking_from_answers({mapping.TOBACCO: 'Yes, every day'}).status, 'current')
        self.assertEqual(mapping.smoking_from_answers({mapping.TOBACCO: 'Yes, some days'}).status, 'current')
        self.assertEqual(mapping.smoking_from_answers({mapping.TOBACCO: 'I have never used it'}).status, 'never')
        odd = mapping.smoking_from_answers({mapping.PACK_YEARS: True, mapping.QUIT_YEAR: 16})
        self.assertEqual((odd.pack_years, odd.quit_year), (None, None))


class HistoryFromAnswersTests(SimpleTestCase):

    def test_every_answer_becomes_a_dated_test(self):
        events, notes, unread = mapping.history_from_answers(ANSWERS, ON, 'Yearly physical')
        got = {e['screening']: (e['test_type'], e['performed_on'], e['reported_range']) for e in events}
        self.assertEqual(got, {
            'colon': ('stool_test', datetime.date(2023, 11, 30), '1–3 years ago'),
            'breast': ('mammogram', datetime.date(2025, 11, 30), 'In the past year'),
            'cervix': ('', datetime.date(2021, 11, 30), 'More than 5 years ago'),
            'lung': ('ldct', datetime.date(2025, 11, 30), 'in the past year'),
        })
        self.assertEqual(unread, [])
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]['screening'], 'cervix')
        self.assertIn('hysterectomy that removed the cervix', notes[0]['text'])
        self.assertIn('Yearly physical form, 11/30/2026', notes[0]['text'])

    def test_never_not_sure_and_no_answer_record_nothing(self):
        events, notes, unread = mapping.history_from_answers({
            mapping.COLON_SCREENED: False, mapping.COLON_WHEN: '1–3 years ago',
            mapping.MAMMOGRAM_LAST: 'Never', mapping.CERVIX_LAST: 'Not sure',
            mapping.LUNG_CT: False, mapping.HYSTERECTOMY: False}, ON)
        self.assertEqual((events, notes, unread), ([], [], []))
        self.assertEqual(mapping.history_from_answers({}, ON), ([], [], []))

    def test_words_that_cannot_be_read_are_named(self):
        events, _, unread = mapping.history_from_answers({mapping.MAMMOGRAM_LAST: 'A while back'}, ON)
        self.assertEqual((events, unread), ([], [mapping.MAMMOGRAM_LAST]))

    def test_a_test_type_the_patient_was_unsure_of_counts_with_the_shortest_interval(self):
        events, _, _ = mapping.history_from_answers({
            mapping.COLON_SCREENED: True, mapping.COLON_TEST: 'Not sure', mapping.COLON_WHEN: '3–5 years ago'}, ON)
        self.assertEqual(events[0]['test_type'], '')
        self.assertEqual(rules.interval_for('colon', events[0]['test_type']), 1)


class PlaceAndEyeTests(SimpleTestCase):
    """Where a test was done and the diabetic eye exam (SBR1
    PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md step 3)."""

    def test_the_eye_answers_read_as_their_older_end(self):
        from emr.check_in_awv import EYE_LAST_OPTIONS
        self.assertEqual([mapping.time_ago(o) for o in EYE_LAST_OPTIONS],
                         [1, 2, 2, mapping.NEVER, mapping.UNSURE])
        events, _, unread = mapping.history_from_answers(
            {mapping.EYE_LAST: '1 to 2 years ago', mapping.EYE_DOCTOR: ' Dr. Example\nEye Care '}, ON)
        self.assertEqual(unread, [])
        self.assertEqual([(e['screening'], e['test_type'], e['performed_on'], e['place']) for e in events],
                         [('diabetic_eye', 'eye_exam', datetime.date(2024, 11, 30), 'Dr. Example Eye Care')])
        self.assertEqual(mapping.history_from_answers({mapping.EYE_LAST: 'Never'}, ON)[0], [])

    def test_the_place_as_the_patient_said_it(self):
        def place(screening, **answers):
            return mapping.place_from_answers(answers, screening)
        self.assertEqual(place('breast', mammogram_where='Corewell Health'), 'Corewell Health')
        self.assertEqual(place('breast', mammogram_where='Somewhere else', mammogram_where_other='Lakeshore'),
                         'Lakeshore')
        self.assertEqual(place('breast', mammogram_where='Somewhere else'), '')
        self.assertEqual(place('colon', colon_where='Not sure', colon_where_other='ignored'), '')
        self.assertEqual(place('cervix', cervix_where='Here, at this office'), 'Here, at this office')
        self.assertEqual(place('lung', lung_where='Trinity Health'), 'Trinity Health')
        self.assertEqual(place('lung'), '')
        # A stool test has its own question, with Cologuard by mail.
        self.assertEqual(place('colon', stool_where='Cologuard, by mail'), 'Cologuard, by mail')
        self.assertEqual(place('colon', stool_where='Somewhere else', stool_where_other='County lab'), 'County lab')
        self.assertEqual(place('colon', stool_where='Trinity Health'), 'Trinity Health')
        self.assertEqual(place('diabetic_eye', eye_doctor='x' * 200), 'x' * 120)

    def test_every_place_option_on_the_form_reads(self):
        from emr.check_in_forms import fields
        from emr.check_in_physical import PHYSICAL
        by_key = {f['key']: f for f in fields(PHYSICAL)}
        keys = [(screening, key) for screening, keys in mapping.WHERE.items() for key in keys]
        self.assertEqual(len(keys), 5)
        self.assertIn('Cologuard, by mail', by_key['stool_where']['options'])
        self.assertLessEqual(len(by_key['stool_where']['options']), 5)
        for screening, key in keys:
            self.assertIn(key, by_key)
            self.assertIn(key + '_other', by_key)
            for option in by_key[key]['options']:
                said = mapping.place_from_answers({key: option, key + '_other': 'Typed'}, screening)
                if option == 'Not sure':
                    self.assertEqual(said, '')
                elif option == 'Somewhere else':
                    self.assertEqual(said, 'Typed')
                else:
                    self.assertEqual(said, option)

    def test_where_is_asked_by_default_while_the_module_is_on(self):
        with override_settings(SCREENING_ENABLED=True):
            self.assertTrue(mapping.asks_where())
            with override_settings(CHECK_IN_ASK_WHERE=False):
                self.assertFalse(mapping.asks_where())
        with override_settings(SCREENING_ENABLED=False):
            self.assertFalse(mapping.asks_where())

    def test_events_carry_their_place(self):
        events, _, _ = mapping.history_from_answers(dict(ANSWERS, colon_where='Trinity Health',
                                                         lung_where='Corewell Health'), ON)
        places = {e['screening']: e['place'] for e in events}
        self.assertEqual(places, {'colon': 'Trinity Health', 'breast': '', 'cervix': '', 'lung': 'Corewell Health'})


class RecordTests(TestCase):

    def setUp(self):
        self.patient = User.objects.create_user('recorded_pt', 'r@example.com', 'x')
        UserProfile.objects.create(user=self.patient, role='patient', sex='female')
        self.submitted_at = timezone.make_aware(datetime.datetime(2026, 11, 30, 10, 0))

    def session(self, form_key='physical', answers=None, client_uuid='rec-1'):
        return CheckInSession.objects.create(
            patient=self.patient, form_key=form_key, status='submitted', client_uuid=client_uuid,
            submitted_at=self.submitted_at, answers=json.dumps(ANSWERS if answers is None else answers))

    @override_settings(SCREENING_ENABLED=True)
    def test_a_submitted_form_records_patient_reported_tests_once(self):
        session = self.session()
        counts = mapping.record(session)
        self.assertEqual((counts['events'], counts['notes'], counts['already']), (4, 1, 0))
        events = ScreeningEvent.objects.filter(patient=self.patient)
        self.assertEqual(set(events.values_list('source', flat=True)), {'patient'})
        self.assertEqual(set(events.values_list('check_in_session_id', flat=True)), {session.id})
        self.assertEqual(set(events.values_list('result', flat=True)), {'not_stated'})
        colon = events.get(screening='colon')
        self.assertEqual((colon.test_type, colon.performed_on, colon.reported_range, colon.reported_place),
                         ('stool_test', datetime.date(2023, 11, 30), '1–3 years ago', ''))
        note = ScreeningNote.objects.get(patient=self.patient)
        self.assertEqual((note.screening, note.source, note.author_id), ('cervix', 'patient', None))
        again = mapping.record(session)
        self.assertEqual((again['events'], again['notes'], again['already']), (0, 0, 5))
        self.assertEqual(ScreeningEvent.objects.count(), 4)

    def test_nothing_while_the_module_is_off_unless_forced(self):
        session = self.session()
        self.assertEqual(mapping.record(session)['events'], 0)
        self.assertFalse(ScreeningEvent.objects.exists())
        self.assertEqual(mapping.record(session, force=True, dry_run=True)['events'], 4)
        self.assertFalse(ScreeningEvent.objects.exists())
        self.assertEqual(mapping.record(session, force=True)['events'], 4)

    @override_settings(SCREENING_ENABLED=True)
    def test_other_forms_record_nothing(self):
        self.assertEqual(mapping.record(self.session(form_key='checkin'))['events'], 0)
        self.assertEqual(mapping.record(self.session(form_key='awv', client_uuid='rec-2'))['events'], 4)

    def test_smoking_history_takes_each_part_from_the_newest_form_that_has_it(self):
        CheckInSession.objects.create(
            patient=self.patient, form_key='awv', status='reviewed', client_uuid='old',
            submitted_at=self.submitted_at - datetime.timedelta(days=400),
            answers=json.dumps({mapping.TOBACCO: 'Yes, every day', mapping.PACK_YEARS: 22}))
        CheckInSession.objects.create(
            patient=self.patient, form_key='physical', status='submitted', client_uuid='new',
            submitted_at=self.submitted_at, answers=json.dumps({mapping.TOBACCO: 'I used to, but I quit',
                                                                mapping.QUIT_YEAR: 2024}))
        CheckInSession.objects.create(
            patient=self.patient, form_key='physical', status='cancelled', client_uuid='never-sent',
            answers=json.dumps({mapping.TOBACCO: 'I have never used it'}))
        smoking = mapping.smoking_history(self.patient.id)
        self.assertEqual((smoking.status, smoking.pack_years, smoking.quit_year), ('former', 22.0, 2024))
        self.assertEqual(smoking.source, 'Yearly physical form, 11/30/2026')
        self.assertEqual(mapping.smoking_history(999999), rules.Smoking())
