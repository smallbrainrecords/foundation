"""An emoji typed on the check-in iPad (2026-12-18, session 399).

A patient finished a Yearly physical and the iPad's submit answered 500 about
fifty times; File What's Answered failed the same way. Production's database
connection refuses four-byte characters (MySQL error 1366, emr.storable), and
the filed form's text held the patient's answer as typed. The drafts had
saved all along, because answers are kept as ASCII-escaped JSON, so nothing
failed until the form was filed. The local test database's connection is
three-byte too, so these cases fail against the unfixed code.

Invented people only."""
import json

from emr import check_in_forms as forms
from emr.models import CheckInSession, PatientValue
from emr.storable import REPLACEMENT

from .tests import _HandOffBase

EMOJI = '\U0001F642'


class CheckInFourByteTextTests(_HandOffBase):

    PHYSICAL = {'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
                'gad7_1': 'Not at all', 'gad7_2': 'Not at all'}

    def _opened(self, keys, client_uuid):
        sid = self._sent_ids(list(keys), client_uuid=client_uuid)[0]
        opened = self._verify(sid)
        self.assertEqual(opened.status_code, 200, opened.content)
        return sid

    def test_an_emoji_in_a_typed_answer_still_files_the_form(self):
        sid = self._opened(['physical'], 'fb-1')
        response = self._submit(sid, answers=dict(self.PHYSICAL, health_worry='Nothing really ' + EMOJI),
                                client_uuid='fb-sub-1')
        self.assertEqual(response.status_code, 200, response.content)
        session = CheckInSession.objects.get(pk=sid)
        self.assertEqual(session.status, 'submitted')
        text = session.document.extracted_text
        self.assertIn('Nothing really ' + REPLACEMENT, text)
        self.assertNotIn(EMOJI, text)
        self.assertNotIn(EMOJI, json.loads(session.answers)['health_worry'])

    def test_an_emoji_in_their_own_words_still_files_the_value(self):
        sid = self._opened(['checkin'], 'fb-2')
        response = self._submit(sid, answers=dict(self.GOOD, value_pick='Something else',
                                                  value_other='My grandkids ' + EMOJI),
                                client_uuid='fb-sub-2')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(PatientValue.objects.get(patient=self.patient).text, 'My grandkids ' + REPLACEMENT)

    def test_answers_saved_with_an_emoji_before_the_fix_still_file_unfinished(self):
        # Session 399's 46 answers were saved before this fix: the draft keeps
        # the emoji (escaped in the JSON), and filing reads it back.
        sid = self._opened(['physical'], 'fb-3')
        CheckInSession.objects.filter(pk=sid).update(
            answers=json.dumps(dict(self.PHYSICAL, health_goal='Walk more ' + EMOJI)))
        self._login(self.team_nurse)
        self.assertEqual(self._post('/api/checkin/session/%d/cancel' % sid).status_code, 200)
        response = self._post('/api/checkin/session/%d/file-unfinished' % sid)
        self.assertEqual(response.status_code, 200, response.content)
        text = CheckInSession.objects.get(pk=sid).document.extracted_text
        self.assertIn('Walk more ' + REPLACEMENT, text)
        self.assertNotIn(EMOJI, text)

    def test_a_kept_answer_never_holds_a_four_byte_character(self):
        definition = forms.form('physical')
        kept = forms.clean_answers(definition, dict(self.PHYSICAL, health_goal=EMOJI + ' walk \ud83d',
                                                    health_worry='caf\u00e9 \u2014 \u201cfine\u201d'))
        self.assertEqual(kept['health_goal'], REPLACEMENT + ' walk ' + REPLACEMENT)
        # Accents, dashes and curly quotes are three bytes or fewer: kept as typed.
        self.assertEqual(kept['health_worry'], 'caf\u00e9 \u2014 \u201cfine\u201d')
