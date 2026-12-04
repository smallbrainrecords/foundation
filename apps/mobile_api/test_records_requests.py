"""Requests for outside study reports by fax (2026-12-03; emr.records_requests
and the two routes in apps.mobile_api.screening).

Owner decisions this pins: a request only for a test the chart counts with no
report behind it; the nightly job sends only where a place's records number
is known and proven, at most 20 a night; a resend at 14 days and a todo for
the physician's secretaries at 30; a linked report answers the request; the
letter carries the physician's name, never a signature.
"""
import datetime
import io
import json
import re

from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from emr import records_requests
from emr.models import (Document, FaxRecipient, FaxTransmission, InboundFax, PatientController, PhysicianTeam,
                        Problem, ScreeningEvent, ScreeningNote, ScreeningRecordsRequest, TaggedToDoOrder, ToDo,
                        TodoActivity, UserProfile)

from .tests import _FakeRingCentral, _screening_dob

PW = 'top_secret'
FIT_AND_WELL = '102499006'


def pdf_text(data):
    """The text a simple_pdf page draws, one string."""
    parts = re.findall(rb'\(((?:[^()\\]|\\.)*)\) Tj', data)
    return ' '.join(re.sub(rb'\\(.)', rb'\1', p).decode('cp1252') for p in parts)


@override_settings(SCREENING_ENABLED=True, RECORDS_REQUESTS_ENABLED=True,
                   PRACTICE_INFO={'practice_name': 'Ryan Family Practice', 'practice_fax': '(231) 425-4401'})
class RecordsRequestBase(TestCase):

    def setUp(self):
        def user(name, role, first='', last=''):
            person = User.objects.create_user(username=name, password=PW, email='%s@example.com' % name,
                                              first_name=first, last_name=last)
            UserProfile.objects.create(user=person, role=role)
            return person
        self.doctor = user('rr_doc', 'physician', 'James', 'Ryan')
        self.nurse = user('rr_nurse', 'nurse')
        self.secretary = user('rr_sec', 'secretary', 'Sally', 'Desk')
        self.patient = user('rr_pt', 'patient', 'Ann', 'Example')
        self.second = user('rr_pt2', 'patient', 'Bea', 'Other')
        for member in (self.nurse, self.secretary):
            PhysicianTeam.objects.create(physician=self.doctor, member=member)
        for patient in (self.patient, self.second):
            PatientController.objects.create(physician=self.doctor, patient=patient)
        UserProfile.objects.filter(user=self.doctor).update(
            practice_name='Ryan Family Practice', practice_fax='2315388295', practice_phone='2315381111',
            credentials='DO')
        UserProfile.objects.filter(user=self.patient).update(sex='female', date_of_birth=_screening_dob(56))
        UserProfile.objects.filter(user=self.second).update(sex='female', date_of_birth=_screening_dob(60))
        self.fit = Problem.objects.create(patient=self.patient, problem_name='Fit and well', concept_id=FIT_AND_WELL)
        Problem.objects.create(patient=self.second, problem_name='Fit and well', concept_id=FIT_AND_WELL)
        self.trinity = FaxRecipient.objects.create(name='Trinity records', fax_number='12315550100',
                                                   delivered_count=4)
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self.addCleanup(self._remove_stored_faxes)

    def _remove_stored_faxes(self):
        for name in FaxTransmission.objects.exclude(file_path='').values_list('file_path', flat=True):
            if default_storage.exists(name):
                default_storage.delete(name)

    def patient_said(self, patient=None, screening='colon', test_type='colonoscopy', days=400, **extra):
        return ScreeningEvent.objects.create(
            patient=patient or self.patient, screening=screening, test_type=test_type,
            performed_on=timezone.localdate() - datetime.timedelta(days=days),
            reported_range=extra.pop('reported_range', ''), source=extra.pop('source', 'patient'), **extra)

    def send(self, user, method, path, body=None):
        client = Client()
        if user is not None:
            client.force_login(user)
        return client.generic(method, path, json.dumps(body or {}), content_type='application/json')

    def url(self, tail, patient=None):
        return '/api/patient/%d/%s' % ((patient or self.patient).id, tail)

    def screenings(self, user=None, patient=None):
        response = self.send(user or self.nurse, 'GET', self.url('screenings', patient))
        self.assertEqual(response.status_code, 200, response.content)
        return {row['screening']: row for row in response.json()['screenings']}

    def request_report(self, user=None, screening='colon', patient=None, **body):
        body.setdefault('recipient_id', self.trinity.id)
        return self.send(user or self.nurse, 'POST',
                         self.url('screening/%s/records-request' % screening, patient), body)


class RecordsRequestRouteTests(RecordsRequestBase):

    def test_switched_off_the_list_has_no_records_and_requests_are_refused(self):
        self.patient_said()
        with override_settings(RECORDS_REQUESTS_ENABLED=False):
            self.assertIsNone(self.screenings()['colon']['records'])
            refused = self.request_report()
            self.assertEqual((refused.status_code, refused.json()['error']), (503, 'records_requests_disabled'))
        self.assertFalse(ScreeningRecordsRequest.objects.exists())
        self.assertEqual(self.rc.sent, [])

    def test_a_test_the_patient_reported_needs_a_report(self):
        event = self.patient_said()
        records = self.screenings()['colon']['records']
        self.assertTrue(records['needs_report'])
        self.assertEqual(records['event_id'], event.id)
        self.assertIsNone(records['suggested_recipient'])
        self.assertEqual(records['requests'], [])
        self.assertFalse(self.screenings()['breast']['records']['needs_report'])

    def test_a_test_with_its_report_needs_none(self):
        report = Document.objects.create(patient=self.patient, author=self.doctor, document_name='Colonoscopy')
        self.patient_said(document=report, source='report')
        self.assertFalse(self.screenings()['colon']['records']['needs_report'])
        refused = self.request_report()
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'report_on_file'))

    def test_nothing_to_ask_about_is_refused(self):
        refused = self.request_report()
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'no_test'))
        self.assertFalse(ScreeningRecordsRequest.objects.exists())

    def test_staff_send_a_request_and_a_retry_never_faxes_twice(self):
        event = self.patient_said()
        key = '11111111-2222-3333-4444-555555555555'
        response = self.request_report(client_uuid=key)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()['already'])
        self.assertEqual([number for _, number in self.rc.sent], ['12315550100'])
        self.assertEqual(self.rc.filenames, ['records-request.pdf'])
        req = ScreeningRecordsRequest.objects.get()
        self.assertEqual((req.status, req.event_id, req.requested_by_id, req.physician_id, req.sent_count),
                         ('sent', event.id, self.nurse.id, self.doctor.id, 1))
        row = req.transmission
        self.assertEqual((row.sender_id, row.patient_id, row.status, row.todo_ids), (self.nurse.id, self.patient.id,
                                                                                    'queued', '[]'))
        self.assertTrue(row.file_path and default_storage.exists(row.file_path))
        listed = self.screenings()['colon']['records']['requests']
        self.assertEqual([(r['id'], r['status'], r['recipient_name'], r['automatic']) for r in listed],
                         [(req.id, 'sent', 'Trinity records', False)])

        again = self.request_report(client_uuid=key)
        self.assertTrue(again.json()['already'])
        self.assertEqual(len(self.rc.sent), 1)
        self.assertEqual(ScreeningRecordsRequest.objects.count(), 1)

    def test_the_letter_names_the_patient_the_test_and_where_to_send_it(self):
        self.patient_said(reported_range='2 to 3 years ago')
        self.request_report()
        text = pdf_text(self.rc.sent[0][0])
        for words in ('Ryan Family Practice', 'Request for records', 'To: Trinity records', 'Ann Example',
                      'colonoscopy', '2 to 3 years ago', 'with any pathology', '(231) 425-4401',
                      'James Ryan, DO', '164.506(c)', 'no record of this test'):
            self.assertIn(words, text)
        dob = _screening_dob(56).date()
        self.assertIn('%d/%d/%d' % (dob.month, dob.day, dob.year), text)

    def test_a_mammogram_letter_asks_for_no_pathology(self):
        self.patient_said(screening='breast', test_type='mammogram')
        self.assertEqual(self.request_report(screening='breast').status_code, 200)
        text = pdf_text(self.rc.sent[0][0])
        self.assertIn('mammogram', text)
        self.assertNotIn('pathology,', text.replace('with any pathology', 'X'))
        self.assertNotIn('with any pathology', text)

    def test_the_answer_goes_to_the_practices_one_fax_number(self):
        UserProfile.objects.filter(user=self.doctor).update(practice_fax='6165550000')
        self.patient_said()
        self.request_report()
        text = pdf_text(self.rc.sent[0][0])
        self.assertIn('Fax it to (231) 425-4401', text)
        self.assertNotIn('616', text)

    def test_no_practice_fax_refuses_before_anything_is_written(self):
        self.patient_said()
        with override_settings(PRACTICE_INFO={'practice_name': 'Ryan Family Practice'}):
            refused = self.request_report()
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'no_reply_fax'))
        self.assertFalse(ScreeningRecordsRequest.objects.exists())
        self.assertFalse(FaxTransmission.objects.exists())

    def test_the_letter_and_the_forms_share_one_fax_number(self):
        from emr import registration
        self.patient_said()
        with override_settings(PRACTICE_INFO={'practice_name': 'Ryan Family Practice',
                                              'practice_fax': '(616) 555-0199'}):
            self.assertEqual(self.request_report().status_code, 200)
            self.assertEqual(registration.practice_facts()['practice_fax'], '(616) 555-0199')
        self.assertIn('Fax it to (616) 555-0199', pdf_text(self.rc.sent[0][0]))

    def _release(self, **extra):
        from django.core.files.base import ContentFile
        from emr.models import ConsentRecord
        doc = Document(document_name='Get my records from my other doctors form', author=self.nurse,
                       patient=self.patient)
        doc.document.save('signed-release-test.pdf', ContentFile(b'%PDF-1.4 signed release'), save=False)
        doc.save()
        self.addCleanup(lambda: default_storage.delete(doc.document.name))
        now = timezone.now()
        fields = dict(patient=self.patient, kind='records_from_others', form_key='records_from_others',
                      signer_name='Ann Example', signed_at=now - datetime.timedelta(days=3),
                      expires_at=now + datetime.timedelta(days=362), document=doc)
        fields.update(extra)
        return ConsentRecord.objects.create(**fields)

    def test_a_signed_release_goes_with_the_request(self):
        release = self._release()
        self.patient_said()
        self.assertEqual(self.request_report().status_code, 200)
        self.assertEqual(self.rc.attachments[0], [(b'%PDF-1.4 signed release', 'signed-release.pdf')])
        text = pdf_text(self.rc.sent[0][0])
        self.assertIn("signed authorization for us to receive these records follows this page", text)
        self.assertIn('164.506(c)', text)
        self.assertEqual(ScreeningRecordsRequest.objects.get().release, release)
        records = self.screenings()['colon']['records']
        self.assertEqual(records['release']['id'], release.id)
        self.assertTrue(records['requests'][0]['release_attached'])

    def test_a_revoked_or_expired_release_is_never_sent(self):
        now = timezone.now()
        for change in ({'revoked_at': now}, {'expires_at': now - datetime.timedelta(days=1)}):
            ScreeningRecordsRequest.objects.all().delete()
            from emr.models import ConsentRecord
            ConsentRecord.objects.all().delete()
            self._release(**change)
            self.patient_said()
            self.assertEqual(self.request_report().status_code, 200, change)
            self.assertEqual(self.rc.attachments[-1], [], change)
            self.assertNotIn('signed authorization', pdf_text(self.rc.sent[-1][0]))
            self.assertIsNone(ScreeningRecordsRequest.objects.get().release)
            self.assertIsNone(self.screenings()['colon']['records']['release'])

    def test_an_unreadable_release_does_not_stop_the_request(self):
        release = self._release()
        Document.objects.filter(pk=release.document_id).update(document='')
        self.patient_said()
        self.assertEqual(self.request_report().status_code, 200)
        self.assertEqual(self.rc.attachments[0], [])
        self.assertIsNone(ScreeningRecordsRequest.objects.get().release)

    def test_the_same_place_is_not_asked_twice_while_waiting(self):
        self.patient_said()
        self.assertEqual(self.request_report().status_code, 200)
        refused = self.request_report()
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'already_requested'))
        other = FaxRecipient.objects.create(name='Corewell records', fax_number='16165550100', delivered_count=1)
        self.assertEqual(self.request_report(recipient_id=other.id).status_code, 200)
        self.assertEqual(len(self.rc.sent), 2)

    def test_a_refused_fax_fails_and_the_same_request_can_be_sent_again(self):
        self.patient_said()
        key = '21111111-2222-3333-4444-555555555555'
        self.rc.send_error, self.rc.send_status = 'too many', 429
        refused = self.request_report(client_uuid=key)
        self.assertEqual(refused.status_code, 502)
        self.assertEqual((refused.json()['error'], refused.json()['busy']), ('fax_send_failed', True))
        req = ScreeningRecordsRequest.objects.get()
        self.assertEqual(req.status, 'failed')
        self.assertEqual(FaxTransmission.objects.get().file_path, '')
        self.rc.send_error = None
        again = self.request_report(client_uuid=key)
        self.assertEqual(again.status_code, 200, again.content)
        req.refresh_from_db()
        self.assertEqual((req.status, req.sent_count), ('sent', 1))
        self.assertEqual(ScreeningRecordsRequest.objects.count(), 1)

    def test_a_failed_fax_shows_on_the_request(self):
        self.patient_said()
        self.request_report()
        self.rc.status_reading = {'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'NoAnswer',
                                  'page_count': 1}
        listed = self.screenings()['colon']['records']['requests'][0]
        self.assertEqual((listed['status'], listed['fax_status'], listed['error']), ('failed', 'failed', 'NoAnswer'))

    def test_a_delivered_fax_counts_for_the_place_and_the_request_waits(self):
        self.patient_said()
        self.request_report()
        self.rc.status_reading = {'state': 'delivered', 'rc_status': 'Sent', 'error': '', 'page_count': 1}
        listed = self.screenings()['colon']['records']['requests'][0]
        self.assertEqual((listed['status'], listed['fax_status']), ('sent', 'delivered'))
        self.trinity.refresh_from_db()
        self.assertEqual(self.trinity.delivered_count, 5)

    def test_linking_the_report_answers_the_request(self):
        event = self.patient_said()
        self.request_report()
        report = Document.objects.create(patient=self.patient, author=self.doctor, document_name='Colonoscopy')
        linked = self.send(self.nurse, 'POST', self.url('screening-event/%d/document' % event.id),
                           {'document_id': report.id})
        self.assertEqual(linked.status_code, 200, linked.content)
        req = ScreeningRecordsRequest.objects.get()
        self.assertEqual((req.status, req.answered_document_id, req.closed_by_id), ('answered', report.id,
                                                                                   self.nurse.id))
        self.assertFalse(linked.json()['screening']['records']['needs_report'])

    def test_recording_a_report_answers_the_request_too(self):
        self.patient_said()
        self.request_report()
        report = Document.objects.create(patient=self.patient, author=self.doctor, document_name='Colonoscopy')
        recorded = self.send(self.nurse, 'POST', self.url('screening/colon/event'), {
            'test_type': 'colonoscopy', 'performed_on': (timezone.localdate() - datetime.timedelta(days=380)).isoformat(),
            'result': 'normal', 'document_id': report.id})
        self.assertEqual(recorded.status_code, 200, recorded.content)
        self.assertEqual(ScreeningRecordsRequest.objects.get().status, 'answered')

    def test_no_record_closes_the_request_with_a_note(self):
        self.patient_said()
        self.request_report()
        req = ScreeningRecordsRequest.objects.get()
        response = self.send(self.secretary, 'POST', self.url('screening/colon/records-request/no-record'),
                             {'request_id': req.id})
        self.assertEqual(response.status_code, 200, response.content)
        req.refresh_from_db()
        self.assertEqual((req.status, req.closed_by_id), ('no_record', self.secretary.id))
        note = ScreeningNote.objects.get()
        self.assertIn('Trinity records has no record of the colonoscopy', note.text)
        again = self.send(self.secretary, 'POST', self.url('screening/colon/records-request/no-record'),
                          {'request_id': req.id})
        self.assertTrue(again.json()['already'])
        self.assertEqual(ScreeningNote.objects.count(), 1)

    def test_another_charts_request_is_not_found(self):
        self.patient_said(patient=self.second)
        self.request_report(patient=self.second)
        theirs = ScreeningRecordsRequest.objects.get()
        refused = self.send(self.nurse, 'POST', self.url('screening/colon/records-request/no-record'),
                            {'request_id': theirs.id})
        self.assertEqual(refused.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.status, 'sent')

    def test_another_charts_test_is_not_found(self):
        theirs = self.patient_said(patient=self.second)
        self.patient_said()
        refused = self.request_report(event_id=theirs.id)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(self.rc.sent, [])

    def test_a_patient_cannot_ask(self):
        self.patient_said()
        refused = self.request_report(user=self.patient)
        self.assertEqual(refused.status_code, 404)
        self.assertEqual(self.rc.sent, [])

    def test_remember_for_records_the_places_records_desk(self):
        self.patient_said()
        scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199',
                                                 delivered_count=9)
        self.assertEqual(self.request_report(remember_for_id=scheduling.id).status_code, 200)
        scheduling.refresh_from_db()
        self.assertEqual(scheduling.records_recipient_id, self.trinity.id)

    def test_the_directory_entry_says_where_its_records_requests_go(self):
        scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199')

        def patch(body):
            return self.send(self.nurse, 'PATCH', '/api/fax/recipient/%d' % scheduling.id, body)
        answer = patch({'records_recipient_id': self.trinity.id})
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(answer.json()['recipient']['records_recipient_id'], self.trinity.id)
        self.assertEqual(patch({'records_recipient_id': scheduling.id}).json()['recipient']['records_recipient_id'],
                         scheduling.id)
        self.assertIsNone(patch({'records_recipient_id': None}).json()['recipient']['records_recipient_id'])
        bad = patch({'records_recipient_id': 999999})
        self.assertEqual((bad.status_code, bad.json()['error']), (400, 'records_recipient_not_found'))
        listed = self.send(self.nurse, 'GET', '/api/fax/recipients').json()['recipients']
        self.assertIn('records_recipient_id', listed[0])


class RecordsRequestLookupTests(RecordsRequestBase):

    def test_the_place_that_sent_the_last_report_is_asked(self):
        old = Document.objects.create(patient=self.patient, author=self.doctor, document_name='Colonoscopy')
        ScreeningEvent.objects.create(patient=self.patient, screening='colon', test_type='colonoscopy',
                                      performed_on=datetime.date(2012, 5, 1), source='report', document=old)
        InboundFax.objects.create(rc_message_id='m1', received_at=timezone.now(), from_number='+12315550100',
                                  document=old)
        found = records_requests.lookup(self.patient.id, 'colon')
        self.assertEqual((found.recipient.id, found.automatic), (self.trinity.id, True))

    def test_the_records_desk_of_the_place_the_order_went_is_asked(self):
        scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199',
                                                 delivered_count=9)
        order = ToDo.objects.create(patient=self.patient, problem=self.fit, todo='Screening colonoscopy')
        FaxTransmission.objects.create(client_uuid='c1', patient=self.patient, recipient=scheduling,
                                       recipient_name=scheduling.name, fax_number=scheduling.fax_number,
                                       todo_ids=json.dumps([order.id]), status='delivered')
        found = records_requests.lookup(self.patient.id, 'colon')
        self.assertEqual((found.recipient.id, found.automatic), (scheduling.id, False))
        self.assertFalse(records_requests.may_send_automatically(found))
        scheduling.records_recipient = self.trinity
        scheduling.save()
        found = records_requests.lookup(self.patient.id, 'colon')
        self.assertEqual((found.recipient.id, found.automatic), (self.trinity.id, True))
        self.assertIsNone(records_requests.lookup(self.patient.id, 'breast'))

    def test_the_place_the_patient_named_is_asked_first(self):
        scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199',
                                                 records_recipient=self.trinity)
        corewell = FaxRecipient.objects.create(name='Corewell records', fax_number='12315550300',
                                               delivered_count=4)
        order = ToDo.objects.create(patient=self.patient, problem=self.fit, todo='Screening colonoscopy')
        FaxTransmission.objects.create(client_uuid='c9', patient=self.patient, recipient=scheduling,
                                       recipient_name=scheduling.name, fax_number=scheduling.fax_number,
                                       todo_ids=json.dumps([order.id]), status='delivered')
        event = self.patient_said(reported_place='Corewell Health')
        with override_settings(CHECK_IN_PLACE_RECIPIENTS='Corewell Health:%d; Trinity Health:%d'
                               % (corewell.id, self.trinity.id)):
            found = records_requests.lookup(self.patient.id, 'colon', event)
        self.assertEqual((found.recipient.id, found.automatic), (corewell.id, True))
        self.assertEqual(found.why, 'the patient said Corewell Health')

    def test_a_place_that_is_no_directory_entry_is_never_sent_to_by_itself(self):
        scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199',
                                                 records_recipient=self.trinity)
        order = ToDo.objects.create(patient=self.patient, problem=self.fit, todo='Screening colonoscopy')
        FaxTransmission.objects.create(client_uuid='c10', patient=self.patient, recipient=scheduling,
                                       recipient_name=scheduling.name, fax_number=scheduling.fax_number,
                                       todo_ids=json.dumps([order.id]), status='delivered')
        event = self.patient_said(reported_place='Lakeshore Surgery Center')
        found = records_requests.lookup(self.patient.id, 'colon', event)
        self.assertEqual((found.recipient.id, found.automatic), (self.trinity.id, False))
        self.assertIn('the patient said Lakeshore Surgery Center', found.why)
        self.assertFalse(records_requests.may_send_automatically(found))
        # With nothing else to go on, a person picks.
        mammogram = self.patient_said(screening='breast', test_type='mammogram', reported_place='Somewhere')
        self.assertIsNone(records_requests.lookup(self.patient.id, 'breast', mammogram))

    def test_the_place_setting_ignores_what_does_not_read(self):
        with override_settings(CHECK_IN_PLACE_RECIPIENTS=' Corewell  Health :12;bad;Trinity:x;:4; Mercy:7 '):
            self.assertEqual(records_requests.place_entries(), {'corewell health': 12, 'mercy': 7})
        with override_settings(CHECK_IN_PLACE_RECIPIENTS=''):
            self.assertEqual(records_requests.place_entries(), {})

    def test_the_list_shows_where_the_patient_said(self):
        self.patient_said(reported_place='Lakeshore Surgery Center')
        records = self.screenings()['colon']['records']
        self.assertEqual(records['reported_place'], 'Lakeshore Surgery Center')
        self.assertIsNone(records['suggested_recipient'])
        event = self.screenings()['colon']['events'][0]
        self.assertEqual(event['reported_place'], 'Lakeshore Surgery Center')

    def test_the_list_suggests_the_place(self):
        self.patient_said()
        scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199',
                                                 records_recipient=self.trinity)
        order = ToDo.objects.create(patient=self.patient, problem=self.fit, todo='colonoscopy')
        FaxTransmission.objects.create(client_uuid='c2', patient=self.patient, recipient=scheduling,
                                       recipient_name=scheduling.name, fax_number=scheduling.fax_number,
                                       todo_ids=json.dumps([order.id]), status='delivered')
        suggested = self.screenings()['colon']['records']['suggested_recipient']
        self.assertEqual((suggested['id'], suggested['automatic'], suggested['display_number']),
                         (self.trinity.id, True, '231-555-0100'))

    def test_a_document_that_may_be_the_report_is_named(self):
        self.patient_said(days=60)
        maybe = Document.objects.create(patient=self.patient, author=self.doctor, document_name='Colonoscopy')
        Document.objects.create(patient=self.patient, author=self.doctor, document_name='Mammogram Bilateral')
        possible = self.screenings()['colon']['records']['possible_report']
        self.assertEqual(possible, {'document_id': maybe.id, 'document_name': 'Colonoscopy'})


class RecordsRequestJobTests(RecordsRequestBase):
    """The nightly job (`send_records_requests`)."""

    def setUp(self):
        super().setUp()
        self.scheduling = FaxRecipient.objects.create(name='Trinity scheduling', fax_number='12315550199',
                                                      delivered_count=9, records_recipient=self.trinity)

    def ordered_at_trinity(self, patient, title='colonoscopy', n=1):
        problem = Problem.objects.get(patient=patient, concept_id=FIT_AND_WELL)
        order = ToDo.objects.create(patient=patient, problem=problem, todo=title)
        FaxTransmission.objects.create(client_uuid='order-%d-%d' % (patient.id, n), patient=patient,
                                       recipient=self.scheduling, recipient_name=self.scheduling.name,
                                       fax_number=self.scheduling.fax_number, todo_ids=json.dumps([order.id]),
                                       status='delivered')

    def run_job(self, *args):
        out = io.StringIO()
        call_command('send_records_requests', *args, stdout=out)
        return json.loads(out.getvalue().splitlines()[0])

    def test_the_job_asks_where_the_patient_said(self):
        corewell = FaxRecipient.objects.create(name='Corewell records', fax_number='12315550300',
                                               delivered_count=4)
        self.patient_said(reported_place='Corewell Health')
        self.ordered_at_trinity(self.patient)
        with override_settings(CHECK_IN_PLACE_RECIPIENTS='Corewell Health:%d' % corewell.id):
            summary = self.run_job('--apply')
        self.assertEqual(summary['sent'], 1)
        self.assertEqual(ScreeningRecordsRequest.objects.get().recipient_id, corewell.id)

    def test_the_job_leaves_a_place_it_cannot_match_to_a_person(self):
        self.patient_said(reported_place='Lakeshore Surgery Center')
        self.ordered_at_trinity(self.patient)
        summary = self.run_job('--apply')
        self.assertEqual(summary['sent'], 0)
        self.assertEqual(self.rc.sent, [])

    def test_a_dry_run_sends_nothing_and_writes_nothing(self):
        self.patient_said()
        self.ordered_at_trinity(self.patient)
        summary = self.run_job()
        self.assertEqual((summary['would_send'], summary['apply']), (1, False))
        self.assertEqual(self.rc.sent, [])
        self.assertFalse(ScreeningRecordsRequest.objects.exists())

    def test_the_job_asks_once_with_no_sender(self):
        event = self.patient_said()
        self.ordered_at_trinity(self.patient)
        summary = self.run_job('--apply')
        self.assertEqual(summary['sent'], 1)
        req = ScreeningRecordsRequest.objects.get()
        self.assertEqual((req.event_id, req.recipient_id, req.requested_by_id, req.status),
                         (event.id, self.trinity.id, None, 'sent'))
        self.assertIsNone(req.transmission.sender_id)
        self.assertEqual([n for _, n in self.rc.sent], ['12315550100'])
        again = self.run_job('--apply')
        self.assertEqual((again['sent'], again['skipped']['already_asked']), (0, 1))
        self.assertEqual(len(self.rc.sent), 1)

    def test_the_job_skips_what_it_cannot_send_safely(self):
        self.patient_said()                                      # no place known
        self.patient_said(patient=self.second, days=60)
        self.ordered_at_trinity(self.second)
        Document.objects.create(patient=self.second, author=self.doctor, document_name='Colonoscopy')
        summary = self.run_job()
        self.assertEqual(summary['would_send'], 0)
        self.assertEqual((summary['skipped']['no_place'], summary['skipped']['report_on_chart']), (1, 1))

    def test_an_unproven_records_number_is_never_sent_to_automatically(self):
        self.trinity.delivered_count = 0
        self.trinity.save()
        self.patient_said()
        self.ordered_at_trinity(self.patient)
        summary = self.run_job()
        self.assertEqual((summary['would_send'], summary['skipped']['place_not_automatic']), (0, 1))

    def test_the_cap_holds_and_the_patients_word_goes_first(self):
        self.patient_said(source='legacy')
        self.ordered_at_trinity(self.patient)
        theirs = self.patient_said(patient=self.second)
        self.ordered_at_trinity(self.second)
        summary = self.run_job('--apply', '--max', '1')
        self.assertEqual((summary['sent'], summary['waiting_for_cap']), (1, 1))
        self.assertEqual(ScreeningRecordsRequest.objects.get().event_id, theirs.id)

    def test_a_request_that_never_reached_ringcentral_is_tried_again(self):
        self.patient_said()
        self.ordered_at_trinity(self.patient)
        self.rc.send_error, self.rc.send_status = 'too many', 429
        self.assertEqual(self.run_job('--apply')['failed'], 1)
        req = ScreeningRecordsRequest.objects.get()
        self.assertEqual(req.status, 'failed')
        self.rc.send_error = None
        self.assertEqual(self.run_job('--apply')['sent'], 1)
        req.refresh_from_db()
        self.assertEqual((req.status, req.sent_count), ('sent', 1))
        self.assertEqual(ScreeningRecordsRequest.objects.count(), 1)

    def test_a_fax_that_failed_to_deliver_is_not_tried_again(self):
        self.patient_said()
        self.ordered_at_trinity(self.patient)
        self.run_job('--apply')
        req = ScreeningRecordsRequest.objects.get()
        self.rc.status_reading = {'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'NoFaxMachine',
                                  'page_count': None}
        from apps.mobile_api.views import _refresh_fax
        _refresh_fax(req.transmission)
        req.refresh_from_db()
        self.assertEqual(req.status, 'failed')
        summary = self.run_job('--apply')
        self.assertEqual((summary['sent'], summary['skipped']['already_asked']), (0, 1))
        self.assertEqual(len(self.rc.sent), 1)

    def test_apply_is_refused_when_switched_off(self):
        with override_settings(RECORDS_REQUESTS_ENABLED=False):
            with self.assertRaises(CommandError):
                self.run_job('--apply')

    def _sent_days_ago(self, days):
        self.patient_said()
        self.request_report()
        req = ScreeningRecordsRequest.objects.get()
        ScreeningRecordsRequest.objects.filter(id=req.id).update(
            sent_at=timezone.now() - datetime.timedelta(days=days))
        return req

    def test_no_answer_in_14_days_sends_once_more(self):
        req = self._sent_days_ago(15)
        summary = self.run_job('--apply')
        self.assertEqual(summary['follow_ups']['resent'], 1)
        req.refresh_from_db()
        self.assertEqual((req.status, req.sent_count), ('sent', 2))
        self.assertIsNotNone(req.resent_at)
        self.assertEqual(len(self.rc.sent), 2)
        self.assertEqual(self.run_job('--apply')['follow_ups']['resent'], 0)

    def test_a_failed_resend_leaves_the_request_waiting(self):
        req = self._sent_days_ago(15)
        self.run_job('--apply')
        req.refresh_from_db()
        self.rc.status_reading = {'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'LineBusy',
                                  'page_count': None}
        from apps.mobile_api.views import _refresh_fax
        _refresh_fax(req.transmission)
        req.refresh_from_db()
        self.assertEqual((req.status, req.error), ('sent', 'LineBusy'))

    def test_no_answer_in_30_days_asks_the_secretary_to_call(self):
        req = self._sent_days_ago(31)
        summary = self.run_job('--apply')
        self.assertEqual((summary['follow_ups']['no_answer'], summary['follow_ups']['todos']), (1, 1))
        req.refresh_from_db()
        self.assertEqual(req.status, 'no_answer')
        todo = req.follow_up_todo
        self.assertEqual((todo.todo, todo.problem_id), ('Call Trinity records for the colonoscopy report',
                                                        self.fit.id))
        self.assertEqual(list(todo.labels.values_list('name', flat=True)), ['screening'])
        self.assertEqual(list(TaggedToDoOrder.objects.filter(todo=todo).values_list('user_id', flat=True)),
                         [self.secretary.id])
        self.assertTrue(TodoActivity.objects.filter(todo=todo, author=None).exists())

    def test_with_no_secretary_the_physician_is_asked(self):
        PhysicianTeam.objects.filter(member=self.secretary).delete()
        req = self._sent_days_ago(31)
        self.run_job('--apply')
        req.refresh_from_db()
        self.assertEqual(list(TaggedToDoOrder.objects.filter(todo=req.follow_up_todo)
                              .values_list('user_id', flat=True)), [self.doctor.id])
