"""
Tests for the mobile_api PATCH endpoints that flow through the macOS
bidirectional sync pipeline. Currently covers mobile_update_encounter:
this endpoint is the source-of-truth gate for Encounter updates that
post-date the initial audio-upload POST (notably transcript and
post-stop note/recorder_status changes).
"""
import datetime
import inspect
import io
import json
import logging
import re
import sys

from django.test import TestCase, TransactionTestCase, Client, override_settings
from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.db.models.fields.files import FieldFile
from unittest import mock
from django.db import transaction
from django.db.utils import IntegrityError

from django.core.files.uploadedfile import SimpleUploadedFile

import copy as copy_module
from emr import check_in_form_help as form_words
from emr import check_in_forms as form_defs
from emr import registration as emr_registration
from emr.tests import icd_fixtures as icd
from emr.tests.icd_fixtures import IcdFixtureMixin
from emr.models import (
    Encounter, EncounterEvent,
    EncounterProblemRecord, EncounterTodoRecord, EncounterObservationValue,
    Problem, ProblemNote, ProblemActivity, ProblemRelationship,
    ToDo, ToDoComment, TaggedToDoOrder, TodoActivity,
    Observation, ObservationComponent, ObservationValue,
    ObservationPinToProblem,
    UserProfile, PatientController, PhysicianTeam,
    PatientImage, Document, DocumentProblem, DocumentTodo,
    PatientMutationStamp, Label,
    ObservationValueAudit,
    EncounterTranscriptTiming,
    TodoSuggestionStat,
    CheckInDevice, CheckInResult, CheckInSession, PortraitHistory,
    TodoProblem,
    ProblemLabel,
    MyStoryTab, MyStoryTextComponent, MyStoryTextComponentEntry,
    ScreeningEvent, ScreeningNote, ScreeningPlan,
)


def _give_chart(physician, *patients):
    """Make `physician` each patient's physician: chart routes answer only
    someone who may open the chart (2026-11-22)."""
    UserProfile.objects.get_or_create(user=physician, defaults={'role': 'physician'})
    for patient in patients:
        UserProfile.objects.get_or_create(user=patient, defaults={'role': 'patient'})
        PatientController.objects.get_or_create(physician=physician, patient=patient)


class MobileUpdateEncounterTests(TestCase):
    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret',
            email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused',
            email='pt_a@example.com',
        )
        self.other_patient = User.objects.create_user(
            username='pt_b', password='unused',
            email='pt_b@example.com',
        )

        self.encounter = Encounter.objects.create(
            physician=self.physician,
            patient=self.patient,
            note='initial',
            recorder_status=0,
        )

        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')
        _give_chart(self.physician, self.patient, self.other_patient)

    # ---- success path ----

    def test_patch_updates_transcript_and_note(self):
        url = f'/api/patient/{self.patient.id}/encounter/{self.encounter.id}'
        body = {
            'note': 'updated note',
            'transcript': 'patient reports feeling better',
            'recorder_status': 2,
        }
        resp = self.client.patch(url, data=json.dumps(body), content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        # Response now also carries the events sync_id → server_id map; with no
        # events sent it's an empty list.
        self.assertEqual(data.get('events'), [])

        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.note, 'updated note')
        self.assertEqual(self.encounter.transcript, 'patient reports feeling better')
        self.assertEqual(self.encounter.recorder_status, 2)

    # ---- partial-update preservation ----

    def test_partial_payload_preserves_omitted_fields(self):
        self.encounter.transcript = 'preserved transcript'
        self.encounter.save()

        url = f'/api/patient/{self.patient.id}/encounter/{self.encounter.id}'
        # Only note is sent — transcript / recorder_status must NOT be nulled.
        resp = self.client.patch(
            url, data=json.dumps({'note': 'note only'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)

        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.note, 'note only')
        self.assertEqual(self.encounter.transcript, 'preserved transcript')
        self.assertEqual(self.encounter.recorder_status, 0)

    # ---- 404 paths ----

    def test_returns_404_for_unknown_encounter(self):
        url = f'/api/patient/{self.patient.id}/encounter/99999'
        resp = self.client.patch(
            url, data=json.dumps({'note': 'x'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)

    def test_returns_404_when_encounter_belongs_to_a_different_patient(self):
        # Encounter ownership is enforced by matching encounter_id + patient_id
        # together: if you request "patient B's encounter A", you get 404 even
        # though the encounter exists.
        url = f'/api/patient/{self.other_patient.id}/encounter/{self.encounter.id}'
        resp = self.client.patch(
            url, data=json.dumps({'note': 'should not write'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)

        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.note, 'initial')

    # ---- auth ----

    def test_unauthenticated_request_redirects_to_login(self):
        self.client.logout()
        url = f'/api/patient/{self.patient.id}/encounter/{self.encounter.id}'
        resp = self.client.patch(
            url, data=json.dumps({'note': 'x'}),
            content_type='application/json',
        )
        # @login_required redirects (302) anonymous requests by default.
        self.assertIn(resp.status_code, (302, 401, 403))

    # ---- method gate ----

    def test_get_returns_405(self):
        url = f'/api/patient/{self.patient.id}/encounter/{self.encounter.id}'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 405)


class MobileEncounterAudioEndOffsetTests(TestCase):
    """`audio_end_offset` — the logical end of a recording whose tail is not
    part of the visit (physician forgot to stop). The audio file is never
    altered; clients clamp playback/transcript/export to this offset, so the
    value is what every other clinician sees of the visit. Hence the one
    author restriction on this endpoint: only the recording physician may
    change it.
    """

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_owner', password='top_secret',
            email='doc_owner@example.com',
        )
        self.colleague = User.objects.create_user(
            username='doc_other', password='top_secret',
            email='doc_other@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_offset', password='unused',
            email='pt_offset@example.com',
        )
        self.encounter = Encounter.objects.create(
            physician=self.physician,
            patient=self.patient,
            note='initial',
            transcript='original transcript',
            recorder_status=2,
        )
        self.url = f'/api/patient/{self.patient.id}/encounter/{self.encounter.id}'
        self.client = Client()
        _give_chart(self.physician, self.patient)
        _give_chart(self.colleague, self.patient)

    def _patch(self, body, as_user='doc_owner'):
        self.client.logout()
        self.client.login(username=as_user, password='top_secret')
        return self.client.patch(
            self.url, data=json.dumps(body), content_type='application/json',
        )

    # ---- owner may set and clear ----

    def test_recording_physician_can_set_the_offset(self):
        resp = self._patch({'audio_end_offset': 1122.5})
        self.assertEqual(resp.status_code, 200)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.audio_end_offset, 1122.5)

    def test_recording_physician_can_clear_the_offset_with_explicit_null(self):
        self.encounter.audio_end_offset = 900.0
        self.encounter.save()
        resp = self._patch({'audio_end_offset': None})
        self.assertEqual(resp.status_code, 200)
        self.encounter.refresh_from_db()
        self.assertIsNone(self.encounter.audio_end_offset)

    def test_omitting_the_key_preserves_an_existing_offset(self):
        # Partial semantics: a push that carries only a transcript must not
        # clear a mark someone set earlier.
        self.encounter.audio_end_offset = 640.0
        self.encounter.save()
        resp = self._patch({'transcript': 'new text'})
        self.assertEqual(resp.status_code, 200)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.audio_end_offset, 640.0)

    # ---- non-owner ----

    def test_colleague_cannot_change_the_offset(self):
        resp = self._patch({'audio_end_offset': 300.0}, as_user='doc_other')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            json.loads(resp.content)['error'], 'audio_end_offset_forbidden',
        )
        self.encounter.refresh_from_db()
        self.assertIsNone(self.encounter.audio_end_offset)

    def test_rejected_offset_change_applies_nothing_else_in_the_body(self):
        # The 403 returns before enc.save(), so a colleague can't get a
        # partial write through by bundling fields with a forbidden offset.
        resp = self._patch(
            {'audio_end_offset': 300.0, 'transcript': 'should not land'},
            as_user='doc_other',
        )
        self.assertEqual(resp.status_code, 403)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.transcript, 'original transcript')

    def test_colleague_echoing_the_same_offset_is_allowed(self):
        # Load-bearing: the gate fires on CHANGE, not on presence. A non-owner
        # legitimately PATCHes this encounter (the transcript backfill runs on
        # whichever Mac asked for it) and may echo the field back unchanged.
        # Failing that would break transcript sharing for every marked visit.
        self.encounter.audio_end_offset = 640.0
        self.encounter.save()
        resp = self._patch(
            {'audio_end_offset': 640.0, 'transcript': 'backfilled by colleague'},
            as_user='doc_other',
        )
        self.assertEqual(resp.status_code, 200)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.audio_end_offset, 640.0)
        self.assertEqual(self.encounter.transcript, 'backfilled by colleague')

    # ---- validation ----

    def test_negative_offset_is_rejected(self):
        resp = self._patch({'audio_end_offset': -1})
        self.assertEqual(resp.status_code, 400)
        self.encounter.refresh_from_db()
        self.assertIsNone(self.encounter.audio_end_offset)

    def test_non_numeric_offset_is_rejected(self):
        resp = self._patch({'audio_end_offset': 'halfway'})
        self.assertEqual(resp.status_code, 400)
        self.encounter.refresh_from_db()
        self.assertIsNone(self.encounter.audio_end_offset)

    def test_zero_is_a_legitimate_offset(self):
        # "the whole recording is tail" — degenerate but valid, and distinct
        # from null. Must not be swallowed by a falsy check.
        resp = self._patch({'audio_end_offset': 0})
        self.assertEqual(resp.status_code, 200)
        self.encounter.refresh_from_db()
        self.assertEqual(self.encounter.audio_end_offset, 0.0)


class MobileCreateEncounterTests(TestCase):
    """Tests for the text-only encounter create endpoint. Used when macOS has
    recording disabled (events-only mode) so the encounter still reaches the
    server and joins the standard update pipeline."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret',
            email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused',
            email='pt_a@example.com',
        )
        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')
        _give_chart(self.physician, self.patient)

    def test_creates_encounter_with_all_fields(self):
        url = f'/api/patient/{self.patient.id}/encounter'
        body = {
            'start_time': '2026-06-04T12:00:00Z',
            'stop_time': '2026-06-04T12:15:00Z',
            'note': 'events only',
            'recorder_status': 2,
        }
        resp = self.client.post(url, data=json.dumps(body), content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertIn('id', data)

        enc = Encounter.objects.get(id=data['id'])
        self.assertEqual(enc.patient_id, self.patient.id)
        self.assertEqual(enc.physician_id, self.physician.id)
        self.assertEqual(enc.note, 'events only')
        self.assertEqual(enc.recorder_status, 2)
        self.assertIsNotNone(enc.stoptime)
        # start_time honored even though the model uses auto_now_add.
        self.assertEqual(enc.starttime.year, 2026)
        self.assertEqual(enc.starttime.hour, 12)

    def test_creates_encounter_with_minimum_payload(self):
        url = f'/api/patient/{self.patient.id}/encounter'
        resp = self.client.post(url, data=json.dumps({}), content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])

        enc = Encounter.objects.get(id=data['id'])
        self.assertEqual(enc.note, '')
        self.assertEqual(enc.recorder_status, 2)
        self.assertIsNone(enc.stoptime)

    def test_returns_404_for_unknown_patient(self):
        url = '/api/patient/99999/encounter'
        resp = self.client.post(url, data=json.dumps({'note': 'x'}), content_type='application/json')
        self.assertEqual(resp.status_code, 404)

    def test_unauthenticated_request_redirects_to_login(self):
        self.client.logout()
        url = f'/api/patient/{self.patient.id}/encounter'
        resp = self.client.post(url, data=json.dumps({'note': 'x'}), content_type='application/json')
        self.assertIn(resp.status_code, (302, 401, 403))

    def test_get_returns_405(self):
        url = f'/api/patient/{self.patient.id}/encounter'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 405)


class MobileEncounterClientUuidIdempotencyTests(TestCase):
    """The client_uuid contract: retrying a POST or PATCH with the same
    client_uuid must NOT create a duplicate row. This is what protects clinical
    data from network-blip retries — the only structural guard between a
    flaky push and silently-doubled encounters in the chart."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret', email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused', email='pt_a@example.com',
        )
        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')
        self.url = f'/api/patient/{self.patient.id}/encounter'
        _give_chart(self.physician, self.patient)

    def test_repeat_create_with_same_client_uuid_returns_same_row(self):
        body = {
            'client_uuid': '11111111-2222-3333-4444-555555555555',
            'note': 'first call',
        }
        first = self.client.post(self.url, data=json.dumps(body),
                                 content_type='application/json')
        self.assertEqual(first.status_code, 200)
        first_id = json.loads(first.content)['id']

        # Same client_uuid, different note — should UPDATE the existing row,
        # not create a new one.
        body['note'] = 'retry'
        second = self.client.post(self.url, data=json.dumps(body),
                                  content_type='application/json')
        self.assertEqual(second.status_code, 200)
        second_id = json.loads(second.content)['id']

        self.assertEqual(first_id, second_id)
        self.assertEqual(Encounter.objects.filter(patient=self.patient).count(), 1)
        enc = Encounter.objects.get(id=first_id)
        self.assertEqual(enc.note, 'retry')

    def test_event_client_uuid_dedup_on_repeat_patch(self):
        # Create the encounter first.
        enc = Encounter.objects.create(
            physician=self.physician, patient=self.patient,
            client_uuid='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
        )
        url = f'/api/patient/{self.patient.id}/encounter/{enc.id}'

        body = {
            'events': [
                {'client_uuid': 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
                 'summary': 'Started', 'offset_string': '00:00', 'is_favorite': False,
                 'datetime': '2026-06-04T20:00:00Z'},
                {'client_uuid': 'cccccccc-cccc-cccc-cccc-cccccccccccc',
                 'summary': 'Reviewed', 'offset_string': '00:30', 'is_favorite': False,
                 'datetime': '2026-06-04T20:00:30Z'},
            ],
        }
        first = self.client.patch(url, data=json.dumps(body),
                                  content_type='application/json')
        self.assertEqual(first.status_code, 200)
        first_events = {m['sync_id']: m['id'] for m in json.loads(first.content)['events']}
        self.assertEqual(len(first_events), 2)
        self.assertEqual(EncounterEvent.objects.filter(encounter=enc).count(), 2)

        # Retry the SAME PATCH — must not create duplicate events; must return
        # the same server IDs keyed by sync_id.
        second = self.client.patch(url, data=json.dumps(body),
                                   content_type='application/json')
        self.assertEqual(second.status_code, 200)
        second_events = {m['sync_id']: m['id'] for m in json.loads(second.content)['events']}
        self.assertEqual(first_events, second_events)
        self.assertEqual(EncounterEvent.objects.filter(encounter=enc).count(), 2)


class MobileEncounterRelationshipsAndEventsTests(TestCase):
    """Covers the new push-side fields: problem_ids, todo_ids,
    observation_value_ids, events. Verifies replace-by-snapshot semantics for
    relationships and defensive partial preservation when keys are absent."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret', email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused', email='pt_a@example.com',
        )
        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')

        self.p1 = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.p2 = Problem.objects.create(patient=self.patient, problem_name='P2')
        self.t1 = ToDo.objects.create(patient=self.patient, todo='T1')

        # subject set: the stale-id filter only accepts values that belong to
        # the encounter's patient (component__observation__subject).
        self.obs = Observation.objects.create(name='Heart rate', code='8867-4', subject=self.patient)
        self.comp = ObservationComponent.objects.create(observation=self.obs, name='HR', component_code='8867-4')
        self.ov1 = ObservationValue.objects.create(component=self.comp, value_quantity='80')

        self.enc = Encounter.objects.create(
            physician=self.physician, patient=self.patient,
            client_uuid='dddddddd-dddd-dddd-dddd-dddddddddddd',
        )
        self.url = f'/api/patient/{self.patient.id}/encounter/{self.enc.id}'
        _give_chart(self.physician, self.patient)

    def test_patch_with_relationships_replaces_links(self):
        body = {
            'problem_ids': [self.p1.id, self.p2.id],
            'todo_ids': [self.t1.id],
            'observation_value_ids': [self.ov1.id],
        }
        resp = self.client.patch(self.url, data=json.dumps(body),
                                 content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EncounterProblemRecord.objects.filter(encounter=self.enc).count(), 2)
        self.assertEqual(EncounterTodoRecord.objects.filter(encounter=self.enc).count(), 1)
        self.assertEqual(EncounterObservationValue.objects.filter(encounter=self.enc).count(), 1)

        # Second PATCH with a shrunken list REPLACES, not appends.
        body2 = {'problem_ids': [self.p1.id]}
        resp2 = self.client.patch(self.url, data=json.dumps(body2),
                                  content_type='application/json')
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(EncounterProblemRecord.objects.filter(encounter=self.enc).count(), 1)
        # Defensive partial: todo_ids was NOT in body2, so existing link stays.
        self.assertEqual(EncounterTodoRecord.objects.filter(encounter=self.enc).count(), 1)
        self.assertEqual(EncounterObservationValue.objects.filter(encounter=self.enc).count(), 1)

    def test_patch_with_empty_relationship_list_clears_links(self):
        EncounterProblemRecord.objects.create(encounter=self.enc, problem=self.p1)
        EncounterProblemRecord.objects.create(encounter=self.enc, problem=self.p2)

        # Empty list (key present) → wipe.
        resp = self.client.patch(self.url, data=json.dumps({'problem_ids': []}),
                                 content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EncounterProblemRecord.objects.filter(encounter=self.enc).count(), 0)

    def test_absent_relationship_key_preserves_existing(self):
        EncounterProblemRecord.objects.create(encounter=self.enc, problem=self.p1)

        # Note-only PATCH — no relationship keys — must NOT wipe the existing
        # problem link. This is the load-bearing safety in the contract.
        resp = self.client.patch(self.url,
                                 data=json.dumps({'note': 'just a note edit'}),
                                 content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EncounterProblemRecord.objects.filter(encounter=self.enc).count(), 1)

    def test_events_response_returns_sync_id_mapping(self):
        body = {
            'events': [
                {'client_uuid': 'eeeeeeee-1111-1111-1111-eeeeeeeeeeee',
                 'summary': 'Started', 'offset_string': '00:00', 'is_favorite': False,
                 'datetime': '2026-06-04T20:00:00Z'},
            ],
        }
        resp = self.client.patch(self.url, data=json.dumps(body),
                                 content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertIn('events', data)
        self.assertEqual(len(data['events']), 1)
        mapping = data['events'][0]
        self.assertEqual(mapping['sync_id'], 'eeeeeeee-1111-1111-1111-eeeeeeeeeeee')
        self.assertTrue(isinstance(mapping['id'], int) and mapping['id'] > 0)

        ev = EncounterEvent.objects.get(id=mapping['id'])
        self.assertEqual(str(ev.client_uuid), 'eeeeeeee-1111-1111-1111-eeeeeeeeeeee')
        self.assertEqual(ev.summary, 'Started')
        self.assertEqual(ev.encounter_id, self.enc.id)

    def test_event_datetime_honors_client_time_not_server_auto_now(self):
        """The EncounterEvent.datetime model field has auto_now_add=True, which
        would stamp server-time on insert and collapse every event in a single
        PATCH batch to near-identical timestamps. The serializer derives
        offset_string from (event.datetime - encounter.starttime), so without
        the explicit override every event in a batch displays the same offset
        on Mac B. This regression test pins down the override."""
        body = {
            'events': [
                {'client_uuid': 'aaaa1111-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                 'summary': 'Started', 'offset_string': '00:00', 'is_favorite': False,
                 'datetime': '2026-06-04T20:00:00Z'},
                {'client_uuid': 'aaaa2222-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                 'summary': 'Reviewed', 'offset_string': '00:03', 'is_favorite': False,
                 'datetime': '2026-06-04T20:00:03Z'},
                {'client_uuid': 'aaaa3333-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
                 'summary': 'Stopped', 'offset_string': '00:18', 'is_favorite': False,
                 'datetime': '2026-06-04T20:00:18Z'},
            ],
        }
        resp = self.client.patch(self.url, data=json.dumps(body),
                                 content_type='application/json')
        self.assertEqual(resp.status_code, 200)

        # Each event's stored datetime must match what the client sent — NOT
        # the moment the row was inserted server-side.
        events = EncounterEvent.objects.filter(encounter=self.enc).order_by('datetime')
        self.assertEqual(events.count(), 3)
        self.assertEqual(events[0].datetime.isoformat()[:19], '2026-06-04T20:00:00')
        self.assertEqual(events[1].datetime.isoformat()[:19], '2026-06-04T20:00:03')
        self.assertEqual(events[2].datetime.isoformat()[:19], '2026-06-04T20:00:18')

    def test_event_without_client_uuid_is_skipped(self):
        body = {
            'events': [
                {'summary': 'No UUID', 'offset_string': '00:00', 'is_favorite': False},
            ],
        }
        resp = self.client.patch(self.url, data=json.dumps(body),
                                 content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        # Skipped, not errored.
        self.assertEqual(json.loads(resp.content)['events'], [])
        self.assertEqual(EncounterEvent.objects.filter(encounter=self.enc).count(), 0)


class MobileEncounterStaleAndCrossPatientLinkTests(TestCase):
    """The PATCH id lists are client snapshots that can be wrong two ways:
    stale (another machine deleted the row between this client's last pull
    and its push — the client has no deletion signal to learn from) and
    cross-patient (pre-2026-08-10 clients linked chart actions taken during
    ANOTHER patient's active encounter). Neither may fail the request or be
    persisted: one stale ObservationValue id used to 500 the whole PATCH via
    the FK IntegrityError, discarding the transcript and the entire event
    timeline riding the same body (encounter 21526)."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret', email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused', email='pt_a@example.com',
        )
        self.other_patient = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')

        self.own_problem = Problem.objects.create(patient=self.patient, problem_name='Own')
        self.own_todo = ToDo.objects.create(patient=self.patient, todo='Own todo')
        self.own_obs = Observation.objects.create(
            name='blood pressure', code='85354-9', subject=self.patient)
        self.own_comp = ObservationComponent.objects.create(
            observation=self.own_obs, name='systolic', component_code='8480-6')
        self.own_value = ObservationValue.objects.create(
            component=self.own_comp, value_quantity='120')

        self.enc = Encounter.objects.create(
            physician=self.physician, patient=self.patient,
            client_uuid='ffffffff-1111-2222-3333-ffffffffffff',
        )
        self.url = f'/api/patient/{self.patient.id}/encounter/{self.enc.id}'
        _give_chart(self.physician, self.patient, self.other_patient)

    def _patch(self, body):
        return self.client.patch(self.url, data=json.dumps(body),
                                 content_type='application/json')

    def test_stale_observation_value_id_dropped_transcript_and_events_survive(self):
        # The encounter-21526 shape: one live value, one deleted elsewhere.
        deleted_value = ObservationValue.objects.create(
            component=self.own_comp, value_quantity='999')
        deleted_id = deleted_value.id
        deleted_value.delete()

        resp = self._patch({
            'transcript': 'the visit transcript',
            'observation_value_ids': [self.own_value.id, deleted_id],
            'events': [
                {'client_uuid': 'ffffffff-aaaa-aaaa-aaaa-000000000001',
                 'summary': 'Encounter started', 'offset_string': '00:00',
                 'is_favorite': False, 'datetime': '2026-08-10T20:52:08Z'},
            ],
        })
        self.assertEqual(resp.status_code, 200)

        linked = list(EncounterObservationValue.objects.filter(
            encounter=self.enc).values_list('observation_value_id', flat=True))
        self.assertEqual(linked, [self.own_value.id])
        self.enc.refresh_from_db()
        self.assertEqual(self.enc.transcript, 'the visit transcript')
        self.assertEqual(EncounterEvent.objects.filter(encounter=self.enc).count(), 1)

    def test_cross_patient_ids_are_dropped_own_ids_kept(self):
        other_problem = Problem.objects.create(
            patient=self.other_patient, problem_name='Not mine')
        other_todo = ToDo.objects.create(
            patient=self.other_patient, todo='Not my todo')
        other_obs = Observation.objects.create(
            name='weight', code='29463-7', subject=self.other_patient)
        other_comp = ObservationComponent.objects.create(
            observation=other_obs, name='weight', component_code='29463-7')
        other_value = ObservationValue.objects.create(
            component=other_comp, value_quantity='188')

        resp = self._patch({
            'problem_ids': [self.own_problem.id, other_problem.id],
            'todo_ids': [self.own_todo.id, other_todo.id],
            'observation_value_ids': [self.own_value.id, other_value.id],
        })
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(
            list(EncounterProblemRecord.objects.filter(encounter=self.enc)
                 .values_list('problem_id', flat=True)),
            [self.own_problem.id])
        self.assertEqual(
            list(EncounterTodoRecord.objects.filter(encounter=self.enc)
                 .values_list('todo_id', flat=True)),
            [self.own_todo.id])
        self.assertEqual(
            list(EncounterObservationValue.objects.filter(encounter=self.enc)
                 .values_list('observation_value_id', flat=True)),
            [self.own_value.id])

    def test_all_invalid_ids_still_replace_by_snapshot(self):
        # Pre-existing link + a body of nothing-but-garbage: replace semantics
        # hold (key present -> old rows cleared), garbage just contributes
        # zero new rows.
        EncounterProblemRecord.objects.create(encounter=self.enc, problem=self.own_problem)
        resp = self._patch({'problem_ids': [999999]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            EncounterProblemRecord.objects.filter(encounter=self.enc).count(), 0)

    def test_subjectless_observation_value_is_dropped(self):
        # Legacy rows can have Observation.subject NULL; their patient can't
        # be verified, so they never attach to an encounter.
        orphan_obs = Observation.objects.create(name='legacy', code='0000-0')
        orphan_comp = ObservationComponent.objects.create(
            observation=orphan_obs, name='legacy', component_code='0000-0')
        orphan_value = ObservationValue.objects.create(
            component=orphan_comp, value_quantity='1')

        resp = self._patch({'observation_value_ids': [orphan_value.id]})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            EncounterObservationValue.objects.filter(encounter=self.enc).count(), 0)


class MobileDeleteProblemRelationshipTests(TestCase):
    """DELETE for ProblemRelationship (2026-08-30).

    Before this endpoint existed a client could only CREATE relationships, so
    a removal in the app was local-only and `upsert_relationship` re-created
    the row on the next pull. These tests pin the two properties the macOS
    manage sheet relies on: the delete really removes the row, and it cannot
    reach across charts.
    """

    def setUp(self):
        self.physician = User.objects.create_user(
            username='rel_doc', password='top_secret', email='rel_doc@example.com')
        self.patient = User.objects.create_user(
            username='rel_pt', password='unused', email='rel_pt@example.com')
        self.other_patient = User.objects.create_user(
            username='rel_pt2', password='unused', email='rel_pt2@example.com')

        self.source = Problem.objects.create(
            patient=self.patient, problem_name='Source problem',
            is_active=True, is_controlled=False)
        self.target = Problem.objects.create(
            patient=self.patient, problem_name='Target problem',
            is_active=True, is_controlled=False)
        self.rel = ProblemRelationship.objects.create(
            source=self.source, target=self.target)

        self.client = Client()
        self.client.login(username='rel_doc', password='top_secret')
        _give_chart(self.physician, self.patient, self.other_patient)

    def _url(self, patient_id=None, relationship_id=None):
        pid = patient_id if patient_id is not None else self.patient.id
        rid = relationship_id if relationship_id is not None else self.rel.id
        return f'/api/patient/{pid}/problem/relationship/{rid}'

    def test_delete_removes_the_row(self):
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])
        self.assertFalse(ProblemRelationship.objects.filter(id=self.rel.id).exists())

    def test_delete_on_missing_row_is_success(self):
        """Idempotent retry: a client whose first response was lost must be
        able to send the DELETE again without seeing a failure."""
        # Capture the id first — Django clears `pk` on the instance after
        # delete(), which would otherwise build a URL that fails to resolve
        # and 404 for the wrong reason.
        rel_id = self.rel.id
        self.rel.delete()
        resp = self.client.delete(self._url(relationship_id=rel_id))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])

    def test_delete_cannot_reach_another_chart(self):
        """The row id is guessable, so patient scoping is the access control."""
        resp = self.client.delete(self._url(patient_id=self.other_patient.id))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            ProblemRelationship.objects.filter(id=self.rel.id).exists(),
            'relationship on another chart must survive',
        )

    def test_delete_emits_no_activity_row(self):
        """Relationship audit rows are written locally by the client; a server
        row here would double them up."""
        before = ProblemActivity.objects.filter(problem=self.source).count()
        self.client.delete(self._url())
        after = ProblemActivity.objects.filter(problem=self.source).count()
        self.assertEqual(after, before)

    def test_non_delete_method_rejected(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 405)

    def test_delete_bumps_the_patient_mutation_stamp(self):
        """Without the stamp the other machine's /changed poll never fires and
        the removal sits invisible until a manual refresh."""
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists(),
            'DELETE must touch the patient mutation stamp',
        )


class MobileUpdateProblemNoteTests(TestCase):
    """PATCH/DELETE for ProblemNote — covers the Bug-B-style server-authoritative
    audit emit and the client-treats-404-as-success delete contract that the
    macOS soft-delete sync depends on for idempotent retry."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret',
            email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused',
            email='pt_a@example.com',
        )
        self.problem = Problem.objects.create(
            patient=self.patient,
            problem_name='Test problem',
            is_active=True,
            is_controlled=False,
        )
        self.note = ProblemNote.objects.create(
            problem=self.problem,
            author=self.physician,
            note='Initial note',
            note_type='wiki',
        )
        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')
        _give_chart(self.physician, self.patient)

    def _url(self, note_id=None):
        nid = note_id if note_id is not None else self.note.id
        return f'/api/patient/{self.patient.id}/problem/{self.problem.id}/note/{nid}'

    # ---- PATCH ----

    def test_patch_updates_content_and_type(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'note': 'Updated content', 'note_type': 'history'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])
        self.note.refresh_from_db()
        self.assertEqual(self.note.note, 'Updated content')
        self.assertEqual(self.note.note_type, 'history')

    def test_patch_partial_payload_preserves_omitted_field(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'note': 'Only content changed'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.note.refresh_from_db()
        self.assertEqual(self.note.note, 'Only content changed')
        self.assertEqual(self.note.note_type, 'wiki')  # unchanged

    def test_patch_emits_note_edited_activity(self):
        before = ProblemActivity.objects.filter(problem=self.problem).count()
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'note': 'Updated content'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem=self.problem).count()
        self.assertEqual(after, before + 1)
        activity = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Edited wiki note', activity.activity)
        self.assertIn('Updated content', activity.activity)
        self.assertEqual(activity.author_id, self.physician.id)

    def test_patch_rejects_empty_content(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'note': '   '}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.note.refresh_from_db()
        self.assertEqual(self.note.note, 'Initial note')

    def test_patch_requires_at_least_one_field(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_unauthorized_patient_id_404(self):
        # Wrong patient_id in the URL chain — auth join must reject.
        other = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        url = f'/api/patient/{other.id}/problem/{self.problem.id}/note/{self.note.id}'
        resp = self.client.patch(
            url,
            data=json.dumps({'note': 'should fail'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)
        self.note.refresh_from_db()
        self.assertEqual(self.note.note, 'Initial note')

    def test_patch_truncates_long_content_in_audit(self):
        long_content = 'A' * 500
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'note': long_content}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        activity = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        # Truncated to 200 chars + ellipsis. 201 A's in a row would mean we
        # exceeded the cap, so assert that's NOT present.
        self.assertIn('A' * 200 + '...', activity.activity)
        self.assertNotIn('A' * 201, activity.activity)

    def test_patch_accepts_note_type_only_change(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'note_type': 'history'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.note.refresh_from_db()
        self.assertEqual(self.note.note_type, 'history')
        self.assertEqual(self.note.note, 'Initial note')

    # ---- DELETE ----

    def test_delete_removes_note_and_emits_activity(self):
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])
        self.assertFalse(ProblemNote.objects.filter(id=self.note.id).exists())
        activity = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Deleted wiki note', activity.activity)
        self.assertIn('Initial note', activity.activity)
        self.assertEqual(activity.author_id, self.physician.id)

    def test_delete_already_gone_is_success_for_retry_idempotency(self):
        # First delete — succeeds normally.
        self.client.delete(self._url())
        # Second delete — note already gone. Must return 200 success so the
        # macOS client's retry-on-lost-response path doesn't strand a soft-
        # deleted row in the queue forever.
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])

    def test_delete_wrong_patient_chain_is_idempotent_noop(self):
        other = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        _give_chart(self.physician, other)  # the join under test, not the gate
        url = f'/api/patient/{other.id}/problem/{self.problem.id}/note/{self.note.id}'
        # DELETE on a wrong patient URL collapses into the same "DoesNotExist
        # under this join" code path as a genuinely-gone note. We return 200
        # success (info-hiding from probe attempts) and the note must NOT be
        # deleted. A legitimate client never constructs this URL — the remoteID
        # was nested under the correct patient/problem in the pull response.
        resp = self.client.delete(url)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(ProblemNote.objects.filter(id=self.note.id).exists())

    def test_method_not_allowed_returns_405(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 405)


# ============================================================================
# PR-3: Observation parent (note), ObservationValue, ObservationPin
# ============================================================================


class _ObservationTestBase(TestCase):
    """Shared seed: one physician, one patient, one observation with a
    single component + initial value, no pins. Subclasses can attach pins
    via `pin_to(problem)` to exercise the fan-out audit path."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_a', password='top_secret', email='doc_a@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_a', password='unused', email='pt_a@example.com',
        )
        self.observation = Observation.objects.create(
            name='Heart Rate', subject=self.patient,
        )
        self.component = ObservationComponent.objects.create(
            name='HR', observation=self.observation,
        )
        self.value = ObservationValue.objects.create(
            component=self.component, value_quantity=72, value_unit='bpm',
            author=self.physician,
        )
        self.client = Client()
        self.client.login(username='doc_a', password='top_secret')
        _give_chart(self.physician, self.patient)

    def pin_to(self, problem):
        return ObservationPinToProblem.objects.create(
            observation=self.observation, problem=problem, author=self.physician,
        )


class MobileUpdateObservationTests(_ObservationTestBase):
    """PATCH parent observation comments ("note") field — repurposes the
    dormant `comments` column rather than adding a new field."""

    def _url(self, obs_id=None):
        oid = obs_id if obs_id is not None else self.observation.id
        return f'/api/patient/{self.patient.id}/observation/{oid}'

    def test_patch_sets_comments_field(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'comments': 'Left arm, sitting'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.observation.refresh_from_db()
        self.assertEqual(self.observation.comments, 'Left arm, sitting')

    def test_patch_empty_string_clears_to_null(self):
        # Setting "" stores as null so a re-pull doesn't echo back a phantom
        # empty-string the preserveLocal guard would treat as a server edit.
        self.observation.comments = 'old note'
        self.observation.save()
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'comments': ''}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.observation.refresh_from_db()
        self.assertIsNone(self.observation.comments)

    def test_patch_explicit_null_clears(self):
        self.observation.comments = 'old note'
        self.observation.save()
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'comments': None}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.observation.refresh_from_db()
        self.assertIsNone(self.observation.comments)

    def test_patch_missing_field_400(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_wrong_patient_404(self):
        other = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        url = f'/api/patient/{other.id}/observation/{self.observation.id}'
        resp = self.client.patch(
            url, data=json.dumps({'comments': 'x'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)

    def test_patch_audit_fans_out_to_every_pinned_problem(self):
        problem_a = Problem.objects.create(patient=self.patient, problem_name='Hypertension')
        problem_b = Problem.objects.create(patient=self.patient, problem_name='Atrial fibrillation')
        self.pin_to(problem_a)
        self.pin_to(problem_b)

        before_a = ProblemActivity.objects.filter(problem=problem_a).count()
        before_b = ProblemActivity.objects.filter(problem=problem_b).count()

        resp = self.client.patch(
            self._url(),
            data=json.dumps({'comments': 'Pulse check sitting'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)

        # One audit row on each pinned problem.
        self.assertEqual(
            ProblemActivity.objects.filter(problem=problem_a).count(), before_a + 1
        )
        self.assertEqual(
            ProblemActivity.objects.filter(problem=problem_b).count(), before_b + 1
        )
        latest_a = ProblemActivity.objects.filter(problem=problem_a).order_by('-id').first()
        self.assertIn('Edited note', latest_a.activity)
        self.assertIn('Pulse check sitting', latest_a.activity)

    def test_patch_audit_unpinned_observation_uses_null_problem(self):
        # No pins. The legal trail goes to ProblemActivity(problem=None).
        before = ProblemActivity.objects.filter(problem__isnull=True).count()
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'comments': 'No-pin note'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem__isnull=True).count()
        self.assertEqual(after, before + 1)
        latest = (
            ProblemActivity.objects.filter(problem__isnull=True)
            .order_by('-id').first()
        )
        self.assertIn('No-pin note', latest.activity)

    def test_patch_audit_truncated_to_200_chars(self):
        problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.pin_to(problem)
        long = 'X' * 500
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'comments': long}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        latest = ProblemActivity.objects.filter(problem=problem).order_by('-id').first()
        self.assertIn('X' * 200 + '...', latest.activity)
        self.assertNotIn('X' * 201, latest.activity)


class MobileUpdateObservationValueTests(_ObservationTestBase):
    """PATCH + DELETE for an individual ObservationValue row."""

    def _url(self, vid=None):
        vid = vid if vid is not None else self.value.id
        return f'/api/patient/{self.patient.id}/observation/value/{vid}'

    def test_patch_updates_quantity(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'value_quantity': 88}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.value.refresh_from_db()
        self.assertEqual(float(self.value.value_quantity), 88.0)

    def test_patch_missing_field_400(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_quantity_null_400(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'value_quantity': None}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_audit_fans_out_to_pins(self):
        p1 = Problem.objects.create(patient=self.patient, problem_name='P1')
        p2 = Problem.objects.create(patient=self.patient, problem_name='P2')
        self.pin_to(p1)
        self.pin_to(p2)
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'value_quantity': 99}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        latest_p1 = ProblemActivity.objects.filter(problem=p1).order_by('-id').first()
        latest_p2 = ProblemActivity.objects.filter(problem=p2).order_by('-id').first()
        self.assertIn('Edited Heart Rate reading', latest_p1.activity)
        self.assertIn('Edited Heart Rate reading', latest_p2.activity)

    def test_delete_removes_row_and_emits_audit(self):
        problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.pin_to(problem)
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ObservationValue.objects.filter(id=self.value.id).exists())
        latest = ProblemActivity.objects.filter(problem=problem).order_by('-id').first()
        self.assertIn('Deleted Heart Rate reading', latest.activity)

    def test_delete_already_gone_idempotent_success(self):
        # First delete actually removes the row.
        self.client.delete(self._url())
        # Second delete returns 200 success — matches the ProblemNote contract
        # from PR-1 so the macOS soft-delete queue can retry safely.
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)

    def test_patch_wrong_patient_404(self):
        other = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        url = f'/api/patient/{other.id}/observation/value/{self.value.id}'
        resp = self.client.patch(
            url, data=json.dumps({'value_quantity': 10}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)


class MobileObservationValueAuditRowTests(_ObservationTestBase):
    """The durable record of an edit or delete: ObservationValueAudit, written
    inside the endpoint's transaction (2026-09-17). The ProblemActivity
    fan-out is unchanged and still covered above."""

    def _url(self):
        return f'/api/patient/{self.patient.id}/observation/value/{self.value.id}'

    def test_delete_writes_audit_row_with_snapshots(self):
        vid = self.value.id
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ObservationValue.objects.filter(id=vid).exists())

        row = ObservationValueAudit.objects.get(value_id_snapshot=vid)
        self.assertEqual(row.action, ObservationValueAudit.ACTION_DELETED)
        self.assertEqual(row.patient_id, self.patient.id)
        self.assertEqual(row.observation_id_snapshot, self.observation.id)
        self.assertEqual(row.observation_name, 'Heart Rate')
        self.assertEqual(row.component_id_snapshot, self.component.id)
        self.assertEqual(float(row.old_quantity), 72.0)
        self.assertEqual(row.old_unit, 'bpm')
        self.assertIsNone(row.new_quantity)
        self.assertEqual(row.original_author_id, self.physician.id)
        self.assertEqual(row.original_author_name, 'doc_a')
        self.assertEqual(row.actor_id, self.physician.id)

    def test_patch_writes_audit_row_with_old_and_new(self):
        resp = self.client.patch(
            self._url(),
            data=json.dumps({'value_quantity': 88, 'value_unit': 'bpm'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        row = ObservationValueAudit.objects.get(value_id_snapshot=self.value.id)
        self.assertEqual(row.action, ObservationValueAudit.ACTION_EDITED)
        self.assertEqual(float(row.old_quantity), 72.0)
        self.assertEqual(float(row.new_quantity), 88.0)
        self.assertEqual(row.new_unit, 'bpm')
        # The reading still exists — an edit is not a delete.
        self.assertTrue(ObservationValue.objects.filter(id=self.value.id).exists())

    def test_rejected_patch_writes_no_audit_row(self):
        resp = self.client.patch(
            self._url(), data=json.dumps({}), content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(ObservationValueAudit.objects.exists())

    def test_delete_already_gone_writes_no_second_row(self):
        self.client.delete(self._url())
        self.client.delete(self._url())
        self.assertEqual(ObservationValueAudit.objects.count(), 1)

    def test_failed_audit_write_rolls_the_delete_back(self):
        """A delete without its audit row must not commit — the row is written
        inside @transaction.atomic, so an audit failure takes the delete with
        it rather than leaving a silent gap in the trail."""
        from unittest import mock
        vid = self.value.id
        self.client.raise_request_exception = False
        with mock.patch(
            'apps.mobile_api.views._observation_value_audit_row',
            side_effect=RuntimeError('audit store down'),
        ):
            resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 500)
        self.assertTrue(
            ObservationValue.objects.filter(id=vid).exists(),
            'the delete must roll back when its audit row cannot be written')
        self.assertFalse(ObservationValueAudit.objects.exists())

    def test_patient_full_lists_deleted_value_ids_under_the_observations_gate(self):
        # The base fixture gives the physician this chart (`_give_chart`).
        vid = self.value.id
        # Before any delete: key present, empty — "prune nothing".
        resp = self.client.get(f'/api/patient/{self.patient.id}/full')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['deleted_observation_value_ids'], [])

        self.client.delete(self._url())

        resp = self.client.get(f'/api/patient/{self.patient.id}/full')
        self.assertEqual(resp.json()['deleted_observation_value_ids'], [vid])
        # A section pull that excludes observations sends the key empty, never
        # a list the client could mistake for authority over its store.
        resp = self.client.get(f'/api/patient/{self.patient.id}/full?sections=problems')
        self.assertEqual(resp.json()['deleted_observation_value_ids'], [])
        resp = self.client.get(f'/api/patient/{self.patient.id}/full?sections=observations')
        self.assertEqual(resp.json()['deleted_observation_value_ids'], [vid])


class MobileObservationPinTests(_ObservationTestBase):
    """POST/DELETE on the URL-coordinate pin endpoint:
    /api/patient/<pid>/observation/<obs_id>/pin/<problem_id>"""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(
            patient=self.patient, problem_name='Hypertension',
        )

    def _url(self, obs_id=None, prob_id=None):
        oid = obs_id if obs_id is not None else self.observation.id
        pid = prob_id if prob_id is not None else self.problem.id
        return f'/api/patient/{self.patient.id}/observation/{oid}/pin/{pid}'

    def test_post_creates_pin_and_emits_audit(self):
        resp = self.client.post(self._url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertTrue(data['created'])
        self.assertTrue(
            ObservationPinToProblem.objects.filter(
                observation=self.observation, problem=self.problem,
            ).exists()
        )
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Pinned Heart Rate', latest.activity)

    def test_post_idempotent_does_not_double_pin_or_double_audit(self):
        # First POST creates.
        self.client.post(self._url())
        audit_count_after_first = ProblemActivity.objects.filter(problem=self.problem).count()
        # Second POST is a no-op — no duplicate pin row, no duplicate audit row.
        resp = self.client.post(self._url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertFalse(data['created'])
        self.assertEqual(
            ObservationPinToProblem.objects.filter(
                observation=self.observation, problem=self.problem,
            ).count(),
            1,
        )
        self.assertEqual(
            ProblemActivity.objects.filter(problem=self.problem).count(),
            audit_count_after_first,
        )

    def test_delete_removes_pin_and_emits_audit(self):
        pin = self.pin_to(self.problem)
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(ObservationPinToProblem.objects.filter(id=pin.id).exists())
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Unpinned Heart Rate', latest.activity)

    def test_delete_already_gone_idempotent_success_no_audit(self):
        # No pin exists. DELETE should still 200 success but not emit a
        # phantom "Unpinned" audit row.
        before = ProblemActivity.objects.filter(problem=self.problem).count()
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem=self.problem).count()
        self.assertEqual(after, before)

    def test_post_wrong_patient_observation_404(self):
        other = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        url = f'/api/patient/{other.id}/observation/{self.observation.id}/pin/{self.problem.id}'
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 404)

    def test_post_wrong_patient_problem_404(self):
        other_pt = User.objects.create_user(
            username='pt_b', password='unused', email='pt_b@example.com',
        )
        other_problem = Problem.objects.create(patient=other_pt, problem_name='Other')
        url = f'/api/patient/{self.patient.id}/observation/{self.observation.id}/pin/{other_problem.id}'
        resp = self.client.post(url)
        self.assertEqual(resp.status_code, 404)


# ============================================================================
# PR-2: PHI-safe media proxies + ProblemImage upload/delete
# ============================================================================
#
# These tests cover three things in one go:
# 1. The new `_assert_patient_access` helper, exercised through every proxy.
# 2. RBAC regression on the previously-IDOR-vulnerable audio + document
#    proxies (`mobile_encounter_audio`, `mobile_document_file`).
# 3. The new image upload/delete endpoints + UUID-keyed GCS path.
#
# The patient/staff/team graph is the same across all classes — extracted to
# `_RBACTestBase` so each scenario set isn't reseeding it from scratch.


class _RBACTestBase(TestCase):
    """Seeds a role-typed user graph covering every branch of
    `_assert_patient_access`. Subclasses pick which requester to log in as."""

    def setUp(self):
        # The patient that test resources will belong to.
        self.patient = User.objects.create_user(
            username='pt_a', password='x', email='a@x.com',
        )
        UserProfile.objects.create(user=self.patient, role='patient')

        # Physician with a PatientController on `patient` -> has access.
        self.attending = User.objects.create_user(
            username='doc_a', password='top_secret', email='doc_a@x.com',
        )
        UserProfile.objects.create(user=self.attending, role='physician')
        PatientController.objects.create(
            patient=self.patient, physician=self.attending,
        )

        # Physician with no PatientController -> denied.
        self.stranger_doc = User.objects.create_user(
            username='doc_b', password='top_secret', email='doc_b@x.com',
        )
        UserProfile.objects.create(user=self.stranger_doc, role='physician')

        # Nurse on the attending's PhysicianTeam -> access via team traversal.
        self.team_nurse = User.objects.create_user(
            username='nurse_a', password='top_secret', email='n@x.com',
        )
        UserProfile.objects.create(user=self.team_nurse, role='nurse')
        PhysicianTeam.objects.create(
            physician=self.attending, member=self.team_nurse,
        )

        # Nurse on a different physician's team -> denied.
        self.stranger_nurse = User.objects.create_user(
            username='nurse_b', password='top_secret', email='n2@x.com',
        )
        UserProfile.objects.create(user=self.stranger_nurse, role='nurse')
        PhysicianTeam.objects.create(
            physician=self.stranger_doc, member=self.stranger_nurse,
        )

        # Other patient -> denied access to our test patient's resources.
        self.other_patient = User.objects.create_user(
            username='pt_b', password='top_secret', email='b@x.com',
        )
        UserProfile.objects.create(user=self.other_patient, role='patient')

        # Admin -> access.
        self.admin_user = User.objects.create_user(
            username='admin_a', password='top_secret', email='adm@x.com',
        )
        UserProfile.objects.create(user=self.admin_user, role='admin')

        # User with no UserProfile row -> denied (helper's AttributeError /
        # DoesNotExist branch).
        self.no_profile = User.objects.create_user(
            username='no_profile', password='top_secret', email='np@x.com',
        )

        self.client = Client()

    def _login(self, user, password='top_secret'):
        # Only `self.patient` is seeded with 'x'; every other user in this
        # base — `other_patient` included — uses 'top_secret'.
        return self.client.login(
            username=user.username,
            password='x' if user == self.patient else password,
        )


class MobileObservationValueAuditEndpointTests(_RBACTestBase):
    """GET /api/patient/<pid>/observation-audit — gated like the media
    proxies (404 for a patient the caller can't see), keyed by LOINC code or
    observation id, newest first."""

    def setUp(self):
        super().setUp()
        self.observation = Observation.objects.create(
            name='Weight', code='3141-9', subject=self.patient,
        )
        self.component = ObservationComponent.objects.create(
            name='Weight', observation=self.observation,
        )
        self.value = ObservationValue.objects.create(
            component=self.component, value_quantity=180, value_unit='lb',
            author=self.attending,
        )
        self.value_id = self.value.id
        # The attending edits, then deletes, the reading.
        self._login(self.attending)
        self.client.patch(
            f'/api/patient/{self.patient.id}/observation/value/{self.value_id}',
            data=json.dumps({'value_quantity': 178}),
            content_type='application/json',
        )
        self.client.delete(
            f'/api/patient/{self.patient.id}/observation/value/{self.value_id}')
        self.client.logout()

    def _get(self, query='code=3141-9', patient=None):
        pid = (patient or self.patient).id
        return self.client.get(f'/api/patient/{pid}/observation-audit?{query}')

    def test_attending_sees_edit_then_delete_newest_first(self):
        self._login(self.attending)
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        entries = resp.json()['entries']
        self.assertEqual([e['action'] for e in entries], ['deleted', 'edited'])
        deleted, edited = entries
        self.assertEqual(deleted['value_id'], self.value_id)
        self.assertEqual(deleted['old_quantity'], '178.0000')
        self.assertIsNone(deleted['new_quantity'])
        self.assertEqual(edited['old_quantity'], '180.0000')
        self.assertEqual(edited['new_quantity'], '178.0000')
        self.assertEqual(deleted['observation_name'], 'Weight')
        self.assertEqual(deleted['original_author_name'], 'doc_a')
        self.assertEqual(deleted['actor_name'], 'doc_a')
        self.assertTrue(deleted['created_on'].endswith('Z'))

    def test_observation_id_filter_matches_code_filter(self):
        self._login(self.attending)
        by_code = self._get('code=3141-9').json()['entries']
        by_id = self._get(f'observation_id={self.observation.id}').json()['entries']
        self.assertEqual([e['id'] for e in by_code], [e['id'] for e in by_id])
        self.assertEqual(self._get('code=8867-4').json()['entries'], [])

    def test_team_nurse_admin_and_patient_self_allowed(self):
        for user in (self.team_nurse, self.admin_user, self.patient):
            self.client.logout()
            self.assertTrue(self._login(user))
            self.assertEqual(self._get().status_code, 200, user.username)

    def test_outsiders_get_404_not_403(self):
        for user in (self.stranger_doc, self.stranger_nurse, self.other_patient, self.no_profile):
            self.client.logout()
            self.assertTrue(self._login(user))
            resp = self._get()
            self.assertEqual(resp.status_code, 404, user.username)
            self.assertNotIn('entries', resp.json())

    def test_missing_selector_400_and_bad_observation_id_400(self):
        self._login(self.attending)
        self.assertEqual(self._get('').status_code, 400)
        self.assertEqual(self._get('observation_id=abc').status_code, 400)

    def test_post_405(self):
        self._login(self.attending)
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/observation-audit?code=3141-9')
        self.assertEqual(resp.status_code, 405)


class MobileEncounterAudioProxyRBACTests(_RBACTestBase):
    """Regression coverage on the previously-IDOR `mobile_encounter_audio`.
    Before PR-2 (2026-06-08) any authenticated user could fetch any
    encounter's audio. Now `_assert_patient_access` gates every fetch."""

    def setUp(self):
        super().setUp()
        self.encounter = Encounter.objects.create(
            physician=self.attending,
            patient=self.patient,
            audio=SimpleUploadedFile('clip.m4a', b'fake-audio', content_type='audio/mp4'),
        )
        self.url = f'/api/media/encounter/{self.encounter.id}/audio'

    def test_attending_physician_can_fetch_audio(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_team_nurse_can_fetch_audio(self):
        self.assertTrue(self._login(self.team_nurse))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_patient_self_can_fetch_audio(self):
        self.assertTrue(self._login(self.patient))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_admin_can_fetch_audio(self):
        self.assertTrue(self._login(self.admin_user))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

    def test_stranger_team_nurse_404(self):
        self.assertTrue(self._login(self.stranger_nurse))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

    def test_other_patient_404(self):
        self.assertTrue(self._login(self.other_patient))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

    def test_no_profile_user_404(self):
        self.assertTrue(self._login(self.no_profile))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)


class MobileDocumentFileProxyRBACTests(_RBACTestBase):
    """Regression coverage on `mobile_document_file` — same RBAC trap as
    audio, plus the orphan-deny policy (patient=None -> 404, no exceptions
    even for the document author)."""

    def setUp(self):
        super().setUp()
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('chart.pdf', b'fake-pdf', content_type='application/pdf'),
            document_name='chart.pdf',
            author=self.attending,
            patient=self.patient,
        )
        self.url = f'/api/media/document/{self.doc.id}/file'

    def test_attending_can_fetch_document(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

    def test_orphaned_document_404_even_for_author(self):
        # Orphan policy: if patient is None, NO ONE can fetch the binary —
        # not even the original uploading author. Fail-closed PHI hygiene.
        orphan = Document.objects.create(
            document=SimpleUploadedFile('orphan.pdf', b'fake', content_type='application/pdf'),
            document_name='orphan.pdf',
            author=self.attending,
            patient=None,
        )
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(f'/api/media/document/{orphan.id}/file')
        self.assertEqual(resp.status_code, 404)


class MobileImageFileProxyRBACTests(_RBACTestBase):
    """New image proxy. Gated by `_assert_patient_access` from day one."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='Lesion')
        self.image = PatientImage.objects.create(
            patient=self.patient,
            problem=self.problem,
            image=SimpleUploadedFile('photo.jpg', b'fake-jpeg', content_type='image/jpeg'),
            file_name='photo.jpg',
            author=self.attending,
        )
        self.url = f'/api/media/image/{self.image.id}'

    def test_attending_can_fetch_image(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

    def test_other_patient_404(self):
        self.assertTrue(self._login(self.other_patient))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)

    def test_nonexistent_image_404(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/media/image/999999')
        self.assertEqual(resp.status_code, 404)


class MobileUploadProblemImageTests(_RBACTestBase):
    """POST multipart -> PatientImage row + GCS object. Idempotent via
    `client_uuid`. PHI-gated by `_assert_patient_access`."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='Lesion')
        self.url = f'/api/patient/{self.patient.id}/problem/{self.problem.id}/image'
        self.client_uuid = '11111111-1111-1111-1111-111111111111'

    def _multipart_body(self, **overrides):
        body = {
            'file': SimpleUploadedFile('shot.jpg', b'fake-jpeg', content_type='image/jpeg'),
            'client_uuid': self.client_uuid,
            'file_name': 'shot.jpg',
            'caption': 'left arm bruise',
            'image_width': '1024',
            'image_height': '768',
        }
        body.update(overrides)
        return body

    def test_post_creates_image_and_emits_audit(self):
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem=self.problem).count()

        resp = self.client.post(self.url, data=self._multipart_body())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertTrue(data['created'])

        img = PatientImage.objects.get(id=data['id'])
        self.assertEqual(img.caption, 'left arm bruise')
        self.assertEqual(img.file_name, 'shot.jpg')
        self.assertEqual(img.image_width, 1024)
        self.assertEqual(img.image_height, 768)
        self.assertEqual(img.author_id, self.attending.id)
        self.assertEqual(img.problem_id, self.problem.id)
        # Audit emitted on the problem.
        self.assertEqual(
            ProblemActivity.objects.filter(problem=self.problem).count(),
            before + 1,
        )
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Added image', latest.activity)

    def test_post_uses_uuid_keyed_gcs_path(self):
        # PR-2 acceptance gate: GCS object path must NOT include patient or
        # problem IDs — those are PHI and would leak to raw infra logs.
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self.url, data=self._multipart_body())
        self.assertEqual(resp.status_code, 200)
        img = PatientImage.objects.get(id=json.loads(resp.content)['id'])
        # set_problem_image_path returns "images/<uuid>.jpg" — verify both
        # halves. Deflaked 2026-07-17: the old assertNotIn(<numeric id>)
        # checks failed whenever the RANDOM uuid's hex happened to contain
        # the id's digits (observed: id 72 inside "…c330d872…"). The actual
        # contract is that the stem IS a uuid, which implies no raw ids.
        from uuid import UUID as _UUID
        self.assertTrue(img.image.name.startswith('images/'))
        stem = img.image.name.rsplit('/', 1)[-1].rsplit('.', 1)[0]
        _UUID(stem)  # raises ValueError (test error) if not uuid-keyed

    def test_post_idempotent_same_client_uuid(self):
        # Second POST with the same client_uuid returns the existing row id
        # and `created=False` — no duplicate PatientImage, no duplicate audit.
        self.assertTrue(self._login(self.attending))
        resp1 = self.client.post(self.url, data=self._multipart_body())
        first_id = json.loads(resp1.content)['id']

        audit_after_first = ProblemActivity.objects.filter(problem=self.problem).count()

        resp2 = self.client.post(self.url, data=self._multipart_body())
        self.assertEqual(resp2.status_code, 200)
        data2 = json.loads(resp2.content)
        self.assertEqual(data2['id'], first_id)
        self.assertFalse(data2['created'])
        self.assertEqual(
            PatientImage.objects.filter(problem=self.problem).count(), 1
        )
        self.assertEqual(
            ProblemActivity.objects.filter(problem=self.problem).count(),
            audit_after_first,
        )

    def test_post_missing_file_400(self):
        self.assertTrue(self._login(self.attending))
        body = self._multipart_body()
        body.pop('file')
        resp = self.client.post(self.url, data=body)
        self.assertEqual(resp.status_code, 400)

    def test_post_missing_client_uuid_400(self):
        self.assertTrue(self._login(self.attending))
        body = self._multipart_body()
        body.pop('client_uuid')
        resp = self.client.post(self.url, data=body)
        self.assertEqual(resp.status_code, 400)

    def test_post_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.post(self.url, data=self._multipart_body())
        self.assertEqual(resp.status_code, 404)
        # No row leaked across the access gate.
        self.assertFalse(PatientImage.objects.filter(client_uuid=self.client_uuid).exists())

    def test_post_team_nurse_can_upload(self):
        self.assertTrue(self._login(self.team_nurse))
        resp = self.client.post(self.url, data=self._multipart_body())
        self.assertEqual(resp.status_code, 200)


class MobileDeleteProblemImageTests(_RBACTestBase):
    """DELETE -> removes the row + GCS object + emits audit. Idempotent."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='Lesion')
        self.image = PatientImage.objects.create(
            patient=self.patient,
            problem=self.problem,
            image=SimpleUploadedFile('shot.jpg', b'fake-jpeg', content_type='image/jpeg'),
            file_name='shot.jpg',
            author=self.attending,
        )
        self.url = f'/api/patient/{self.patient.id}/image/{self.image.id}'

    def test_delete_removes_row_and_emits_audit(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(PatientImage.objects.filter(id=self.image.id).exists())
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Removed image', latest.activity)
        self.assertIn('shot.jpg', latest.activity)

    def test_delete_already_gone_idempotent_success(self):
        self.assertTrue(self._login(self.attending))
        # First delete actually removes.
        self.client.delete(self.url)
        # Second delete -> 200 success because the soft-delete queue retry
        # contract requires it.
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)

    def test_delete_stranger_physician_404_image_preserved(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 404)
        # Critical: image row MUST NOT be deleted by an unauthorized DELETE.
        self.assertTrue(PatientImage.objects.filter(id=self.image.id).exists())

    def test_delete_wrong_patient_in_url_404(self):
        self.assertTrue(self._login(self.attending))
        # Attending has access to self.patient but the URL points the image
        # at the other patient — the (image_id, patient_id) join fails.
        # Idempotent-success path returns 200 because DoesNotExist on the
        # joined query collapses into "already gone" — matches the
        # contract used elsewhere. The image must NOT actually be deleted.
        # Set up the other-patient PatientController so the access gate
        # passes; the join itself is what saves us.
        PatientController.objects.create(
            patient=self.other_patient, physician=self.attending,
        )
        url = f'/api/patient/{self.other_patient.id}/image/{self.image.id}'
        resp = self.client.delete(url)
        self.assertEqual(resp.status_code, 200)
        # Image still exists under the correct patient.
        self.assertTrue(PatientImage.objects.filter(id=self.image.id).exists())


# ============================================================================
# PR-4: Document upload idempotency + delete + link CRUD
# ============================================================================


class MobileUploadDocumentPR4Tests(_RBACTestBase):
    """`mobile_upload_document` PR-4 upgrades: client_uuid required,
    get_or_create idempotency, UUID-keyed GCS path, audit emit, RBAC."""

    def setUp(self):
        super().setUp()
        self.url = f'/api/patient/{self.patient.id}/document/upload'
        self.client_uuid = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'

    def _body(self, **overrides):
        body = {
            'file': SimpleUploadedFile('chart.pdf', b'fake-pdf', content_type='application/pdf'),
            'client_uuid': self.client_uuid,
            'document_name': 'chart.pdf',
        }
        body.update(overrides)
        return body

    def test_upload_creates_document_and_emits_audit(self):
        self.assertTrue(self._login(self.attending))
        # At upload time, doc has no links → audit lands on problem=None.
        before = ProblemActivity.objects.filter(problem__isnull=True).count()
        resp = self.client.post(self.url, data=self._body())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertTrue(data['created'])
        doc = Document.objects.get(id=data['id'])
        self.assertEqual(doc.document_name, 'chart.pdf')
        self.assertEqual(doc.patient_id, self.patient.id)
        after = ProblemActivity.objects.filter(problem__isnull=True).count()
        self.assertEqual(after, before + 1)
        latest = (
            ProblemActivity.objects.filter(problem__isnull=True)
            .order_by('-id').first()
        )
        self.assertIn('Added document', latest.activity)
        self.assertIn('chart.pdf', latest.activity)

    def test_upload_uses_uuid_keyed_gcs_path(self):
        # PR-4 acceptance gate: GCS object path must NOT include the patient
        # id or the user-supplied filename.
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self.url, data=self._body())
        self.assertEqual(resp.status_code, 200)
        doc = Document.objects.get(id=json.loads(resp.content)['id'])
        self.assertTrue(doc.document.name.startswith('documents/'))
        self.assertTrue(doc.document.name.endswith('.pdf'))
        self.assertNotIn(str(self.patient.id), doc.document.name)
        self.assertNotIn('chart', doc.document.name)

    def test_upload_idempotent_same_client_uuid(self):
        self.assertTrue(self._login(self.attending))
        resp1 = self.client.post(self.url, data=self._body())
        first_id = json.loads(resp1.content)['id']
        audit_after_first = ProblemActivity.objects.filter(problem__isnull=True).count()
        resp2 = self.client.post(self.url, data=self._body())
        self.assertEqual(resp2.status_code, 200)
        data2 = json.loads(resp2.content)
        self.assertEqual(data2['id'], first_id)
        self.assertFalse(data2['created'])
        self.assertEqual(Document.objects.filter(client_uuid=self.client_uuid).count(), 1)
        # No duplicate audit row on retry.
        self.assertEqual(
            ProblemActivity.objects.filter(problem__isnull=True).count(),
            audit_after_first,
        )

    def test_upload_missing_client_uuid_400(self):
        self.assertTrue(self._login(self.attending))
        body = self._body()
        body.pop('client_uuid')
        resp = self.client.post(self.url, data=body)
        self.assertEqual(resp.status_code, 400)

    def test_upload_missing_file_400(self):
        self.assertTrue(self._login(self.attending))
        body = self._body()
        body.pop('file')
        resp = self.client.post(self.url, data=body)
        self.assertEqual(resp.status_code, 400)

    def test_upload_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.post(self.url, data=self._body())
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(Document.objects.filter(client_uuid=self.client_uuid).exists())


class MobileDeleteDocumentTests(_RBACTestBase):
    """DELETE -> removes Document + GCS object + cascades to link tables.
    Audit fans out across whatever problems the doc was linked to at
    delete-time; orphans land on problem=None."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('chart.pdf', b'fake-pdf', content_type='application/pdf'),
            document_name='chart.pdf',
            author=self.attending,
            patient=self.patient,
        )
        self.url = f'/api/patient/{self.patient.id}/document/{self.doc.id}'

    def test_delete_removes_doc_and_fans_out_audit_to_linked_problem(self):
        DocumentProblem.objects.create(document=self.doc, problem=self.problem, author=self.attending)
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem=self.problem).count()
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        # Off the chart, link and all; the row is held for Undo Delete.
        self.assertFalse(Document.objects.filter(id=self.doc.id, patient__isnull=False).exists())
        self.assertFalse(DocumentProblem.objects.filter(document_id=self.doc.id).exists())
        after = ProblemActivity.objects.filter(problem=self.problem).count()
        self.assertEqual(after, before + 1)
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Removed document', latest.activity)
        self.assertIn('chart.pdf', latest.activity)

    def test_delete_orphan_document_audits_to_problem_None(self):
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem__isnull=True).count()
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem__isnull=True).count()
        self.assertEqual(after, before + 1)

    def test_delete_already_gone_idempotent_success(self):
        self.assertTrue(self._login(self.attending))
        self.client.delete(self.url)
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])

    def test_delete_stranger_physician_404_doc_preserved(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(Document.objects.filter(id=self.doc.id).exists())


class MobileRenameDocumentTests(_RBACTestBase):
    """PATCH {document_name} on the same URL as DELETE (2026-07-02).
    Closes the iOS local-only rename gap. Same-name PATCH is a no-op
    success with no audit row — stale dirty flags re-pushing an
    unchanged name must not spam the timeline."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('chart.pdf', b'fake-pdf', content_type='application/pdf'),
            document_name='chart.pdf',
            author=self.attending,
            patient=self.patient,
        )
        self.url = f'/api/patient/{self.patient.id}/document/{self.doc.id}'

    def _patch(self, payload):
        return self.client.patch(self.url, json.dumps(payload), content_type='application/json')

    def test_rename_updates_name_and_fans_out_audit_to_linked_problem(self):
        DocumentProblem.objects.create(document=self.doc, problem=self.problem, author=self.attending)
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem=self.problem).count()
        resp = self._patch({'document_name': 'Cardiology Consult'})
        self.assertEqual(resp.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'Cardiology Consult')
        after = ProblemActivity.objects.filter(problem=self.problem).count()
        self.assertEqual(after, before + 1)
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Renamed document', latest.activity)
        self.assertIn('chart.pdf', latest.activity)
        self.assertIn('Cardiology Consult', latest.activity)

    def test_rename_orphan_document_audits_to_problem_None(self):
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem__isnull=True).count()
        resp = self._patch({'document_name': 'Renamed Orphan'})
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem__isnull=True).count()
        self.assertEqual(after, before + 1)

    def test_same_name_noop_success_no_audit(self):
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.count()
        resp = self._patch({'document_name': 'chart.pdf'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])
        self.assertEqual(ProblemActivity.objects.count(), before)

    def test_empty_name_400(self):
        self.assertTrue(self._login(self.attending))
        resp = self._patch({'document_name': '   '})
        self.assertEqual(resp.status_code, 400)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'chart.pdf')

    def test_rename_missing_document_404(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.patch(
            f'/api/patient/{self.patient.id}/document/999999',
            json.dumps({'document_name': 'X'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 404)

    def test_rename_stranger_physician_404_name_preserved(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self._patch({'document_name': 'Hijacked'})
        self.assertEqual(resp.status_code, 404)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'chart.pdf')


class MobileRegisterTests(_RBACTestBase):
    """POST /api/register/ — staff-session-only user creation (2026-07-02).
    No unauthenticated self-registration; staff create non-admin roles;
    admin creates admin. Wire fields are snake_case (macOS APIClient
    .convertToSnakeCase)."""

    URL = '/api/register/'

    def _register(self, payload):
        return self.client.post(self.URL, json.dumps(payload), content_type='application/json')

    def test_unauthenticated_401(self):
        resp = self._register({'username': 'new_pt', 'password': 'pw', 'role': 'patient'})
        self.assertEqual(resp.status_code, 401)
        self.assertFalse(User.objects.filter(username='new_pt').exists())

    def test_patient_caller_403(self):
        self.assertTrue(self._login(self.patient))
        resp = self._register({'username': 'new_pt', 'password': 'pw', 'role': 'patient'})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(User.objects.filter(username='new_pt').exists())

    def test_no_profile_caller_403(self):
        self.assertTrue(self._login(self.no_profile))
        resp = self._register({'username': 'new_pt', 'password': 'pw', 'role': 'patient'})
        self.assertEqual(resp.status_code, 403)

    def test_physician_creates_patient_with_snake_case_names(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({
            'username': 'new_pt', 'password': 'pw123', 'email': 'np@y.com',
            'first_name': 'Nora', 'last_name': 'Price', 'role': 'patient',
        })
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)
        self.assertTrue(body['success'])
        user = User.objects.get(username='new_pt')
        self.assertEqual(body['id'], user.id)
        self.assertEqual(user.first_name, 'Nora')
        self.assertEqual(user.last_name, 'Price')
        self.assertEqual(user.profile.role, 'patient')
        # Password was hashed via set_password, not stored raw.
        self.assertTrue(user.check_password('pw123'))

    def test_physician_creates_nurse_success(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({'username': 'new_rn', 'password': 'pw', 'role': 'nurse'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(User.objects.get(username='new_rn').profile.role, 'nurse')

    def test_physician_cannot_create_admin_403(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({'username': 'new_adm', 'password': 'pw', 'role': 'admin'})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(User.objects.filter(username='new_adm').exists())

    def test_admin_creates_admin_success(self):
        self.assertTrue(self._login(self.admin_user))
        resp = self._register({'username': 'new_adm', 'password': 'pw', 'role': 'admin'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(User.objects.get(username='new_adm').profile.role, 'admin')

    def test_duplicate_username_409(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({'username': self.patient.username, 'password': 'pw'})
        self.assertEqual(resp.status_code, 409)

    def test_duplicate_email_409(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({'username': 'new_pt', 'password': 'pw', 'email': self.patient.email})
        self.assertEqual(resp.status_code, 409)

    def test_missing_password_400(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({'username': 'new_pt'})
        self.assertEqual(resp.status_code, 400)

    def test_invalid_role_400(self):
        self.assertTrue(self._login(self.attending))
        resp = self._register({'username': 'new_pt', 'password': 'pw', 'role': 'superuser'})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(User.objects.filter(username='new_pt').exists())


class MobileUpdateUserStaffNameTests(_RBACTestBase):
    """PATCH /api/user/<id>/update/ — staff patient-name correction path
    (2026-07-03). Staff with clinical access to a patient may edit the
    patient's first_name/last_name and NOTHING else; self/admin keep the
    full field set."""

    def _patch(self, target, payload):
        return self.client.patch(
            f'/api/user/{target.id}/update/',
            json.dumps(payload),
            content_type='application/json',
        )

    def test_attending_edits_patient_name(self):
        self.assertTrue(self._login(self.attending))
        resp = self._patch(self.patient, {'first_name': 'Corrected', 'last_name': 'Name'})
        self.assertEqual(resp.status_code, 200)
        self.patient.refresh_from_db()
        self.assertEqual(self.patient.first_name, 'Corrected')
        self.assertEqual(self.patient.last_name, 'Name')

    def test_team_nurse_edits_patient_name(self):
        self.assertTrue(self._login(self.team_nurse))
        resp = self._patch(self.patient, {'first_name': 'ViaTeam'})
        self.assertEqual(resp.status_code, 200)
        self.patient.refresh_from_db()
        self.assertEqual(self.patient.first_name, 'ViaTeam')

    def test_stranger_doc_403(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self._patch(self.patient, {'first_name': 'Hijack'})
        self.assertEqual(resp.status_code, 403)
        self.patient.refresh_from_db()
        self.assertNotEqual(self.patient.first_name, 'Hijack')

    def test_stranger_nurse_403(self):
        self.assertTrue(self._login(self.stranger_nurse))
        resp = self._patch(self.patient, {'first_name': 'Hijack'})
        self.assertEqual(resp.status_code, 403)

    def test_staff_cannot_edit_other_fields_403(self):
        # Demographics policy 2026-07-09: email/DOB/sex/phone are now staff-
        # editable, so the boundary field is `summary`. The load-bearing
        # property this test keeps: ONE disallowed key rejects the WHOLE
        # body — the allowed fields in the same request must not apply.
        self.assertTrue(self._login(self.attending))
        resp = self._patch(self.patient, {'first_name': 'X', 'summary': 'evil'})
        self.assertEqual(resp.status_code, 403)
        self.patient.refresh_from_db()
        self.assertNotEqual(self.patient.first_name, 'X')

    def test_staff_cannot_edit_staff_target_403(self):
        # Target is a nurse, not a patient — the staff path must refuse
        # even though the caller is a physician.
        self.assertTrue(self._login(self.attending))
        resp = self._patch(self.team_nurse, {'first_name': 'Renamed'})
        self.assertEqual(resp.status_code, 403)

    def test_patient_cannot_edit_other_patient_403(self):
        self.assertTrue(self._login(self.patient))
        resp = self._patch(self.other_patient, {'first_name': 'Hijack'})
        self.assertEqual(resp.status_code, 403)

    def test_self_edit_full_fields_still_works(self):
        self.assertTrue(self._login(self.attending))
        resp = self._patch(self.attending, {'first_name': 'Me', 'email': 'me@x.com', 'phone': '555'})
        self.assertEqual(resp.status_code, 200)
        self.attending.refresh_from_db()
        self.assertEqual(self.attending.email, 'me@x.com')

    def test_admin_edit_full_fields_still_works(self):
        self.assertTrue(self._login(self.admin_user))
        resp = self._patch(self.patient, {'first_name': 'AdminSet', 'email': 'adminset@x.com'})
        self.assertEqual(resp.status_code, 200)
        self.patient.refresh_from_db()
        self.assertEqual(self.patient.first_name, 'AdminSet')
        self.assertEqual(self.patient.email, 'adminset@x.com')


class MobileDocumentProblemLinkTests(_RBACTestBase):
    """POST/DELETE on `/api/patient/<pid>/document/<doc_id>/link/problem/<problem_id>`.
    URL-coordinate identity → POST is idempotent via get_or_create."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('chart.pdf', b'fake', content_type='application/pdf'),
            document_name='chart.pdf',
            author=self.attending,
            patient=self.patient,
        )
        self.url = f'/api/patient/{self.patient.id}/document/{self.doc.id}/link/problem/{self.problem.id}'

    def test_post_creates_link_and_emits_problem_scoped_audit(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['created'])
        self.assertTrue(DocumentProblem.objects.filter(document=self.doc, problem=self.problem).exists())
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Linked document', latest.activity)

    def test_post_idempotent_no_double_link_no_double_audit(self):
        self.assertTrue(self._login(self.attending))
        self.client.post(self.url)
        audit_after_first = ProblemActivity.objects.filter(problem=self.problem).count()
        resp = self.client.post(self.url)
        data = json.loads(resp.content)
        self.assertFalse(data['created'])
        self.assertEqual(
            DocumentProblem.objects.filter(document=self.doc, problem=self.problem).count(),
            1,
        )
        self.assertEqual(
            ProblemActivity.objects.filter(problem=self.problem).count(),
            audit_after_first,
        )

    def test_delete_removes_link_and_emits_audit(self):
        DocumentProblem.objects.create(document=self.doc, problem=self.problem, author=self.attending)
        self.assertTrue(self._login(self.attending))
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DocumentProblem.objects.filter(document=self.doc, problem=self.problem).exists())
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Unlinked document', latest.activity)

    def test_delete_no_existing_link_no_audit_still_success(self):
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem=self.problem).count()
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem=self.problem).count()
        self.assertEqual(after, before)

    def test_post_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 404)


class MobileDocumentTodoLinkTests(_RBACTestBase):
    """Sibling of MobileDocumentProblemLinkTests for the todo link table.
    Audit goes to the todo's parent problem when present, else
    problem=None."""

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.todo_with_problem = ToDo.objects.create(
            todo='lab follow-up', patient=self.patient, problem=self.problem,
        )
        self.problemless_todo = ToDo.objects.create(
            todo='free-floating todo', patient=self.patient,
        )
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('chart.pdf', b'fake', content_type='application/pdf'),
            document_name='chart.pdf',
            author=self.attending,
            patient=self.patient,
        )

    def _url(self, todo):
        return f'/api/patient/{self.patient.id}/document/{self.doc.id}/link/todo/{todo.id}'

    def test_post_creates_link_audit_on_todos_parent_problem(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self._url(self.todo_with_problem))
        self.assertEqual(resp.status_code, 200)
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Linked document to todo', latest.activity)

    def test_post_link_to_problemless_todo_audits_to_problem_None(self):
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.filter(problem__isnull=True).count()
        resp = self.client.post(self._url(self.problemless_todo))
        self.assertEqual(resp.status_code, 200)
        after = ProblemActivity.objects.filter(problem__isnull=True).count()
        self.assertEqual(after, before + 1)

    def test_delete_removes_link_and_emits_audit(self):
        DocumentTodo.objects.create(document=self.doc, todo=self.todo_with_problem, author=self.attending)
        self.assertTrue(self._login(self.attending))
        resp = self.client.delete(self._url(self.todo_with_problem))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(DocumentTodo.objects.filter(document=self.doc, todo=self.todo_with_problem).exists())
        latest = ProblemActivity.objects.filter(problem=self.problem).order_by('-id').first()
        self.assertIn('Unlinked document from todo', latest.activity)

    def test_post_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.post(self._url(self.todo_with_problem))
        self.assertEqual(resp.status_code, 404)


# ============================================================================
# Healthz liveness probe
# ============================================================================


class MobileHealthzTests(TestCase):
    """`/api/healthz` is the no-auth uptime probe. Verifies it returns a
    stable JSON shape AND doesn't accidentally require a session — a
    `@login_required` decorator slip would render it useless for ops."""

    def test_get_returns_200_with_status_ok(self):
        client = Client()
        resp = client.get('/api/healthz/')
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['service'], 'smallbrain-api')

    def test_healthz_does_not_require_auth(self):
        # Anonymous client (no `client.login(...)`) must get 200 — the
        # whole point of healthz is "no session needed".
        client = Client()
        resp = client.get('/api/healthz/')
        self.assertEqual(resp.status_code, 200)
        # And we don't redirect to login (302 would mean @login_required
        # snuck onto the view).
        self.assertNotIn(resp.status_code, (301, 302, 401, 403))

    def test_post_returns_405(self):
        client = Client()
        resp = client.post('/api/healthz/')
        self.assertEqual(resp.status_code, 405)

    def test_trailing_slash_optional(self):
        # Pattern accepts both `/api/healthz` and `/api/healthz/`. UptimeRobot
        # and friends default to no trailing slash; Django's APPEND_SLASH
        # would 301-redirect non-slash → with-slash, which an uptime monitor
        # would record as "redirected" not "200". The `^healthz/?$` URL
        # pattern serves both directly to avoid the redirect.
        client = Client()
        resp = client.get('/api/healthz')
        self.assertEqual(resp.status_code, 200)


class MobileCreateProblemNoteTests(TestCase):
    def setUp(self):
        # Create Patient
        self.patient = User.objects.create_user(username='pt1')
        UserProfile.objects.create(user=self.patient, role='patient')
        
        # Create Physician
        self.physician = User.objects.create_user(username='doc1')
        UserProfile.objects.create(user=self.physician, role='physician')
        
        # Link physician to patient via PatientController. The model carries
        # only patient/physician/author — there is no `is_active` column here
        # (the iOS PatientController has one; Django's never did).
        PatientController.objects.create(
            patient=self.patient,
            physician=self.physician,
        )
        
        # Create Medical Assistant (MA)
        self.ma_user = User.objects.create_user(username='ma1')
        UserProfile.objects.create(user=self.ma_user, role='nurse')  # 'ma' was never a role
        
        # Create Problem
        self.problem = Problem.objects.create(
            patient=self.patient,
            problem_name="Test Problem"
        )
        
        self.url = f"/api/patient/{self.patient.id}/problem/{self.problem.id}/note"
        PhysicianTeam.objects.create(physician=self.physician, member=self.ma_user)

    def test_physician_creates_note(self):
        self.client.force_login(self.physician)
        client_uuid = "11111111-1111-1111-1111-111111111111"
        payload = {
            "note": "Physician notes looking good.",
            "note_type": "history",
            "client_uuid": client_uuid
        }
        res = self.client.post(self.url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(res.status_code, 200)
        
        note = ProblemNote.objects.get(client_uuid=client_uuid)
        self.assertEqual(note.note, "Physician notes looking good.")
        
        # Ensure no Todo was generated for physician
        self.assertEqual(ToDo.objects.count(), 0)

    def test_ma_creates_note_generates_todo(self):
        self.client.force_login(self.ma_user)
        client_uuid = "22222222-2222-2222-2222-222222222222"
        payload = {
            "note": "Patient called, feeling worse.",
            "note_type": "wiki",
            "client_uuid": client_uuid
        }
        res = self.client.post(self.url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(res.status_code, 200)
        
        # Verify Note
        self.assertEqual(ProblemNote.objects.count(), 1)
        
        # Verify Todo generated
        todos = ToDo.objects.filter(patient=self.patient, problem=self.problem)
        self.assertEqual(todos.count(), 1)
        todo = todos.first()
        self.assertEqual(todo.todo, "Note added")
        
        # Verify TaggedToDoOrder
        tags = TaggedToDoOrder.objects.filter(todo=todo, user=self.physician)
        self.assertEqual(tags.count(), 1)

    def test_idempotency_duplicate_uuid(self):
        self.client.force_login(self.ma_user)
        client_uuid = "33333333-3333-3333-3333-333333333333"
        payload = {
            "note": "First try",
            "note_type": "wiki",
            "client_uuid": client_uuid
        }
        # First request
        res1 = self.client.post(self.url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(res1.status_code, 200)
        note_id = json.loads(res1.content)["id"]
        
        # Second request (duplicate client_uuid)
        res2 = self.client.post(self.url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(json.loads(res2.content)["id"], note_id)
        
        # Verify no duplicates created
        self.assertEqual(ProblemNote.objects.count(), 1)
        self.assertEqual(ToDo.objects.count(), 1)  # Only 1 Todo should exist!


class PatientMutationStampTests(TestCase):
    """Stamp + check-mode poll (`/api/patient/<pid>/changed`) contract.

    The stamp is the change signal for the active-patient live-sync poll:
    every patient-scoped write endpoint bumps it (via touches_patient_stamp)
    and the shared activity helpers bump it for web-originated writes. These
    tests lock in the contract the iOS poll relies on: 2xx writes bump,
    failed writes don't, deletes bump (the case activity-table schemes
    couldn't see), and the endpoint is access-gated.
    """

    def setUp(self):
        self.physician = User.objects.create_user(
            username='stamp_doc', password='top_secret')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='stamp_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)

        self.stranger_doc = User.objects.create_user(
            username='stamp_stranger', password='top_secret')
        UserProfile.objects.create(user=self.stranger_doc, role='physician')

        self.problem = Problem.objects.create(
            patient=self.patient, problem_name='Hypertension')

        self.client = Client()
        self.client.login(username='stamp_doc', password='top_secret')

    def _poll(self, cursor=None):
        url = f'/api/patient/{self.patient.id}/changed'
        if cursor:
            url += f'?cursor={cursor}'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.json()

    # ---- check endpoint contract ----

    def test_missing_cursor_reports_changed(self):
        body = self._poll()
        self.assertTrue(body['changed'])
        self.assertIn('server_time', body)

    def test_no_stamp_row_reports_unchanged(self):
        cursor = self._poll()['server_time']
        self.assertFalse(self._poll(cursor)['changed'])

    def test_invalid_cursor_returns_400(self):
        resp = self.client.get(
            f'/api/patient/{self.patient.id}/changed?cursor=garbage')
        self.assertEqual(resp.status_code, 400)

    def test_unrelated_physician_gets_403_never_404(self):
        # Contract changed 2026-07-17 (Step 0.7 discriminator): patient-level
        # denial is 403 — 404/410 are reserved for the route-level poll kill
        # switch, so one inaccessible patient can't silently disable polling
        # for the whole session.
        self.client.login(username='stamp_stranger', password='top_secret')
        resp = self.client.get(f'/api/patient/{self.patient.id}/changed')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(json.loads(resp.content)['error'], 'patient_unavailable')

    # ---- write endpoints bump the stamp ----

    def test_successful_create_bumps_and_poll_reports_changed(self):
        cursor = self._poll()['server_time']
        # problem_id required since the create belt (2026-08-07): a
        # problem-less create is now rejected, see
        # MobileCreateTodoProblemBeltTests.
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/todo',
            data=json.dumps({'todo': 'check BP at home',
                             'problem_id': self.problem.id}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

        body = self._poll(cursor)
        self.assertTrue(body['changed'])
        # Advancing the cursor past the write quiesces the poll again.
        self.assertFalse(self._poll(body['server_time'])['changed'])

    def test_failed_write_does_not_bump(self):
        cursor = self._poll()['server_time']
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/todo',
            data=json.dumps({'todo': '   '}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())
        self.assertFalse(self._poll(cursor)['changed'])

    def test_delete_bumps_stamp(self):
        # The case MAX(activity.created_on) schemes structurally miss:
        # a deletion must still trip the poll.
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/problem/{self.problem.id}/note',
            data=json.dumps({'note': 'temp note', 'note_type': 'wiki'}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        note_id = resp.json()['id']

        cursor = self._poll()['server_time']
        resp = self.client.delete(
            f'/api/patient/{self.patient.id}/problem/{self.problem.id}/note/{note_id}')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self._poll(cursor)['changed'])

    def test_get_full_does_not_bump(self):
        resp = self.client.get(f'/api/patient/{self.patient.id}/full')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('server_time', resp.json())
        self.assertFalse(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    # ---- web-parity path (shared activity helpers) ----

    def test_add_problem_activity_bumps_stamp(self):
        from problems_app.operations import add_problem_activity
        add_problem_activity(self.problem, self.physician, 'web-side edit')
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    # ---- helper semantics ----

    def test_touch_updates_single_row_and_advances(self):
        from emr.mutation_stamp import touch_patient_stamp
        touch_patient_stamp(self.patient.id)
        first = PatientMutationStamp.objects.get(patient=self.patient)
        touch_patient_stamp(self.patient)  # accepts a User instance too
        self.assertEqual(
            PatientMutationStamp.objects.filter(patient=self.patient).count(), 1)
        second = PatientMutationStamp.objects.get(patient=self.patient)
        self.assertGreaterEqual(second.last_mutation_at, first.last_mutation_at)

    def test_touch_with_bogus_id_is_silent_noop(self):
        from emr.mutation_stamp import touch_patient_stamp
        touch_patient_stamp(999999)  # FK violation -> swallowed
        touch_patient_stamp(None)
        self.assertEqual(PatientMutationStamp.objects.count(), 0)


class DemographicsGateTests(TestCase):
    """Wave-1 demographics policy (2026-07-09): staff with clinical access
    edit patient demographics (name/DOB/sex/phone/email); everything else
    stays self-or-admin. Plus the Detroit-midnight DOB canonization: no
    input shape may produce a UTC-midnight or wall-clock-contaminated row,
    and unparseable input 400s instead of silently nulling the field.
    """

    DEMOGRAPHICS_URL = '/api/user/{}/update/'

    def setUp(self):
        self.physician = User.objects.create_user(username='demo_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.nurse = User.objects.create_user(username='demo_nurse', password='pw12345678')
        UserProfile.objects.create(user=self.nurse, role='nurse')
        self.secretary = User.objects.create_user(username='demo_sec', password='pw12345678')
        UserProfile.objects.create(user=self.secretary, role='secretary')
        self.admin = User.objects.create_user(username='demo_admin', password='pw12345678')
        UserProfile.objects.create(user=self.admin, role='admin')

        self.patient = User.objects.create_user(username='demo_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        self.other_patient = User.objects.create_user(username='demo_pt2', password='unused')
        UserProfile.objects.create(user=self.other_patient, role='patient')

        # physician controls self.patient only; nurse + secretary reach the
        # same patient through the physician's team.
        PatientController.objects.create(physician=self.physician, patient=self.patient)
        PhysicianTeam.objects.create(physician=self.physician, member=self.nurse)
        PhysicianTeam.objects.create(physician=self.physician, member=self.secretary)

        self.client = Client()

    def _patch(self, target, body):
        return self.client.patch(
            self.DEMOGRAPHICS_URL.format(target.id),
            data=json.dumps(body), content_type='application/json')

    def _raw_dob(self, user):
        from django.db import connection
        with connection.cursor() as cur:
            cur.execute(
                "SELECT DATE(date_of_birth), TIME(date_of_birth) "
                "FROM emr_userprofile WHERE user_id = %s", [user.id])
            return cur.fetchone()

    # ---- role matrix ----

    def test_each_staff_role_edits_accessible_patient_demographics(self):
        for username in ('demo_doc', 'demo_nurse', 'demo_sec'):
            self.client.login(username=username, password='pw12345678')
            resp = self._patch(self.patient, {
                'date_of_birth': '1978-11-21', 'sex': 'M',
                'phone': '231-555-0000', 'email': 'pt@example.com',
            })
            self.assertEqual(resp.status_code, 200, f'{username} should edit demographics')

    def test_staff_cannot_edit_inaccessible_patient(self):
        self.client.login(username='demo_doc', password='pw12345678')
        resp = self._patch(self.other_patient, {'date_of_birth': '1978-11-21'})
        self.assertEqual(resp.status_code, 403)

    def test_staff_cannot_edit_non_demographic_field(self):
        self.client.login(username='demo_nurse', password='pw12345678')
        resp = self._patch(self.patient, {'summary': 'sneaky'})
        self.assertEqual(resp.status_code, 403)

    def test_admin_full_field_set_unchanged(self):
        self.client.login(username='demo_admin', password='pw12345678')
        resp = self._patch(self.patient, {'summary': 'admin note'})
        self.assertEqual(resp.status_code, 200)

    # ---- DOB canonization ----

    def test_date_only_input_stores_detroit_midnight(self):
        self.client.login(username='demo_doc', password='pw12345678')
        resp = self._patch(self.patient, {'date_of_birth': '1978-11-21'})
        self.assertEqual(resp.status_code, 200)
        d, t = self._raw_dob(self.patient)
        self.assertEqual(str(d), '1978-11-21')  # date component preserved
        self.assertEqual(str(t), '05:00:00')    # Nov = EST = UTC-5

    def test_utc_timestamp_input_cannot_mint_utc_midnight_row(self):
        self.client.login(username='demo_doc', password='pw12345678')
        resp = self._patch(self.patient, {'date_of_birth': '1978-06-15T00:00:00Z'})
        self.assertEqual(resp.status_code, 200)
        d, t = self._raw_dob(self.patient)
        self.assertEqual(str(d), '1978-06-15')  # civil date extracted, not shifted
        self.assertEqual(str(t), '04:00:00')    # Jun = EDT = UTC-4, NOT 00:00:00

    def test_unparseable_dob_returns_400_and_changes_nothing(self):
        self.client.login(username='demo_doc', password='pw12345678')
        self._patch(self.patient, {'date_of_birth': '1978-11-21'})
        resp = self._patch(self.patient, {'date_of_birth': 'garbage'})
        self.assertEqual(resp.status_code, 400)
        d, _ = self._raw_dob(self.patient)
        self.assertEqual(str(d), '1978-11-21')  # previous value intact

    def test_empty_dob_clears(self):
        self.client.login(username='demo_doc', password='pw12345678')
        self._patch(self.patient, {'date_of_birth': '1978-11-21'})
        resp = self._patch(self.patient, {'date_of_birth': ''})
        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(self._raw_dob(self.patient)[0])

    # ---- field-level audit ----

    def test_third_party_edit_logs_changed_fields(self):
        self.client.login(username='demo_nurse', password='pw12345678')
        with self.assertLogs('smallbrain.profile_edits', level='INFO') as cm:
            resp = self._patch(self.patient, {
                'date_of_birth': '1980-01-02', 'phone': '231-555-9999',
            })
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(cm.output[0].split(':', 2)[2])
        self.assertEqual(payload['event'], 'profile_edited')
        self.assertEqual(sorted(payload['fields']), ['date_of_birth', 'phone'])
        self.assertEqual(payload['editor_role'], 'nurse')

    def test_self_edit_does_not_log(self):
        self.client.login(username='demo_pt', password='unused')
        # patient can't log in with 'unused'? set a usable password
        self.patient.set_password('pw12345678')
        self.patient.save()
        self.client.login(username='demo_pt', password='pw12345678')
        with self.assertNoLogs('smallbrain.profile_edits', level='INFO'):
            resp = self._patch(self.patient, {'phone': '231-555-1111'})
        self.assertEqual(resp.status_code, 200)


class StaffSetPasswordScopeTests(TestCase):
    """2026-07-09 scoping of mobile_staff_set_password (owner policy: all
    staff change passwords; admin accounts admin-only; audited)."""

    URL = '/api/staff-set-password/'

    def setUp(self):
        self.physician = User.objects.create_user(username='pw_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.secretary = User.objects.create_user(username='pw_sec', password='pw12345678')
        UserProfile.objects.create(user=self.secretary, role='secretary')
        self.nurse = User.objects.create_user(username='pw_nurse', password='pw12345678')
        UserProfile.objects.create(user=self.nurse, role='nurse')
        self.admin = User.objects.create_user(username='pw_admin', password='pw12345678')
        UserProfile.objects.create(user=self.admin, role='admin')
        self.patient = User.objects.create_user(username='pw_pt', password='unused12')
        UserProfile.objects.create(user=self.patient, role='patient')
        self.far_patient = User.objects.create_user(username='pw_pt2', password='unused12')
        UserProfile.objects.create(user=self.far_patient, role='patient')
        PatientController.objects.create(physician=self.physician, patient=self.patient)
        PhysicianTeam.objects.create(physician=self.physician, member=self.secretary)
        self.client = Client()

    def _reset(self, target):
        return self.client.post(self.URL, data=json.dumps(
            {'user_id': target.id, 'new_password': 'newpass123'}),
            content_type='application/json')

    def test_staff_resets_accessible_patient_with_audit(self):
        self.client.login(username='pw_sec', password='pw12345678')
        with self.assertLogs('smallbrain.profile_edits', level='INFO') as cm:
            resp = self._reset(self.patient)
        self.assertEqual(resp.status_code, 200)
        self.assertIn('password_reset', cm.output[0])

    def test_staff_cannot_reset_inaccessible_patient(self):
        self.client.login(username='pw_sec', password='pw12345678')
        self.assertEqual(self._reset(self.far_patient).status_code, 404)

    def test_staff_resets_nonadmin_colleague(self):
        self.client.login(username='pw_sec', password='pw12345678')
        self.assertEqual(self._reset(self.nurse).status_code, 200)

    def test_staff_cannot_reset_admin(self):
        self.client.login(username='pw_sec', password='pw12345678')
        self.assertEqual(self._reset(self.admin).status_code, 403)
        # the admin's password is untouched
        self.assertTrue(self.client.login(username='pw_admin', password='pw12345678'))

    def test_admin_resets_anyone(self):
        self.client.login(username='pw_admin', password='pw12345678')
        self.assertEqual(self._reset(self.far_patient).status_code, 200)
        self.assertEqual(self._reset(self.physician).status_code, 200)


class MobileUpdateUserStampTests(TestCase):
    """mobile_update_user routes on `user_id`, so the touches_patient_stamp
    decorator can't cover it — it carries a manual touch_patient_stamp call
    for patient targets (PLAN_RETIRE_ROSTER_WALK Step 1, 2026-07-10). These
    are the dedicated tests the StampCoverageSweepTests MANUAL_TOUCH bucket
    points at: without the stamp, a demographics edit is invisible to the
    active-patient poll on other machines until a manual refresh.

    Stamp rule: TARGET is a patient — staff edit, admin edit, and the
    patient's own self-edit all change what an open chart displays. Staff
    profile targets are never stamped (not chart data).
    """

    def setUp(self):
        self.physician = User.objects.create_user(
            username='ustamp_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='ustamp_pt', password='pw12345678')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)
        self.client = Client()

    def _patch_user(self, user_id, body):
        return self.client.patch(
            f'/api/user/{user_id}/update/',
            data=json.dumps(body),
            content_type='application/json')

    def test_staff_demographics_edit_bumps_patient_stamp(self):
        self.client.login(username='ustamp_doc', password='pw12345678')
        resp = self._patch_user(self.patient.id, {'first_name': 'Corrected'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_patient_self_edit_bumps_own_stamp(self):
        # Target-is-patient is the rule, not editor-is-staff: a patient
        # updating their own phone/DOB changes chart-visible data too.
        self.client.login(username='ustamp_pt', password='pw12345678')
        resp = self._patch_user(self.patient.id, {'phone': '555-0100'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_staff_self_edit_does_not_stamp(self):
        self.client.login(username='ustamp_doc', password='pw12345678')
        resp = self._patch_user(self.physician.id, {'first_name': 'Doc'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(PatientMutationStamp.objects.count(), 0)

    def test_rejected_edit_does_not_stamp(self):
        # Non-demographics key from staff -> 403 gate fires before any
        # write; the stamp must not move.
        self.client.login(username='ustamp_doc', password='pw12345678')
        resp = self._patch_user(self.patient.id, {'summary': 'nope'})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(PatientMutationStamp.objects.count(), 0)

    def test_invalid_dob_does_not_stamp(self):
        self.client.login(username='ustamp_doc', password='pw12345678')
        resp = self._patch_user(self.patient.id, {'date_of_birth': 'garbage'})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(PatientMutationStamp.objects.count(), 0)


class MobileUnassignedDocumentAssignStampTests(TestCase):
    """The assign endpoint's patient_id arrives in the BODY, not the URL, so
    it carries a manual touch_patient_stamp call (see the view). Dedicated
    coverage for the StampCoverageSweepTests MANUAL_TOUCH bucket."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='astamp_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='astamp_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)
        # A physician IS their own team for the unassigned pool.
        self.doc = Document.objects.create(
            document_name='referral.pdf',
            author=self.physician,
            patient=None,
            team=self.physician,
        )
        self.client = Client()
        self.client.login(username='astamp_doc', password='pw12345678')

    def test_assign_bumps_target_patient_stamp(self):
        resp = self.client.post(
            f'/api/team/unassigned-document/{self.doc.id}/assign',
            data=json.dumps({'patient_id': self.patient.id}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_failed_assign_does_not_stamp(self):
        resp = self.client.post(
            f'/api/team/unassigned-document/{self.doc.id}/assign',
            data=json.dumps({}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(PatientMutationStamp.objects.count(), 0)


class DocumentFileSizeColumnTests(_RBACTestBase):
    """`Document.file_size` (2026-07-23): list serializers must read the
    stored column instead of `doc.document.size` — with GCS storage the
    per-row stat made the pool list and patient_full documents section
    scale linearly with row count. Covers: upload endpoints write the
    column; serializers prefer the column over storage; NULL columns
    self-heal via one fallback stat; missing blobs degrade to 0 instead
    of erroring. The download proxy's Content-Length deliberately stays
    on live storage and is out of scope here."""

    PDF_BYTES = b'%PDF-fake-body-for-size-tests'

    def _upload(self, url, client_uuid):
        return self.client.post(url, data={
            'file': SimpleUploadedFile('scan.pdf', self.PDF_BYTES,
                                       content_type='application/pdf'),
            'client_uuid': client_uuid,
            'document_name': 'scan.pdf',
        })

    def _pool_doc(self, **overrides):
        """Pool row (patient NULL, team set) with a real stored file."""
        fields = {
            'document': SimpleUploadedFile('pool.pdf', self.PDF_BYTES,
                                           content_type='application/pdf'),
            'document_name': 'pool.pdf',
            'author': self.attending,
            'patient': None,
            'team': self.attending,
        }
        fields.update(overrides)
        return Document.objects.create(**fields)

    def test_patient_upload_writes_file_size(self):
        self.assertTrue(self._login(self.attending))
        resp = self._upload(
            f'/api/patient/{self.patient.id}/document/upload',
            'cccccccc-cccc-cccc-cccc-cccccccccccc',
        )
        self.assertEqual(resp.status_code, 200)
        doc = Document.objects.get(id=json.loads(resp.content)['id'])
        self.assertEqual(doc.file_size, len(self.PDF_BYTES))

    def test_unassigned_upload_writes_file_size(self):
        self.assertTrue(self._login(self.attending))
        resp = self._upload(
            f'/api/team/{self.attending.id}/unassigned-document/upload',
            'dddddddd-dddd-dddd-dddd-dddddddddddd',
        )
        self.assertEqual(resp.status_code, 200)
        doc = Document.objects.get(id=json.loads(resp.content)['id'])
        self.assertEqual(doc.file_size, len(self.PDF_BYTES))

    def test_pool_list_reads_stored_column_not_storage(self):
        # A deliberately-wrong stored value must be what the list returns —
        # proof the serializer read the column, not the blob.
        doc = self._pool_doc(file_size=999_999)
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/team/unassigned-documents/list')
        self.assertEqual(resp.status_code, 200)
        rows = json.loads(resp.content)['documents']
        row = next(r for r in rows if r['id'] == doc.id)
        self.assertEqual(row['file_size'], 999_999)

    def test_pool_list_self_heals_null_file_size(self):
        doc = self._pool_doc(file_size=None)
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/team/unassigned-documents/list')
        self.assertEqual(resp.status_code, 200)
        rows = json.loads(resp.content)['documents']
        row = next(r for r in rows if r['id'] == doc.id)
        self.assertEqual(row['file_size'], len(self.PDF_BYTES))
        doc.refresh_from_db()
        self.assertEqual(doc.file_size, len(self.PDF_BYTES))

    def test_pool_list_missing_blob_returns_zero(self):
        # Row references a storage object that doesn't exist: the list must
        # degrade to 0 and leave the column NULL for audit_doc_files —
        # never 500 the whole pool.
        doc = self._pool_doc(file_size=None)
        Document.objects.filter(id=doc.id).update(
            document='documents/does-not-exist-anywhere.pdf')
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/team/unassigned-documents/list')
        self.assertEqual(resp.status_code, 200)
        rows = json.loads(resp.content)['documents']
        row = next(r for r in rows if r['id'] == doc.id)
        self.assertEqual(row['file_size'], 0)
        doc.refresh_from_db()
        self.assertIsNone(doc.file_size)

    def test_patient_full_documents_reads_stored_column(self):
        self.assertTrue(self._login(self.attending))
        resp = self._upload(
            f'/api/patient/{self.patient.id}/document/upload',
            'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee',
        )
        doc_id = json.loads(resp.content)['id']
        Document.objects.filter(id=doc_id).update(file_size=777)

        resp = self.client.get(
            f'/api/patient/{self.patient.id}/full?sections=documents')
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        self.assertTrue(payload['success'])
        row = next(d for d in payload['documents'] if d['id'] == doc_id)
        self.assertEqual(row['file_size'], 777)


class PatientFullDocumentLinkIdsTests(_RBACTestBase):
    """patient_full documents link ids (2026-08-12): the per-document
    DocumentProblem/DocumentTodo query pair became two bulk queries grouped
    by document_id in Python — the last N+1 in the documents section after
    the file-size stored-column fix above. These pin the grouping: ids must
    land on the RIGHT document, and a link-less document must still emit
    empty arrays (a missing key — unlike a garbage element — fails the whole
    patient_full decode on iOS)."""

    def _make_doc(self, name):
        return Document.objects.create(
            document=SimpleUploadedFile(name, b'%PDF-fake',
                                        content_type='application/pdf'),
            document_name=name,
            author=self.attending,
            patient=self.patient,
        )

    def test_link_ids_group_onto_the_right_documents(self):
        self.assertTrue(self._login(self.attending))
        doc_linked = self._make_doc('linked.pdf')
        doc_bare = self._make_doc('bare.pdf')

        p1 = Problem.objects.create(patient=self.patient, problem_name='P1')
        p2 = Problem.objects.create(patient=self.patient, problem_name='P2')
        t1 = ToDo.objects.create(patient=self.patient, todo='T1')
        DocumentProblem.objects.create(document=doc_linked, problem=p1, author=self.attending)
        DocumentProblem.objects.create(document=doc_linked, problem=p2, author=self.attending)
        DocumentTodo.objects.create(document=doc_linked, todo=t1, author=self.attending)

        resp = self.client.get(
            f'/api/patient/{self.patient.id}/full?sections=documents')
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        self.assertTrue(payload['success'])

        linked_row = next(d for d in payload['documents'] if d['id'] == doc_linked.id)
        self.assertEqual(sorted(linked_row['problem_ids']), sorted([p1.id, p2.id]))
        self.assertEqual(linked_row['todo_ids'], [t1.id])

        bare_row = next(d for d in payload['documents'] if d['id'] == doc_bare.id)
        self.assertEqual(bare_row['problem_ids'], [])
        self.assertEqual(bare_row['todo_ids'], [])


class AuditLoggerWiringTests(TestCase):
    """The smallbrain.* operational audit loggers must actually reach an
    INFO-capable handler. Found 2026-07-10: profile_edits and
    unassigned_docs had no LOGGING entry, inherited the root logger's
    WARNING threshold, and every audit row (the compensating control for
    the staff-demographics policy) was silently dropped before Cloud
    Logging. These tests lock the wiring so a LOGGING refactor can't
    silently re-darken the audit trail."""

    @staticmethod
    def _reachable_handlers(logger):
        """Handlers a record emitted on `logger` would actually reach,
        honoring propagate flags up the ancestor chain."""
        handlers, current = [], logger
        while current:
            handlers.extend(current.handlers)
            if not getattr(current, 'propagate', False):
                break
            current = current.parent
        return handlers

    def _assert_info_reaches_stdout(self, logger_name):
        logger = logging.getLogger(logger_name)
        self.assertLessEqual(
            logger.getEffectiveLevel(), logging.INFO,
            '%s effective level blocks INFO records' % logger_name)
        handlers = self._reachable_handlers(logger)
        self.assertTrue(
            any(isinstance(h, logging.StreamHandler)
                and h.level <= logging.INFO for h in handlers),
            '%s has no INFO-capable StreamHandler — audit rows are being '
            'dropped before Cloud Logging' % logger_name)

    def test_profile_edits_logger_reaches_info_handler(self):
        self._assert_info_reaches_stdout('smallbrain.profile_edits')

    def test_unassigned_docs_logger_reaches_info_handler(self):
        self._assert_info_reaches_stdout('smallbrain.unassigned_docs')

    def test_error_reporter_logger_unchanged(self):
        # error_reporter keeps its dedicated ERROR handler and does not
        # propagate into the smallbrain namespace handler (no double-emit).
        logger = logging.getLogger('smallbrain.error_reporter')
        self.assertFalse(logger.propagate)
        self.assertEqual(logger.level, logging.ERROR)
        self.assertEqual(len(logger.handlers), 1)

    def test_staff_demographics_edit_emits_profile_edited_record(self):
        physician = User.objects.create_user(
            username='audit_doc', password='pw12345678')
        UserProfile.objects.create(user=physician, role='physician')
        patient = User.objects.create_user(
            username='audit_pt', password='unused')
        UserProfile.objects.create(user=patient, role='patient')
        PatientController.objects.create(
            physician=physician, patient=patient)

        client = Client()
        client.login(username='audit_doc', password='pw12345678')
        with self.assertLogs('smallbrain.profile_edits', level='INFO') as cm:
            resp = client.patch(
                f'/api/user/{patient.id}/update/',
                data=json.dumps({'first_name': 'Audited'}),
                content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(cm.output), 1)
        # cm.output lines look like "INFO:smallbrain.profile_edits:{...json...}"
        payload = json.loads(cm.output[0].split(':', 2)[2])
        self.assertEqual(payload['event'], 'profile_edited')
        self.assertEqual(payload['fields'], ['first_name'])
        self.assertEqual(payload['target_user_id'], patient.id)


class MobileDocumentTextTests(TestCase):
    """Document full-text index: the shared store behind document search.

    Extraction itself is client-side (local Vision OCR, ~0.97 confidence on
    this fax corpus). These endpoints exist so the result is computed ONCE
    for the clinic instead of once per Mac per chart.
    """

    # Form feed — the page separator in `extracted_text`. Declared here so a
    # change to the contract breaks a named constant, not a mystery literal.
    FF = '\f'

    def setUp(self):
        self.physician = User.objects.create_user(
            username='dtext_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='dtext_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)

        self.doc = Document.objects.create(
            document_name='cardiology fax',
            author=self.physician,
            patient=self.patient,
        )
        self.client = Client()
        self.client.login(username='dtext_doc', password='pw12345678')

    def _set_text(self, text, version=None, doc=None):
        body = {'extracted_text': text}
        if version is not None:
            body['extracted_text_version'] = version
        return self.client.post(
            f'/api/patient/{self.patient.id}/document/{(doc or self.doc).id}/text',
            data=json.dumps(body), content_type='application/json')

    def _get_texts(self, query=''):
        return self.client.get(
            f'/api/patient/{self.patient.id}/document-texts{query}')

    # --- round trip -----------------------------------------------------

    def test_stores_and_returns_text(self):
        resp = self._set_text('metoprolol 25mg daily', version=1)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['stored'])

        body = self._get_texts().json()
        self.assertEqual(len(body['documents']), 1)
        row = body['documents'][0]
        self.assertEqual(row['id'], self.doc.id)
        self.assertEqual(row['extracted_text'], 'metoprolol 25mg daily')
        self.assertEqual(row['extracted_text_version'], 1)
        self.assertIsNotNone(row['extracted_text_at'])
        self.assertTrue(body['server_time'].endswith('Z'))

    def test_an_emoji_in_the_text_is_stored_as_a_replacement_character(self):
        """Field case 2026-11-18: document 52269's OCR text held one emoji
        (U+1F642) and its upload answered 500 about 3,000 times in a week,
        from every Mac that held it. Django connects to MySQL as three-byte
        `utf8`, which refuses four-byte UTF-8, so the save threw. Characters
        outside the Basic Multilingual Plane are stored as U+FFFD."""
        resp = self._set_text('Follow up in 2 weeks \U0001F642 thanks' + self.FF + 'page two')
        self.assertEqual(resp.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'Follow up in 2 weeks \ufffd thanks' + self.FF + 'page two')

    def test_page_separator_round_trips(self):
        """Pages are joined by form feed; splitting must recover them intact.
        This is what gives search a page number to jump to."""
        pages = ['page one text', 'page two text', 'page three text']
        self._set_text(self.FF.join(pages))
        stored = self._get_texts().json()['documents'][0]['extracted_text']
        self.assertEqual(stored.split(self.FF), pages)

    # --- blank-vs-never-extracted --------------------------------------

    def test_empty_text_is_stored_as_attempted(self):
        """An unreadable fax must record that it WAS attempted, or every
        blank page is re-OCR'd forever."""
        self.assertEqual(self._set_text('').status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, '')
        self.assertIsNotNone(self.doc.extracted_text_at)
        # And it comes back in the listing — "extracted, blank" is a fact
        # the client needs, distinct from absence.
        self.assertEqual(len(self._get_texts().json()['documents']), 1)

    def test_never_extracted_document_is_absent_from_listing(self):
        self.assertEqual(self._get_texts().json()['documents'], [])

    def test_empty_text_never_clobbers_existing_text(self):
        """A failed extraction on one machine must not blank a good one."""
        self._set_text('real content from a good scan')
        resp = self._set_text('')
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['stored'])
        self.assertEqual(resp.json()['reason'], 'kept_existing_text')
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'real content from a good scan')

    def test_non_empty_text_overwrites(self):
        self._set_text('first pass')
        self._set_text('better second pass', version=2)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'better second pass')
        self.assertEqual(self.doc.extracted_text_version, 2)

    # --- validation -----------------------------------------------------

    def test_missing_key_is_400(self):
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/document/{self.doc.id}/text',
            data=json.dumps({}), content_type='application/json')
        self.assertEqual(resp.status_code, 400)

    def test_non_string_text_is_400(self):
        resp = self._set_text(['not', 'a', 'string'])
        self.assertEqual(resp.status_code, 400)

    def test_bad_version_is_400(self):
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/document/{self.doc.id}/text',
            data=json.dumps({'extracted_text': 'x',
                             'extracted_text_version': 'not-an-int'}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 400)

    def test_get_rejects_post(self):
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/document-texts')
        self.assertEqual(resp.status_code, 405)

    # --- since= ---------------------------------------------------------

    def test_since_filters_already_seen_rows(self):
        self._set_text('older document text')
        cursor = self._get_texts().json()['server_time']
        # Nothing new since the cursor.
        self.assertEqual(self._get_texts(f'?since={cursor}').json()['documents'], [])

        second = Document.objects.create(
            document_name='newer fax', author=self.physician,
            patient=self.patient)
        self._set_text('newer document text', doc=second)
        fresh = self._get_texts(f'?since={cursor}').json()['documents']
        self.assertEqual([r['id'] for r in fresh], [second.id])

    def test_invalid_since_is_400(self):
        self.assertEqual(self._get_texts('?since=garbage').status_code, 400)

    # --- access control -------------------------------------------------

    def test_other_users_document_is_404(self):
        stranger_doc = Document.objects.create(
            document_name='not mine', author=self.physician,
            patient=User.objects.create_user(username='dtext_other'))
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/document/{stranger_doc.id}/text',
            data=json.dumps({'extracted_text': 'x'}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 404)

    def test_unrelated_staff_cannot_read_texts(self):
        User.objects.create_user(username='dtext_stranger', password='pw12345678')
        UserProfile.objects.create(
            user=User.objects.get(username='dtext_stranger'), role='physician')
        other = Client()
        other.login(username='dtext_stranger', password='pw12345678')
        resp = other.get(f'/api/patient/{self.patient.id}/document-texts')
        self.assertEqual(resp.status_code, 404)

    # --- the two design decisions worth pinning -------------------------

    def test_setting_text_does_not_bump_the_patient_stamp(self):
        """Deliberate (ALLOWLIST in StampCoverageSweepTests): the text is
        excluded from patient_full, so a bump would trigger a pull that
        fetches nothing — and a backfill would bump once per document,
        turning the 30s poll into a pull storm on every other Mac."""
        self._set_text('some extracted text')
        self.assertEqual(
            PatientMutationStamp.objects.filter(patient=self.patient).count(), 0)

    def test_patient_full_does_not_carry_extracted_text(self):
        """The payload-size invariant: at ~5.4 KB/document median, a
        264-document chart would add ~1.4 MB to the heaviest response in
        the API. Text rides document-texts, on demand, or not at all."""
        self._set_text('text that must not appear in patient_full')
        resp = self.client.get(f'/api/patient/{self.patient.id}/full')
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('must not appear in patient_full', resp.content.decode())
        for doc in resp.json().get('documents', []):
            self.assertNotIn('extracted_text', doc)


class MobileUnassignedDocumentAssignTextTests(TestCase):
    """Assign is where a pool document's local row is destroyed and the doc
    re-arrives via patient sync, so text not handed over at assign is lost
    and the chart pays a second OCR later."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='atext_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='atext_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)
        self.doc = Document.objects.create(
            document_name='pool fax', author=self.physician,
            patient=None, team=self.physician)
        self.client = Client()
        self.client.login(username='atext_doc', password='pw12345678')

    def _assign(self, body):
        return self.client.post(
            f'/api/team/unassigned-document/{self.doc.id}/assign',
            data=json.dumps(body), content_type='application/json')

    def test_assign_carries_extracted_text(self):
        resp = self._assign({
            'patient_id': self.patient.id,
            'extracted_text': 'echo report findings',
            'extracted_text_version': 1,
        })
        self.assertEqual(resp.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'echo report findings')
        self.assertEqual(self.doc.extracted_text_version, 1)
        self.assertIsNotNone(self.doc.extracted_text_at)

    def test_assign_text_with_an_emoji_is_stored_with_a_replacement_character(self):
        resp = self._assign({'patient_id': self.patient.id, 'extracted_text': 'echo \U0001F642 normal'})
        self.assertEqual(resp.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'echo \ufffd normal')

    def test_assign_without_text_still_succeeds(self):
        """An assign that races extraction just omits the key; the client
        fills it in afterwards via the text endpoint."""
        resp = self._assign({'patient_id': self.patient.id})
        self.assertEqual(resp.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.patient_id, self.patient.id)
        self.assertIsNone(self.doc.extracted_text)

    def test_assign_blank_text_does_not_clobber(self):
        self.doc.extracted_text = 'already extracted'
        self.doc.save(update_fields=['extracted_text'])
        self._assign({'patient_id': self.patient.id, 'extracted_text': ''})
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'already extracted')



class DocumentOriginalFileNameTests(_RBACTestBase):
    """`Document.original_file_name` (2026-09-28): the name a file arrived
    under. The storage key is a random uuid and the client's copy of the name
    is overwritten by the pool poll, so without this column an auto-generated
    name can never be told apart from the file's own name."""

    PDF_BYTES = b'%PDF-fake-body-for-original-name-tests'
    ARRIVED_AS = 'Kelly Ryan 2026-09-21 08-47.pdf'

    def _upload(self, url, client_uuid, file_name=ARRIVED_AS, document_name='CBC, CMP'):
        return self.client.post(url, data={
            'file': SimpleUploadedFile(file_name, self.PDF_BYTES,
                                       content_type='application/pdf'),
            'client_uuid': client_uuid,
            'document_name': document_name,
        })

    def _pool_url(self):
        return f'/api/team/{self.attending.id}/unassigned-document/upload'

    def test_patient_upload_records_original_file_name(self):
        self.assertTrue(self._login(self.attending))
        resp = self._upload(
            f'/api/patient/{self.patient.id}/document/upload',
            'eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee')
        self.assertEqual(resp.status_code, 200)
        doc = Document.objects.get(id=json.loads(resp.content)['id'])
        self.assertEqual(doc.original_file_name, self.ARRIVED_AS)
        self.assertEqual(doc.document_name, 'CBC, CMP')

    def test_pool_upload_records_original_file_name(self):
        self.assertTrue(self._login(self.attending))
        resp = self._upload(self._pool_url(), 'ffffffff-ffff-ffff-ffff-ffffffffffff')
        self.assertEqual(resp.status_code, 200)
        doc = Document.objects.get(id=json.loads(resp.content)['id'])
        self.assertEqual(doc.original_file_name, self.ARRIVED_AS)

    def test_replayed_upload_keeps_the_first_file_name(self):
        """client_uuid replays are no-ops; the column is written once."""
        self.assertTrue(self._login(self.attending))
        uuid = '12121212-1212-1212-1212-121212121212'
        self._upload(self._pool_url(), uuid)
        self._upload(self._pool_url(), uuid, file_name='renamed later.pdf')
        doc = Document.objects.get(client_uuid=uuid)
        self.assertEqual(doc.original_file_name, self.ARRIVED_AS)

    def test_pool_list_returns_original_file_name(self):
        self.assertTrue(self._login(self.attending))
        resp = self._upload(self._pool_url(), '34343434-3434-3434-3434-343434343434')
        doc_id = json.loads(resp.content)['id']
        rows = json.loads(
            self.client.get('/api/team/unassigned-documents/list').content)['documents']
        row = next(r for r in rows if r['id'] == doc_id)
        self.assertEqual(row['original_file_name'], self.ARRIVED_AS)
        # `file_name` stays the storage key — the reason the new key exists.
        self.assertNotEqual(row['file_name'], self.ARRIVED_AS)

    def test_pool_list_legacy_row_has_no_original_file_name(self):
        doc = Document.objects.create(
            document_name='old fax', author=self.attending,
            patient=None, team=self.attending)
        self.assertTrue(self._login(self.attending))
        rows = json.loads(
            self.client.get('/api/team/unassigned-documents/list').content)['documents']
        row = next(r for r in rows if r['id'] == doc.id)
        self.assertIsNone(row['original_file_name'])


class MobileUnassignedDocumentAssignRenameAuditTests(TestCase):
    """A name typed on the unassigned screen reaches the server only through
    assign. Before 2026-09-28 assign applied it silently, so a person
    replacing an auto-generated name left no trace; it now writes the same
    `Renamed document:` row the document-screen rename does."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='arename_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='arename_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)
        self.doc = Document.objects.create(
            document_name='CBC, CMP', author=self.physician,
            patient=None, team=self.physician)
        self.client = Client()
        self.client.login(username='arename_doc', password='pw12345678')

    def _assign(self, **extra):
        body = {'patient_id': self.patient.id}
        body.update(extra)
        return self.client.post(
            f'/api/team/unassigned-document/{self.doc.id}/assign',
            data=json.dumps(body), content_type='application/json')

    def _activities(self):
        return list(ProblemActivity.objects.order_by('id')
                    .values_list('activity', 'problem_id', 'author_id'))

    def test_new_name_records_a_rename_before_the_add(self):
        resp = self._assign(document_name='annual labs')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._activities(), [
            ('Renamed document: CBC, CMP -> annual labs', None, self.physician.id),
            ('Added document: annual labs', None, self.physician.id),
        ])
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'annual labs')

    def test_unchanged_name_records_no_rename(self):
        self._assign(document_name='CBC, CMP')
        self.assertEqual(
            [a for a, _, _ in self._activities()], ['Added document: CBC, CMP'])

    def test_omitted_name_records_no_rename(self):
        self._assign()
        self.assertEqual(
            [a for a, _, _ in self._activities()], ['Added document: CBC, CMP'])

    def test_blank_previous_name_reads_as_document(self):
        Document.objects.filter(id=self.doc.id).update(document_name='')
        self._assign(document_name='echo')
        self.assertEqual(
            [a for a, _, _ in self._activities()],
            ['Renamed document: document -> echo', 'Added document: echo'])

    def test_refused_assign_records_nothing(self):
        from django.utils import timezone
        other = User.objects.create_user(username='arename_other', password='x')
        UserProfile.objects.create(user=other, role='physician')
        Document.objects.filter(id=self.doc.id).update(
            claimed_by=other, claimed_at=timezone.now())
        resp = self._assign(document_name='annual labs')
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self._activities(), [])


class StampCoverageSweepTests(TestCase):
    """Every mutating mobile endpoint must be accounted for in exactly one
    stamp bucket (PLAN_RETIRE_ROSTER_WALK_2026-07.md, Gap A / Step 2).

    With the roster walk retiring, PatientMutationStamp is the ONLY
    cross-machine change signal — an unstamped patient-scoped write is
    invisible to open charts until a manual refresh. This sweep turns
    "forgot the decorator on a new endpoint" into a red test instead of a
    clinic staleness report: a new URL pattern whose view is in no bucket
    fails test_every_view_is_accounted_for, forcing a human decision.

    Buckets:
      STAMPED      — carries @touches_patient_stamp, detected via the
                     decorator's `_touches_patient_stamp` marker (which
                     functools.wraps propagates through the outer
                     decorators to the URL callback).
      MANUAL_TOUCH — patient id isn't a URL kwarg; the view body calls
                     touch_patient_stamp itself. Each entry names its
                     dedicated stamp-movement test class, and the sweep
                     verifies both the call and the test class exist.
      ALLOWLIST    — accepts mutating methods but is deliberately
                     unstamped, with a one-line reason.
      GET_ONLY     — read-only; excluded from the sweep, and verified
                     read-only by source inspection (no `request.method`
                     comparison against a mutating verb).
    """

    MANUAL_TOUCH = {
        'mobile_unassigned_document_assign': 'MobileUnassignedDocumentAssignStampTests',
        'mobile_update_user': 'MobileUpdateUserStampTests',
        'mobile_fax_review_ready': 'FaxReviewStampTests',
        'mobile_fax_review_file': 'FaxReviewStampTests',
        'mobile_fax_review_send_back': 'FaxReviewStampTests',
        'mobile_fax_review_approve': 'FaxReviewStampTests',
        'mobile_document_undo_delete': 'DocumentUndoDeleteTests',
        'mobile_fax_review_set_aside': 'FaxReviewStampTests',
        'mobile_fax_review_pages': 'FaxReviewStampTests',
        'kiosk_submit': 'CheckInStampTests',
        'mobile_check_in_apply': 'CheckInStampTests',
        'mobile_check_in_file_unfinished': 'CheckInUnfinishedTests',
        'mobile_check_in_results': 'CheckInAwvReviewTests',
        'mobile_user_portrait_upload': 'UserPortraitUploadTests',
        'mobile_office_move_in': 'OfficeMoveInTests',
        'mobile_office_to_chart': 'OfficeToChartTests',
        'mobile_office_from_chart': 'OfficeFromChartTests',
        'mobile_update_label': 'OfflineCopyStampTests',
        # Stamps only when the import changed something (2026-12-04).
        'mobile_registration_openemr': 'RegistrationOpenEMRStampTests',
    }

    ALLOWLIST = {
        'mobile_register': 'account creation — no chart data to signal',
        'mobile_login': 'session auth, not chart data',
        'mobile_change_password': 'credentials, not chart data',
        'mobile_staff_set_password': 'credentials, not chart data (audited via profile_edits)',
        'mobile_toggle_patient_active': 'roster/PatientController state, not chart contents',
        'mobile_team_assign': 'team membership, not patient chart data',
        'mobile_team_unassign': 'team membership, not patient chart data',
        'mobile_upload_signature': 'staff profile asset, not chart data',
        'mobile_upload_unassigned_document': 'team pool row, patient-unbound until assign (which stamps)',
        'mobile_unassigned_document_claim': 'pool claim state, patient-unbound',
        'mobile_unassigned_document_claim_heartbeat': 'pool claim state, patient-unbound',
        'mobile_unassigned_document_release': 'pool claim state, patient-unbound',
        'mobile_unassigned_document_delete': 'pool row never belonged to a patient (also PATCH: renames the pool row)',
        'mobile_document_text': 'derived OCR index, excluded from patient_full by design; a stamp would trigger pulls that fetch nothing, and a backfill would bump once per document. Liveness via document-texts refetch on search (2026-08-17)',
        'mobile_openemr_patient_link': 'cross-system link, not part of patient_full; the app reads it fresh on every ⌃O and check-in sheet (2026-11-03). Removing or replacing a link touches the stamp itself when it forgets registration rows (RegistrationOpenEMRLinkTests, 2026-12-04)',
        'mobile_fax_recipients': 'practice fax directory, not chart data',
        'mobile_fax_recipient': 'practice fax directory, not chart data',
        'mobile_fax_sets': 'practice fax directory (named groups of its entries), not chart data',
        'mobile_fax_set': 'practice fax directory (named groups of its entries), not chart data',
        'mobile_common_problems': 'practice common-problem list (quick adds), not chart data',
        'mobile_common_problem': 'practice common-problem list (quick adds), not chart data',
        'mobile_fax_import': 'practice fax directory, not chart data',
        'mobile_fax_inbox_check': 'files received faxes into the team pool, patient-unbound until assign (which stamps)',
        'mobile_fax_review_restore': 'an Office (or set-aside) document returns to the team pool, patient-unbound',
        'mobile_fax_review_later': 'retired; moves a pool fax to the Office list, patient-unbound (pool only)',
        'mobile_office_upload': 'a document straight into the Office list, which is on no chart',
        'mobile_inbox_read_next': 'a lease on a pool document, patient-unbound',
        'mobile_inbox_read': 'pool document text and match rows; a chart refreshes its chip on its own',
        'mobile_office_document': 'renames or deletes an Office document, which is on no chart',
        'mobile_office_to_unassigned': 'an Office document returns to the team pool, patient-unbound until assign (which stamps)',
        'mobile_office_hand': 'Office hand-offs, not chart data',
        'mobile_office_handoff_seen': 'Office hand-offs, not chart data',
        'mobile_office_handoff_done': 'Office hand-offs, not chart data',
        'mobile_office_handoff_remove': 'Office hand-offs, not chart data',
        'mobile_office_edit': 'edits an Office document, which is on no chart',
        'mobile_office_restore': 'restores a version of an Office document, which is on no chart',
        'mobile_office_fax': 'faxes an Office document out, not chart data',
        'mobile_create_label': 'global label catalog, not patient-scoped',
        'mobile_batch_events': 'analytics sink, not chart data',
        'mobile_batch_errors': 'error-report sink, not chart data',
        'kiosk_pair': 'check-in iPad pairing, not chart data',
        'kiosk_verify': 'check-in session state; nothing reaches the chart until submit (which stamps)',
        'kiosk_photo': 'held on the check-in session; reaches the chart only through apply (which stamps)',
        'kiosk_abandon': 'check-in session state, nothing filed',
        'kiosk_pause': 'check-in session state (paused, answers held on the session), nothing filed',
        'kiosk_resume': 'check-in session state, nothing filed',
        'kiosk_draft': 'answers so far, held on the check-in session; nothing reaches the chart until submit (which stamps)',
        'kiosk_drawing': 'a drawing held on the check-in session; filed with the form at submit (which stamps)',
        'mobile_check_in_devices': 'check-in iPad list, not chart data',
        'mobile_check_in_device_pairing_code': 'check-in iPad pairing, not chart data',
        'mobile_check_in_device_remove': 'check-in iPad state, not chart data',
        'mobile_check_in_send': 'check-in session state; nothing reaches the chart until submit (which stamps)',
        'mobile_check_in_cancel': 'check-in session state, nothing filed',
        'mobile_check_in_pause': 'check-in session state, nothing filed',
        'mobile_check_in_resume': 'check-in session state, nothing filed',
    }

    GET_ONLY = {
        'mobile_healthz',
        'mobile_patients',
        'mobile_team',
        'mobile_team_assignments',
        'mobile_patient_full',
        'mobile_patient_changed',
        'mobile_encounter_audio',
        'mobile_document_file',
        'mobile_image_file',
        'mobile_signature_file',
        'mobile_unassigned_documents_list',
        'mobile_my_tagged_todos',
        'mobile_patient_document_texts',
        'mobile_observation_value_audit',
        'mobile_fax_transmissions',
        'mobile_fax_import_candidates',
        'mobile_fax_reviews',
        'mobile_fax_review',
        'mobile_patient_document_reviews',
        'mobile_fax_review_original',
        'mobile_document_edits',
        'mobile_document_before_edits',
        'mobile_office_documents',
        'mobile_patient_waiting_faxes',
        'mobile_office_edits',
        'mobile_office_before_edits',
        'mobile_untranscribed_encounters',
        'mobile_encounter_transcripts',
        'mobile_untimed_encounters',
        'mobile_encounter_transcript_timings',
        'mobile_todo_suggestions',
        'mobile_search_charts',
        'mobile_patient_search_text',
        'get_snomed_to_icd10',
        'kiosk_current',
        'mobile_check_in_sessions',
        'mobile_check_in_form_questions',
        'mobile_check_in_photo',
        'mobile_check_in_drawing',
        'mobile_portrait_file',
        'mobile_offline_charts',
        'mobile_offline_files',
        'mobile_offline_file_urls',
        'mobile_patient_screenings',
        # Registration (2026-12-03): what is on file, the changes list, a
        # blank form to print.
        'mobile_registration',
        'mobile_registration_changes',
        'mobile_registration_blank',
        'mobile_code_status',
    }

    @staticmethod
    def _mobile_view_callbacks():
        """Enumerate {view_name: callback} for every mobile_api URL pattern.
        functools.wraps preserves __name__ through the decorator stack."""
        from apps.mobile_api import urls as mobile_urls
        return {p.callback.__name__: p.callback for p in mobile_urls.urlpatterns}

    @classmethod
    def _buckets_for(cls, name, callback):
        """The detection logic under test: which buckets claim this view."""
        buckets = []
        if getattr(callback, '_touches_patient_stamp', False):
            buckets.append('STAMPED')
        if name in cls.MANUAL_TOUCH:
            buckets.append('MANUAL_TOUCH')
        if name in cls.ALLOWLIST:
            buckets.append('ALLOWLIST')
        if name in cls.GET_ONLY:
            buckets.append('GET_ONLY')
        return buckets

    def test_every_view_is_accounted_for(self):
        callbacks = self._mobile_view_callbacks()
        # Sanity bounds: a broken enumeration (or a route table that
        # silently stopped importing) must not pass as vacuously green.
        self.assertGreaterEqual(
            len(callbacks), 40,
            'mobile_api URL enumeration looks broken (too few views)')
        # Raised from 120 on 2026-11-18 (waiting faxes, chart fax), and from
        # 160 on 2026-12-03 (registration): the API outgrew it; the bound
        # only guards against a broken enumeration.
        self.assertLessEqual(len(callbacks), 200)

        unaccounted = []
        multi = []
        for name, cb in sorted(callbacks.items()):
            buckets = self._buckets_for(name, cb)
            if not buckets:
                unaccounted.append(name)
            elif len(buckets) > 1:
                multi.append((name, buckets))
        self.assertEqual(
            unaccounted, [],
            'New endpoint(s) with no stamp decision: %s. Every mutating '
            'mobile view must carry @touches_patient_stamp, call '
            'touch_patient_stamp manually (with a dedicated test, add to '
            'MANUAL_TOUCH), or be added to ALLOWLIST/GET_ONLY with a '
            'reason. See PLAN_RETIRE_ROSTER_WALK_2026-07.md Gap A.'
            % unaccounted)
        self.assertEqual(
            multi, [],
            'View(s) claimed by multiple buckets (fix the lists): %s' % multi)

    def test_stamped_count_proves_marker_propagation(self):
        # If functools.wraps ever stopped propagating the marker through
        # the outer decorators, STAMPED would collapse to zero and every
        # decorated view would land in `unaccounted`. This bound makes the
        # failure mode explicit.
        callbacks = self._mobile_view_callbacks()
        stamped = [n for n, cb in callbacks.items()
                   if getattr(cb, '_touches_patient_stamp', False)]
        self.assertGreaterEqual(
            len(stamped), 20,
            'Marker attribute not visible on URL callbacks — did an outer '
            'decorator stop using functools.wraps?')

    def test_get_only_views_are_actually_read_only(self):
        # A view parked in GET_ONLY must not accept a mutating method. If
        # one grows a POST/PATCH/PUT/DELETE branch, its source will compare
        # request.method against that verb — flag it out of GET_ONLY.
        callbacks = self._mobile_view_callbacks()
        verb_pattern = re.compile(
            r"request\.method[^\n]*(POST|PATCH|PUT|DELETE)")
        offenders = []
        for name in sorted(self.GET_ONLY):
            self.assertIn(
                name, callbacks,
                'GET_ONLY names a view not present in urls.py: %s' % name)
            src = inspect.getsource(inspect.unwrap(callbacks[name]))
            if verb_pattern.search(src):
                offenders.append(name)
        self.assertEqual(
            offenders, [],
            'GET_ONLY view(s) reference a mutating method — move them to '
            'STAMPED/MANUAL_TOUCH/ALLOWLIST: %s' % offenders)

    def test_manual_touch_views_call_stamp_and_have_dedicated_tests(self):
        callbacks = self._mobile_view_callbacks()
        module = sys.modules[__name__]
        for view_name, test_class_name in self.MANUAL_TOUCH.items():
            self.assertIn(view_name, callbacks)
            src = inspect.getsource(inspect.unwrap(callbacks[view_name]))
            self.assertRegex(
                src, r'touch_patient_stamps?\(',
                '%s is in MANUAL_TOUCH but its source has no '
                'touch_patient_stamp(s) call' % view_name)
            self.assertTrue(
                hasattr(module, test_class_name),
                'MANUAL_TOUCH names a missing test class: %s' % test_class_name)

    def test_sweep_flags_an_undeclared_mutating_view(self):
        # Meta-test of the detection logic: a mutating view with no marker
        # and no list entry must land in zero buckets (which the main sweep
        # reports as unaccounted). Guards against the classifier itself
        # rotting into always-true.
        def fake_mobile_view(request):
            if request.method != 'POST':
                return None
            return None
        self.assertEqual(self._buckets_for('fake_mobile_view', fake_mobile_view), [])

    def test_decorator_marker_survives_outer_wrapping(self):
        # The STAMPED bucket depends on the marker surviving @wraps layers.
        from django.views.decorators.csrf import csrf_exempt
        from apps.mobile_api.views import touches_patient_stamp

        @csrf_exempt
        @touches_patient_stamp
        def marker_probe(request, patient_id=None):
            return None

        self.assertTrue(getattr(marker_probe, '_touches_patient_stamp', False))


class MobileCreateObservationTests(TestCase):
    """Wave 2 (stranded rooming vitals): get-or-create observation endpoint.

    The server never had a create-observation endpoint — only create-VALUE —
    so vitals entered against a locally-seeded parent could never acquire a
    server identity and stranded silently on the entering machine
    (2026-07-09 incident). These tests are the Django half of the Wave-2
    spec matrix in BUGFIX_DOB_AND_ROOMING_VITALS_2026-07.md.
    """

    URL = '/api/patient/{}/observation'

    def setUp(self):
        self.physician = User.objects.create_user(
            username='obs_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='obs_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)

        self.stranger = User.objects.create_user(
            username='obs_stranger', password='pw12345678')
        UserProfile.objects.create(user=self.stranger, role='physician')

        self.client = Client()
        self.client.login(username='obs_doc', password='pw12345678')

    def _post(self, body, patient_id=None):
        return self.client.post(
            self.URL.format(patient_id or self.patient.id),
            data=json.dumps(body),
            content_type='application/json')

    # ---- resolution ----

    def test_resolves_existing_canonical_row_without_creating(self):
        existing = Observation.objects.create(
            subject=self.patient, name='Weight', code='29463-7')
        ObservationComponent.objects.create(
            observation=existing, name='Weight', component_code='29463-7')

        resp = self._post({'name': 'Weight', 'code': '29463-7'})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['id'], existing.id)
        self.assertFalse(body['created'])
        self.assertEqual(
            Observation.objects.filter(subject=self.patient).count(), 1)
        self.assertEqual(len(body['components']), 1)

    def test_creates_for_brand_new_patient_with_default_component(self):
        resp = self._post({'name': 'Weight', 'code': '29463-7'})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['created'])
        obs = Observation.objects.get(id=body['id'])
        self.assertEqual(obs.subject_id, self.patient.id)
        self.assertEqual(obs.code, '29463-7')
        self.assertEqual(obs.author_id, self.physician.id)
        # No components requested -> one default mirroring the parent, so
        # the caller always gets a pushable component id back.
        self.assertEqual(len(body['components']), 1)
        self.assertEqual(body['components'][0]['code'], '29463-7')

    def test_duplicate_rows_resolve_to_lowest_id(self):
        first = Observation.objects.create(
            subject=self.patient, name='Glucose', code='2345-7')
        Observation.objects.create(
            subject=self.patient, name='Glucose', code='2345-7')

        resp = self._post({'name': 'Glucose', 'code': '2345-7'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['id'], first.id)
        self.assertFalse(resp.json()['created'])

    def test_name_fallback_heals_code_onto_legacy_row(self):
        legacy = Observation.objects.create(
            subject=self.patient, name='Weight', code=None)

        resp = self._post({'name': 'weight', 'code': '29463-7'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['id'], legacy.id)
        legacy.refresh_from_db()
        self.assertEqual(legacy.code, '29463-7')

    # ---- ensure-components ----

    def test_ensure_components_on_component_less_legacy_bp(self):
        legacy = Observation.objects.create(
            subject=self.patient, name='Blood Pressure', code='85354-9')
        bp_components = [
            {'name': 'Systolic Blood Pressure', 'code': '8480-6'},
            {'name': 'Diastolic Blood Pressure', 'code': '8462-4'},
        ]

        resp = self._post({
            'name': 'Blood Pressure', 'code': '85354-9',
            'components': bp_components,
        })
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['id'], legacy.id)
        self.assertFalse(body['created'])
        self.assertEqual(len(body['components']), 2)
        codes = {c['code'] for c in body['components']}
        self.assertEqual(codes, {'8480-6', '8462-4'})

        # Idempotent retry: same request maps to the same component ids,
        # creates nothing new.
        first_ids = {c['code']: c['id'] for c in body['components']}
        resp2 = self._post({
            'name': 'Blood Pressure', 'code': '85354-9',
            'components': bp_components,
        })
        second_ids = {c['code']: c['id'] for c in resp2.json()['components']}
        self.assertEqual(first_ids, second_ids)
        self.assertEqual(legacy.observation_components.count(), 2)

    def test_component_matched_by_name_gets_code_healed(self):
        obs = Observation.objects.create(
            subject=self.patient, name='Blood Pressure', code='85354-9')
        ObservationComponent.objects.create(
            observation=obs, name='Systolic Blood Pressure',
            component_code=None)

        resp = self._post({
            'name': 'Blood Pressure', 'code': '85354-9',
            'components': [{'name': 'Systolic', 'code': '8480-6'}],
        })
        self.assertEqual(resp.status_code, 200)
        comps = resp.json()['components']
        self.assertEqual(len(comps), 1)
        self.assertEqual(comps[0]['code'], '8480-6')
        self.assertEqual(obs.observation_components.count(), 1)

    # ---- idempotency ----

    def test_client_uuid_retry_resolves_same_custom_row(self):
        uuid = '2f9d1f34-9df1-4d38-a184-2f0f6a9b0c11'
        resp1 = self._post({'name': 'Pain Score', 'client_uuid': uuid})
        resp2 = self._post({'name': 'Pain Score', 'client_uuid': uuid})
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp1.json()['id'], resp2.json()['id'])
        self.assertTrue(resp1.json()['created'])
        self.assertFalse(resp2.json()['created'])
        self.assertEqual(
            Observation.objects.filter(subject=self.patient).count(), 1)

    def test_client_uuid_never_resolves_across_patients(self):
        uuid = '3a1b2c4d-5e6f-4a08-9b1c-2d3e4f5a6b7c'
        other = User.objects.create_user(username='obs_pt2', password='unused')
        UserProfile.objects.create(user=other, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=other)
        Observation.objects.create(
            subject=other, name='Pain Score', client_uuid=uuid)

        resp = self._post({'name': 'Pain Score', 'client_uuid': uuid})
        self.assertEqual(resp.status_code, 404)

    # ---- gates + stamp ----

    def test_inaccessible_patient_404s(self):
        self.client.login(username='obs_stranger', password='pw12345678')
        resp = self._post({'name': 'Weight', 'code': '29463-7'})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(Observation.objects.count(), 0)

    def test_missing_name_400s_and_does_not_stamp(self):
        resp = self._post({'code': '29463-7'})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_successful_create_bumps_stamp(self):
        resp = self._post({'name': 'Weight', 'code': '29463-7'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())


class MobileCreateObservationConcurrencyTests(TransactionTestCase):
    """The brand-new-create race: two clients POST the same (patient, code)
    simultaneously. The patient-row select_for_update() must serialize them
    so exactly one row exists afterward — observation-row locks can't cover
    this case (no row to lock yet). TransactionTestCase because the race
    needs real commits across threads."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='race_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='race_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)

    def test_concurrent_double_post_yields_exactly_one_row(self):
        import threading
        from django.db import connections

        url = f'/api/patient/{self.patient.id}/observation'
        barrier = threading.Barrier(2)
        results = []

        def worker():
            try:
                c = Client()
                c.login(username='race_doc', password='pw12345678')
                barrier.wait(timeout=10)
                resp = c.post(
                    url,
                    data=json.dumps({'name': 'Weight', 'code': '29463-7'}),
                    content_type='application/json')
                results.append(resp.json())
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(results), 2)
        ids = {r['id'] for r in results}
        self.assertEqual(len(ids), 1, 'both callers must resolve to one row')
        self.assertEqual(
            Observation.objects.filter(
                subject=self.patient, code='29463-7').count(), 1)
        # Exactly one of the two callers performed the create.
        self.assertEqual(
            sorted(r['created'] for r in results), [False, True])


class MobileCreateObservationValueScopingTests(TestCase):
    """Wave 2 hardening: the value-create endpoint's component lookup is now
    scoped to the URL's patient. Previously a global component-id lookup —
    a value could land on a different patient's chart while the stamp
    decorator bumped the URL patient (cross-patient write + wrong change
    signal)."""

    def setUp(self):
        self.physician = User.objects.create_user(
            username='vscope_doc', password='pw12345678')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.patient = User.objects.create_user(
            username='vscope_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)
        self.other_patient = User.objects.create_user(
            username='vscope_pt2', password='unused')
        UserProfile.objects.create(user=self.other_patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.other_patient)

        obs = Observation.objects.create(
            subject=self.patient, name='Weight', code='29463-7')
        self.component = ObservationComponent.objects.create(
            observation=obs, name='Weight', component_code='29463-7')

        self.client = Client()
        self.client.login(username='vscope_doc', password='pw12345678')

    def _post_value(self, patient_id):
        return self.client.post(
            f'/api/patient/{patient_id}/observation/component/{self.component.id}/value',
            data=json.dumps({'value_quantity': 180}),
            content_type='application/json')

    def test_value_on_own_patient_component_succeeds(self):
        resp = self._post_value(self.patient.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            ObservationValue.objects.filter(component=self.component).count(), 1)

    def test_value_via_mismatched_patient_url_404s(self):
        resp = self._post_value(self.other_patient.id)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(ObservationValue.objects.count(), 0)
        # The wrong patient's stamp must not move either.
        self.assertFalse(
            PatientMutationStamp.objects.filter(
                patient=self.other_patient).exists())


class MobileUploadProblemImageRealFileTests(_RBACTestBase):
    """Round-trip with a REAL decodable JPEG (Track A Pillow-bump gate).

    The other image tests deliberately use fake bytes because the mobile
    upload path never decodes server-side (width/height arrive as client-
    supplied form fields). This test keeps one real image flowing
    upload -> storage -> media proxy -> Pillow decode, so a Pillow or
    storage upgrade that breaks real files cannot pass the suite on fake
    bytes alone.
    """

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='Lesion')
        self.url = f'/api/patient/{self.patient.id}/problem/{self.problem.id}/image'

    def test_real_jpeg_uploads_and_reads_back(self):
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new('RGB', (64, 48), (10, 120, 200)).save(buf, format='JPEG')
        jpeg_bytes = buf.getvalue()

        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self.url, data={
            'file': SimpleUploadedFile('real.jpg', jpeg_bytes, content_type='image/jpeg'),
            'client_uuid': '22222222-2222-2222-2222-222222222222',
            'file_name': 'real.jpg',
            'image_width': '64',
            'image_height': '48',
        })
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertTrue(data['created'])

        fetched = self.client.get(f"/api/media/image/{data['id']}")
        self.assertEqual(fetched.status_code, 200)
        body = (b''.join(fetched.streaming_content)
                if fetched.streaming else fetched.content)
        self.assertEqual(body, jpeg_bytes)

        img = Image.open(io.BytesIO(body))
        img.load()
        self.assertEqual(img.size, (64, 48))
        self.assertEqual(img.format, 'JPEG')


class MobileObservationValueIdempotencyTests(_RBACTestBase):
    """client_uuid on value-create (build 37+ clients send the value's
    syncID): a retried create returns the existing row instead of minting a
    duplicate clinical reading. Migration 0182."""

    def setUp(self):
        super().setUp()
        self.observation = Observation.objects.create(
            subject=self.patient, name='weight', code='3141-9')
        self.component = ObservationComponent.objects.create(
            observation=self.observation, name='weight', component_code='3141-9')
        self.url = (f'/api/patient/{self.patient.id}/observation/'
                    f'component/{self.component.id}/value')
        self.assertTrue(self._login(self.attending))

    def _post(self, body):
        return self.client.post(
            self.url, data=json.dumps(body), content_type='application/json')

    def test_same_client_uuid_returns_existing_row(self):
        uuid_str = '33333333-3333-3333-3333-333333333333'
        first = self._post({'value_quantity': 155, 'client_uuid': uuid_str})
        self.assertEqual(first.status_code, 200)
        first_body = json.loads(first.content)
        self.assertTrue(first_body['created'])

        retry = self._post({'value_quantity': 155, 'client_uuid': uuid_str})
        self.assertEqual(retry.status_code, 200)
        retry_body = json.loads(retry.content)
        self.assertEqual(retry_body['id'], first_body['id'])
        self.assertFalse(retry_body['created'])
        self.assertEqual(
            ObservationValue.objects.filter(component=self.component).count(), 1)

    def test_distinct_client_uuids_create_distinct_rows(self):
        self._post({'value_quantity': 1,
                    'client_uuid': '44444444-4444-4444-4444-444444444444'})
        self._post({'value_quantity': 2,
                    'client_uuid': '55555555-5555-5555-5555-555555555555'})
        self.assertEqual(
            ObservationValue.objects.filter(component=self.component).count(), 2)

    def test_missing_or_garbage_client_uuid_keeps_legacy_create_behavior(self):
        self._post({'value_quantity': 1})
        self._post({'value_quantity': 1})
        self._post({'value_quantity': 1, 'client_uuid': 'not-a-uuid'})
        self.assertEqual(
            ObservationValue.objects.filter(component=self.component).count(), 3)


class RootServesNoLegacyShellTests(TestCase):
    """Track B1 (2026-07-17): the root URL must never again serve the EOL
    AngularJS shell (unauthenticated, 168 open advisories) nor redirect into
    the retired legacy web app."""

    def test_root_is_minimal_json_for_anonymous(self):
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp['Content-Type'], 'application/json')
        self.assertEqual(json.loads(resp.content)['service'], 'smallbrain-api')

    def test_root_does_not_redirect_authenticated_users_to_legacy_app(self):
        from django.contrib.auth.models import User as AuthUser
        AuthUser.objects.create_user(username='rootprobe', password='top_secret')
        self.client.login(username='rootprobe', password='top_secret')
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content)['service'], 'smallbrain-api')


class MobilePatientChangedDiscriminatorTests(_RBACTestBase):
    """Step 0.7 (roster-walk plan): patient-level denial on /changed is 403,
    NEVER 404 — the client's poll kill switch keys on 404/410 to detect the
    route being disabled server-side, and one inaccessible patient must not
    silently kill polling for the whole session."""

    def test_no_access_is_403_not_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.get(f'/api/patient/{self.patient.id}/changed')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(
            json.loads(resp.content)['error'], 'patient_unavailable')

    def test_nonexistent_patient_is_also_403(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/patient/999999/changed')
        self.assertEqual(resp.status_code, 403)

    def test_attending_still_gets_check_response(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(f'/api/patient/{self.patient.id}/changed')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['changed'])


class MobileRegisterControllerTests(TestCase):
    """mobile_register: controller-at-creation (Cluster B1), client_uuid
    idempotency, same-person guard, and demographics-at-creation
    (PLAN_PATIENT_ACCESS_AND_DECODE_2026-07)."""

    URL = '/api/register/'

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_reg', password='top_secret',
            email='doc_reg@example.com',
            first_name='James', last_name='TestRyan')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.nurse = User.objects.create_user(
            username='nurse_reg', password='top_secret',
            email='nurse_reg@example.com')
        UserProfile.objects.create(user=self.nurse, role='nurse')
        PhysicianTeam.objects.create(physician=self.physician, member=self.nurse)
        self.client = Client()
        self.client.login(username='doc_reg', password='top_secret')

    def _post(self, **body):
        return self.client.post(self.URL, data=json.dumps(body),
                                content_type='application/json')

    # ---- controller-at-creation ----

    def test_patient_create_creates_controller_old_client(self):
        # No client_uuid — the <= build-39 request shape. The only new
        # behavior on this path is the controller row.
        resp = self._post(username='newpt1', password='pw', role='patient',
                          first_name='New', last_name='Patient')
        self.assertEqual(resp.status_code, 200)
        pid = resp.json()['id']
        self.assertTrue(PatientController.objects.filter(
            patient_id=pid, physician=self.physician).exists())

    def test_staff_create_gets_no_controller(self):
        resp = self._post(username='newsec1', password='pw', role='secretary')
        self.assertEqual(resp.status_code, 200)
        sid = resp.json()['id']
        self.assertFalse(
            PatientController.objects.filter(patient_id=sid).exists())

    def test_nonphysician_caller_defaults_to_team_leader(self):
        self.client.logout()
        self.client.login(username='nurse_reg', password='top_secret')
        resp = self._post(username='newpt2', password='pw', role='patient',
                          first_name='Second', last_name='Patient')
        self.assertEqual(resp.status_code, 200)
        pc = PatientController.objects.get(patient_id=resp.json()['id'])
        self.assertEqual(pc.physician_id, self.physician.id)

    def test_dormant_second_physician_does_not_break_default(self):
        # A physician with no PhysicianTeam (the dormant prod account
        # shape, id 552) must not make the smart default ambiguous.
        dormant = User.objects.create_user(username='dormant_doc', password='pw')
        UserProfile.objects.create(user=dormant, role='physician')
        self.client.logout()
        self.client.login(username='nurse_reg', password='top_secret')
        resp = self._post(username='newpt3', password='pw', role='patient',
                          first_name='Third', last_name='Patient')
        self.assertEqual(resp.status_code, 200)
        pc = PatientController.objects.get(patient_id=resp.json()['id'])
        self.assertEqual(pc.physician_id, self.physician.id)

    def test_two_team_leading_physicians_requires_explicit_id(self):
        doc2 = User.objects.create_user(username='doc2_reg', password='pw')
        UserProfile.objects.create(user=doc2, role='physician')
        member2 = User.objects.create_user(username='m2_reg', password='pw')
        UserProfile.objects.create(user=member2, role='nurse')
        PhysicianTeam.objects.create(physician=doc2, member=member2)
        self.client.logout()
        self.client.login(username='nurse_reg', password='top_secret')
        resp = self._post(username='newpt4', password='pw', role='patient')
        self.assertEqual(resp.status_code, 400)
        resp = self._post(username='newpt4', password='pw', role='patient',
                          physician_id=doc2.id)
        self.assertEqual(resp.status_code, 200)
        pc = PatientController.objects.get(patient_id=resp.json()['id'])
        self.assertEqual(pc.physician_id, doc2.id)

    def test_invalid_physician_id_400(self):
        resp = self._post(username='newpt5', password='pw', role='patient',
                          physician_id=self.nurse.id)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(User.objects.filter(username='newpt5').exists())

    # ---- client_uuid idempotency ----

    def test_client_uuid_retry_returns_existing(self):
        cu = '11111111-2222-3333-4444-555555555555'
        first = self._post(username='retrypt', password='pw', role='patient',
                           first_name='Retry', last_name='Case',
                           client_uuid=cu)
        self.assertEqual(first.status_code, 200)
        pid = first.json()['id']
        second = self._post(username='retrypt', password='pw', role='patient',
                            first_name='Retry', last_name='Case',
                            client_uuid=cu)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['id'], pid)
        self.assertTrue(second.json().get('already_existed'))
        self.assertEqual(User.objects.filter(username='retrypt').count(), 1)
        self.assertEqual(
            PatientController.objects.filter(patient_id=pid).count(), 1)

    def test_client_uuid_replay_heals_missing_controller(self):
        cu = '99999999-8888-7777-6666-555555555555'
        first = self._post(username='healpt', password='pw', role='patient',
                           first_name='Heal', last_name='Case',
                           client_uuid=cu)
        pid = first.json()['id']
        PatientController.objects.filter(patient_id=pid).delete()
        second = self._post(username='healpt', password='pw', role='patient',
                            first_name='Heal', last_name='Case',
                            client_uuid=cu)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(PatientController.objects.filter(
            patient_id=pid, physician=self.physician).exists())

    def test_invalid_client_uuid_400(self):
        resp = self._post(username='badpt', password='pw', role='patient',
                          client_uuid='not-a-uuid')
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(User.objects.filter(username='badpt').exists())

    # ---- same-person guard ----

    def test_duplicate_person_409_for_new_client(self):
        existing = User.objects.create_user(
            username='abbutler_t', password='pw',
            first_name='Abby', last_name='Butler')
        UserProfile.objects.create(user=existing, role='patient')
        resp = self._post(username='AbbyButler_t', password='pw',
                          role='patient',
                          first_name='abby', last_name='BUTLER',
                          client_uuid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')
        self.assertEqual(resp.status_code, 409)
        data = resp.json()
        self.assertEqual(data.get('error'), 'duplicate_person')
        self.assertEqual(data.get('existing_patient_id'), existing.id)
        self.assertFalse(User.objects.filter(username='AbbyButler_t').exists())

    def test_duplicate_person_force_overrides(self):
        existing = User.objects.create_user(
            username='dupbase', password='pw',
            first_name='Dup', last_name='Person')
        UserProfile.objects.create(user=existing, role='patient')
        resp = self._post(username='dupforce', password='pw', role='patient',
                          first_name='Dup', last_name='Person',
                          client_uuid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0001',
                          force_duplicate_person=True)
        self.assertEqual(resp.status_code, 200)

    def test_duplicate_person_not_checked_for_old_client(self):
        # No client_uuid -> legacy request shape -> behavior unchanged.
        existing = User.objects.create_user(
            username='oldbase', password='pw',
            first_name='Old', last_name='Client')
        UserProfile.objects.create(user=existing, role='patient')
        resp = self._post(username='oldclient2', password='pw',
                          role='patient',
                          first_name='Old', last_name='Client')
        self.assertEqual(resp.status_code, 200)

    def test_same_staff_name_does_not_block_patient(self):
        # Guard matches role='patient' rows only: a staff member's name
        # must not block a patient who shares it.
        resp = self._post(username='jamespt', password='pw', role='patient',
                          first_name='James', last_name='TestRyan',
                          client_uuid='aaaaaaaa-bbbb-cccc-dddd-eeeeeeee0002')
        self.assertEqual(resp.status_code, 200)

    # ---- demographics at creation ----

    def test_dob_canonized_to_detroit_midnight(self):
        import zoneinfo
        resp = self._post(username='dobpt', password='pw', role='patient',
                          first_name='Dob', last_name='Case',
                          date_of_birth='1980-06-15')
        self.assertEqual(resp.status_code, 200)
        prof = UserProfile.objects.get(user_id=resp.json()['id'])
        self.assertIsNotNone(prof.date_of_birth)
        local = prof.date_of_birth.astimezone(
            zoneinfo.ZoneInfo('America/Detroit'))
        self.assertEqual((local.year, local.month, local.day), (1980, 6, 15))
        self.assertEqual((local.hour, local.minute), (0, 0))

    def test_invalid_dob_400_creates_nothing(self):
        resp = self._post(username='baddob', password='pw', role='patient',
                          date_of_birth='junk')
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(User.objects.filter(username='baddob').exists())

    def test_sex_and_phone_stored(self):
        resp = self._post(username='demopt', password='pw', role='patient',
                          first_name='Demo', last_name='Fields',
                          sex='female', phone='555-0100')
        self.assertEqual(resp.status_code, 200)
        prof = UserProfile.objects.get(user_id=resp.json()['id'])
        self.assertEqual(prof.sex, 'female')
        self.assertEqual(prof.phone_number, '555-0100')

    # ---- unchanged legacy guarantees ----

    def test_username_conflict_still_409(self):
        self._post(username='dupu', password='pw', role='patient')
        resp = self._post(username='dupu', password='pw', role='patient')
        self.assertEqual(resp.status_code, 409)

    def test_unauthenticated_401(self):
        self.client.logout()
        resp = self._post(username='nobody', password='pw')
        self.assertEqual(resp.status_code, 401)


class MobileMarkTaggedTodoViewedTests(TestCase):
    """POST /api/patient/<pid>/tagged-todo/<tagged_id>/viewed.

    First mobile write path for TaggedToDoOrder.status (2026-08): only the
    0 -> 1 transition writes, authorization is row ownership, and the URL's
    patient_id must match the row's todo so @touches_patient_stamp can't
    bump a chart the write didn't touch.
    """

    def setUp(self):
        self.nurse = User.objects.create_user(
            username='nurse_v', password='top_secret',
            email='nurse_v@example.com',
        )
        self.other_staff = User.objects.create_user(
            username='doc_v', password='top_secret',
            email='doc_v@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_v', password='unused',
            email='pt_v@example.com',
        )
        self.other_patient = User.objects.create_user(
            username='pt_v2', password='unused',
            email='pt_v2@example.com',
        )
        self.todo = ToDo.objects.create(
            todo='process the requisition', patient=self.patient)
        self.tag = TaggedToDoOrder.objects.create(
            todo=self.todo, user=self.nurse, status=0)

        self.client = Client()
        self.client.login(username='nurse_v', password='top_secret')

    def _url(self, patient_id=None, tagged_id=None):
        pid = patient_id if patient_id is not None else self.patient.id
        tid = tagged_id if tagged_id is not None else self.tag.id
        return f'/api/patient/{pid}/tagged-todo/{tid}/viewed'

    # ---- success path ----

    def test_post_marks_new_row_viewed_and_bumps_stamp(self):
        resp = self.client.post(self._url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertTrue(data['updated'])
        self.assertEqual(data['status'], 1)
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.status, 1)
        # Patient-scoped write => change signal for open charts.
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_repeat_post_is_idempotent_noop(self):
        self.tag.status = 1
        self.tag.save(update_fields=['status'])
        resp = self.client.post(self._url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['success'])
        self.assertFalse(data['updated'])
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.status, 1)

    def test_legacy_completed_status_never_downgraded(self):
        self.tag.status = 2
        self.tag.save(update_fields=['status'])
        resp = self.client.post(self._url())
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertFalse(data['updated'])
        self.assertEqual(data['status'], 2)
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.status, 2)

    # ---- authorization / scoping ----

    def test_another_users_row_404s(self):
        other_tag = TaggedToDoOrder.objects.create(
            todo=self.todo, user=self.other_staff, status=0)
        resp = self.client.post(self._url(tagged_id=other_tag.id))
        self.assertEqual(resp.status_code, 404)
        other_tag.refresh_from_db()
        self.assertEqual(other_tag.status, 0)

    def test_mismatched_patient_404s_and_never_stamps(self):
        resp = self.client.post(self._url(patient_id=self.other_patient.id))
        self.assertEqual(resp.status_code, 404)
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.status, 0)
        # 4xx => the decorator must not bump the (wrong) URL patient.
        self.assertFalse(
            PatientMutationStamp.objects.filter(patient=self.other_patient).exists())

    def test_get_405s(self):
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 405)
        self.tag.refresh_from_db()
        self.assertEqual(self.tag.status, 0)


class MobileLogTodoRequisitionOutputTests(_RBACTestBase):
    """POST /api/patient/<pid>/todo/<id>/log-print and .../log-download.

    One TodoActivity row per order that left the app on a requisition, so
    the todo's Activity list can say it was printed or downloaded. The two
    routes share everything but the verb (2026-10-09); before that only the
    print was recorded, and it had no tests.
    """

    def setUp(self):
        super().setUp()
        self.attending.first_name = 'Ada'
        self.attending.last_name = 'Attending'
        self.attending.save()
        self.todo = ToDo.objects.create(todo='cbc, cmp', patient=self.patient)
        self.other_todo = ToDo.objects.create(
            todo='lipid panel', patient=self.other_patient)
        self._login(self.team_nurse)

    def _url(self, kind, patient_id=None, todo_id=None):
        pid = patient_id if patient_id is not None else self.patient.id
        tid = todo_id if todo_id is not None else self.todo.id
        return f'/api/patient/{pid}/todo/{tid}/log-{kind}'

    def _post(self, kind, body=None, **kwargs):
        return self.client.post(
            self._url(kind, **kwargs),
            data=json.dumps(body or {}),
            content_type='application/json',
        )

    def _activities(self, todo=None):
        return list(
            TodoActivity.objects.filter(todo=todo or self.todo)
            .order_by('id').values_list('activity', flat=True))

    # ---- wording ----

    def test_print_names_the_signing_provider(self):
        resp = self._post('print', {'provider_id': self.attending.id})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])
        self.assertEqual(
            self._activities(),
            ['Printed requisition signed by Ada Attending'])

    def test_download_names_the_signing_provider(self):
        resp = self._post('download', {'provider_id': self.attending.id})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)['success'])
        self.assertEqual(
            self._activities(),
            ['Downloaded requisition signed by Ada Attending'])

    def test_without_a_provider_the_row_is_the_bare_verb(self):
        self.assertEqual(self._post('print').status_code, 200)
        self.assertEqual(self._post('download').status_code, 200)
        self.assertEqual(
            self._activities(),
            ['Printed requisition', 'Downloaded requisition'])

    def test_unknown_or_garbage_provider_falls_back_to_the_bare_verb(self):
        self.assertEqual(
            self._post('download', {'provider_id': 987654321}).status_code, 200)
        self.assertEqual(
            self._post('download', {'provider_id': 'nope'}).status_code, 200)
        self.assertEqual(
            self._activities(),
            ['Downloaded requisition', 'Downloaded requisition'])

    def test_the_route_decides_the_verb_not_the_body(self):
        # A body can't turn one into the other: an older server has no
        # download route at all, so a download there is a 404, never a
        # "Printed" row.
        self._post('download', {'kind': 'print', 'verb': 'Printed'})
        self._post('print', {'kind': 'download', 'verb': 'Downloaded'})
        self.assertEqual(
            self._activities(),
            ['Downloaded requisition', 'Printed requisition'])

    # ---- who did it, and where it shows ----

    def test_the_row_is_authored_by_the_caller_not_the_provider(self):
        self._post('download', {'provider_id': self.attending.id})
        row = TodoActivity.objects.get(todo=self.todo)
        self.assertEqual(row.author, self.team_nurse)

    def test_rows_reach_patient_full_where_the_app_reads_them(self):
        self._post('print', {'provider_id': self.attending.id})
        self._post('download', {'provider_id': self.attending.id})
        resp = self.client.get(f'/api/patient/{self.patient.id}/full')
        self.assertEqual(resp.status_code, 200)
        rows = [a for a in json.loads(resp.content)['todo_activities']
                if a['todo_id'] == self.todo.id]
        self.assertEqual(
            sorted(a['activity'] for a in rows),
            ['Downloaded requisition signed by Ada Attending',
             'Printed requisition signed by Ada Attending'])

    def test_both_routes_bump_the_patient_stamp(self):
        for kind in ('print', 'download'):
            PatientMutationStamp.objects.filter(patient=self.patient).delete()
            self.assertEqual(self._post(kind).status_code, 200)
            self.assertTrue(
                PatientMutationStamp.objects.filter(patient=self.patient).exists(),
                kind)

    # ---- authorization / scoping ----

    def test_a_caller_without_access_404s_and_writes_nothing(self):
        self.client.logout()
        self._login(self.stranger_nurse)
        for kind in ('print', 'download'):
            self.assertEqual(self._post(kind).status_code, 404, kind)
        self.assertEqual(self._activities(), [])
        self.assertFalse(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_another_patients_todo_404s_and_writes_nothing(self):
        for kind in ('print', 'download'):
            resp = self._post(kind, todo_id=self.other_todo.id)
            self.assertEqual(resp.status_code, 404, kind)
        self.assertEqual(self._activities(self.other_todo), [])

    def test_get_405s_and_writes_nothing(self):
        for kind in ('print', 'download'):
            self.assertEqual(self.client.get(self._url(kind)).status_code, 405, kind)
        self.assertEqual(self._activities(), [])

    def test_anonymous_callers_are_turned_away(self):
        self.client.logout()
        for kind in ('print', 'download'):
            resp = self._post(kind)
            self.assertNotEqual(resp.status_code, 200, kind)
        self.assertEqual(self._activities(), [])


class MobileTodoActivityLogTests(_RBACTestBase):
    """What a todo's Activity list holds — one row for every change to the
    todo that reaches the server, written by the endpoint that made it.

    The whole list is pinned here (2026-10-09) because the app shows it as
    the todo's history and nothing else did: the create, rename, status,
    comment and member rows had no tests, and a changed due date, a move to
    another problem and an attached or removed document wrote no row at all
    (the legacy web logged the due date and attachments; the mobile
    endpoints had dropped them).
    """

    def setUp(self):
        super().setUp()
        self.team_nurse.first_name = 'Nia'
        self.team_nurse.last_name = 'Nurse'
        self.team_nurse.save()
        self.attending.first_name = 'Ada'
        self.attending.last_name = 'Attending'
        self.attending.save()
        self.htn = Problem.objects.create(patient=self.patient, problem_name='Hypertension')
        self.dm = Problem.objects.create(patient=self.patient, problem_name='Diabetes')
        self.todo = ToDo.objects.create(
            todo='cbc, cmp', patient=self.patient, problem=self.htn, user=self.attending)
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('echo.pdf', b'fake-pdf', content_type='application/pdf'),
            document_name='echo report',
            author=self.attending,
            patient=self.patient,
        )
        self._login(self.attending)

    # ---- helpers ----

    def _todo_url(self, suffix=''):
        return f'/api/patient/{self.patient.id}/todo/{self.todo.id}{suffix}'

    def _update(self, **fields):
        resp = self.client.post(
            self._todo_url(), data=json.dumps(fields), content_type='application/json')
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp

    def _doc_link_url(self):
        return (f'/api/patient/{self.patient.id}/document/{self.doc.id}'
                f'/link/todo/{self.todo.id}')

    def _log(self, todo=None):
        return list(
            TodoActivity.objects.filter(todo=todo or self.todo)
            .order_by('id').values_list('activity', flat=True))

    # ---- the whole story ----

    def test_a_todos_life_reads_back_in_order(self):
        resp = self.client.post(
            f'/api/patient/{self.patient.id}/todo',
            data=json.dumps({'todo': 'echocardiogram', 'problem_id': self.htn.id}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.todo = ToDo.objects.get(id=json.loads(resp.content)['id'])

        self._update(todo='echocardiogram, with contrast')
        self._update(due_date='2032-08-01T04:00:00.000Z')
        self._update(problem_id=self.dm.id)
        self.client.post(
            self._todo_url('/member'), data=json.dumps({'user_id': self.team_nurse.id}),
            content_type='application/json')
        resp = self.client.post(
            self._todo_url('/comment'), data=json.dumps({'comment': 'scheduled for Tuesday'}),
            content_type='application/json')
        comment_id = json.loads(resp.content)['id']
        self.client.post(
            self._todo_url(f'/comment/{comment_id}'),
            data=json.dumps({'comment': 'scheduled for Wednesday'}),
            content_type='application/json')
        self.client.post(self._doc_link_url())
        self.client.post(
            self._todo_url('/log-print'), data=json.dumps({'provider_id': self.attending.id}),
            content_type='application/json')
        self.client.post(
            self._todo_url('/log-download'), data=json.dumps({'provider_id': self.attending.id}),
            content_type='application/json')
        self.client.delete(self._doc_link_url())
        self.client.delete(self._todo_url(f'/member/{self.team_nurse.id}'))
        self._update(due_date=None)
        self._update(accomplished=True)

        self.assertEqual(self._log(), [
            'Added todo: echocardiogram',
            'Todo name changed from "echocardiogram" to "echocardiogram, with contrast"',
            'Changed due date to Aug 1, 2032',
            'Moved from problem "Hypertension" to problem "Diabetes"',
            'Tagged Nia Nurse',
            'Added comment',
            'Edited comment',
            'Linked document: echo report',
            'Printed requisition signed by Ada Attending',
            'Downloaded requisition signed by Ada Attending',
            'Unlinked document: echo report',
            'Untagged Nia Nurse',
            'Removed due date',
            'Updated status to accomplished',
        ])
        # The sentence `backfill_todo_accomplished_at` reads completion times
        # from: if this wording changes, that command must change with it.
        from emr.management.commands.backfill_todo_accomplished_at import DONE_ACTIVITIES
        self.assertIn(self._log()[-1], DONE_ACTIVITIES)
        # Every row names who did it, and reaches the app through patient_full.
        self.assertEqual(
            set(TodoActivity.objects.filter(todo=self.todo).values_list('author_id', flat=True)),
            {self.attending.id})
        full = json.loads(self.client.get(f'/api/patient/{self.patient.id}/full').content)
        sent = [a['activity'] for a in full['todo_activities'] if a['todo_id'] == self.todo.id]
        self.assertEqual(sorted(sent), sorted(self._log()))

    # ---- text ----

    def test_resending_the_same_text_writes_nothing(self):
        self._update(todo='cbc, cmp')
        self.assertEqual(self._log(), [])

    # ---- due date ----

    def test_due_date_set_changed_and_removed(self):
        self._update(due_date='2032-08-01T04:00:00.000Z')
        self._update(due_date='2032-09-01T04:00:00.000Z')
        self._update(due_date=None)
        self.assertEqual(self._log(), [
            'Changed due date to Aug 1, 2032',
            'Changed due date to Sep 1, 2032',
            'Removed due date',
        ])

    def test_the_same_due_day_resent_writes_nothing(self):
        # The app sends the due date with EVERY edit of the todo. The same
        # day again — to the millisecond or at another hour — is no change.
        self._update(due_date='2032-08-01T04:00:00.000Z')
        self._update(due_date='2032-08-01T04:00:00.000Z', todo='cbc, cmp, lipids')
        self._update(due_date='2032-08-01T16:30:00.000Z')
        self._update(order=7)
        self.assertEqual(self._log(), [
            'Changed due date to Aug 1, 2032',
            'Todo name changed from "cbc, cmp" to "cbc, cmp, lipids"',
        ])

    def test_the_due_day_is_the_clinics_day_not_utc(self):
        # 02:00 UTC on Aug 1 is still July 31 in Detroit.
        self._update(due_date='2032-08-01T02:00:00.000Z')
        self.assertEqual(self._log(), ['Changed due date to Jul 31, 2032'])

    def test_no_due_date_stays_silent(self):
        self._update(due_date=None)
        self._update(todo='cbc, cmp, lipids')   # key absent
        self.assertEqual(
            self._log(), ['Todo name changed from "cbc, cmp" to "cbc, cmp, lipids"'])

    # ---- problem ----

    def test_resending_the_same_problem_writes_nothing(self):
        # The app sends problem_id with every edit too.
        self._update(problem_id=self.htn.id, todo='cbc, cmp, lipids')
        self.assertEqual(
            self._log(), ['Todo name changed from "cbc, cmp" to "cbc, cmp, lipids"'])

    def test_first_link_and_unlink_have_their_own_words(self):
        orphan = ToDo.objects.create(todo='old order', patient=self.patient)
        self.todo = orphan
        self._update(problem_id=self.dm.id)
        self._update(problem_id=None)
        self.assertEqual(self._log(), [
            'Linked to problem "Diabetes"',
            'Removed from problem "Diabetes"',
        ])

    def test_an_unknown_problem_id_changes_nothing_and_writes_nothing(self):
        self._update(problem_id=987654321)
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.problem_id, self.htn.id)
        self.assertEqual(self._log(), [])

    def test_another_charts_problem_is_refused_and_never_named(self):
        foreign = Problem.objects.create(
            patient=self.other_patient, problem_name='Somebody Else Secret')
        self._update(problem_id=foreign.id)
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.problem_id, self.htn.id)
        self.assertEqual(self._log(), [])

    def test_a_move_does_not_add_a_row_to_either_problems_timeline(self):
        before = ProblemActivity.objects.count()
        self._update(problem_id=self.dm.id)
        self.assertEqual(ProblemActivity.objects.count(), before)

    # ---- tags ----

    def test_tagging_twice_or_untagging_twice_writes_one_row_each(self):
        for _ in range(2):
            self.client.post(
                self._todo_url('/member'), data=json.dumps({'user_id': self.team_nurse.id}),
                content_type='application/json')
        for _ in range(2):
            self.client.delete(self._todo_url(f'/member/{self.team_nurse.id}'))
        self.assertEqual(
            self._log(), ['Tagged Nia Nurse', 'Untagged Nia Nurse'])

    # ---- documents ----

    def test_linking_twice_or_unlinking_twice_writes_one_row_each(self):
        for _ in range(2):
            self.assertEqual(self.client.post(self._doc_link_url()).status_code, 200)
        for _ in range(2):
            self.assertEqual(self.client.delete(self._doc_link_url()).status_code, 200)
        self.assertEqual(
            self._log(), ['Linked document: echo report', 'Unlinked document: echo report'])

    def test_the_problem_side_row_is_still_written(self):
        self.client.post(self._doc_link_url())
        self.assertEqual(
            list(ProblemActivity.objects.filter(problem=self.htn)
                 .values_list('activity', flat=True)),
            ['Linked document to todo: echo report'])

    def test_deleting_an_attached_document_says_so_on_each_todo(self):
        other = ToDo.objects.create(todo='follow-up visit', patient=self.patient, problem=self.htn)
        unrelated = ToDo.objects.create(todo='flu shot', patient=self.patient, problem=self.htn)
        DocumentTodo.objects.create(document=self.doc, todo=self.todo, author=self.attending)
        DocumentTodo.objects.create(document=self.doc, todo=other, author=self.attending)

        resp = self.client.delete(f'/api/patient/{self.patient.id}/document/{self.doc.id}')
        self.assertEqual(resp.status_code, 200, resp.content)

        self.assertEqual(self._log(), ['Removed document: echo report'])
        self.assertEqual(self._log(other), ['Removed document: echo report'])
        self.assertEqual(self._log(unrelated), [])

    # ---- deliberately silent ----

    def test_reordering_writes_nothing(self):
        self._update(order=3)
        self.assertEqual(self._log(), [])

    def test_a_refused_update_writes_nothing(self):
        self.client.logout()
        self._login(self.attending)
        resp = self.client.post(
            f'/api/patient/{self.other_patient.id}/todo/{self.todo.id}',
            data=json.dumps({'todo': 'x', 'due_date': '2032-08-01T04:00:00.000Z'}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._log(), [])


class MobileUpdateTodoCommentTests(_RBACTestBase):
    """PATCH /api/patient/<pid>/todo/<id>/comment/<comment_id>.

    The app has always let a comment be edited on screen; until 2026-10-09
    there was no route for the edit, so it stayed on the Mac that made it.
    """

    def setUp(self):
        super().setUp()
        self.attending.first_name = 'Ada'
        self.attending.last_name = 'Attending'
        self.attending.save()
        self.todo = ToDo.objects.create(todo='echocardiogram', patient=self.patient)
        self.other_todo = ToDo.objects.create(todo='cbc', patient=self.patient)
        self.comment = ToDoComment.objects.create(
            todo=self.todo, user=self.attending, comment='scheduled for Tuesday')
        # A fixed time in the past, so a restamp would show.
        self.written_at = timezone.now() - datetime.timedelta(days=3)
        ToDoComment.objects.filter(id=self.comment.id).update(datetime=self.written_at)
        self._login(self.team_nurse)

    def _url(self, patient_id=None, todo_id=None, comment_id=None):
        pid = patient_id if patient_id is not None else self.patient.id
        tid = todo_id if todo_id is not None else self.todo.id
        cid = comment_id if comment_id is not None else self.comment.id
        return f'/api/patient/{pid}/todo/{tid}/comment/{cid}'

    def _patch(self, text, **kwargs):
        return self.client.patch(
            self._url(**kwargs), data=json.dumps({'comment': text}),
            content_type='application/json')

    def _text(self):
        return ToDoComment.objects.get(id=self.comment.id).comment

    def _log(self):
        return list(TodoActivity.objects.filter(todo=self.todo)
                    .order_by('id').values_list('activity', flat=True))

    # ---- the edit ----

    def test_the_text_changes_and_the_todo_says_who_edited_it(self):
        resp = self._patch('  scheduled for Wednesday  ')
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(json.loads(resp.content), {'success': True, 'updated': True})
        self.assertEqual(self._text(), 'scheduled for Wednesday')
        self.assertEqual(self._log(), ['Edited comment'])
        row = TodoActivity.objects.get(todo=self.todo)
        self.assertEqual(row.author, self.team_nurse)
        self.assertEqual(row.comment_id, self.comment.id)

    def test_post_is_accepted_like_patch(self):
        # The app's other "update" calls go out as POST.
        resp = self.client.post(
            self._url(), data=json.dumps({'comment': 'by post'}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._text(), 'by post')

    def test_the_comment_keeps_its_time_and_its_author(self):
        # `datetime` is auto_now: a plain save would restamp it and move the
        # comment to the end of the thread on every Mac that pulls it fresh.
        self._patch('scheduled for Wednesday')
        comment = ToDoComment.objects.get(id=self.comment.id)
        self.assertEqual(comment.datetime, self.written_at)
        self.assertEqual(comment.user, self.attending)

    def test_the_new_text_reaches_patient_full(self):
        self._patch('scheduled for Wednesday')
        full = json.loads(self.client.get(f'/api/patient/{self.patient.id}/full').content)
        todo = next(t for t in full['todos'] if t['id'] == self.todo.id)
        self.assertEqual(
            [c['comment'] for c in todo['comments']], ['scheduled for Wednesday'])

    def test_it_bumps_the_patient_stamp(self):
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self._patch('scheduled for Wednesday')
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    # ---- no change, no row ----

    def test_the_same_text_again_is_a_success_that_writes_nothing(self):
        resp = self._patch('scheduled for Tuesday')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content), {'success': True, 'updated': False})
        self.assertEqual(self._log(), [])
        self._patch('scheduled for Wednesday')
        self._patch('scheduled for Wednesday')
        self.assertEqual(self._log(), ['Edited comment'])

    def test_empty_text_is_refused(self):
        for text in ('', '   ', None):
            self.assertEqual(self._patch(text).status_code, 400)
        self.assertEqual(self._text(), 'scheduled for Tuesday')
        self.assertEqual(self._log(), [])

    # ---- who may edit ----

    def test_staff_may_edit_a_colleagues_comment(self):
        self.assertEqual(self._patch('edited by the nurse').status_code, 200)
        self.assertEqual(self._text(), 'edited by the nurse')

    def test_a_patient_may_edit_only_their_own_comment(self):
        own = ToDoComment.objects.create(
            todo=self.todo, user=self.patient, comment='I will fast beforehand')
        self.client.logout()
        self._login(self.patient)

        self.assertEqual(self._patch('I will not fast', comment_id=own.id).status_code, 200)
        self.assertEqual(ToDoComment.objects.get(id=own.id).comment, 'I will not fast')

        resp = self._patch('rewritten by the patient')
        # 404, never 403: the app reads 403 as "signed out".
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._text(), 'scheduled for Tuesday')
        self.assertEqual(self._log(), ['Edited comment'])   # the patient's own, only

    def test_a_caller_without_access_404s(self):
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertEqual(self._patch('x').status_code, 404)
        self.assertEqual(self._text(), 'scheduled for Tuesday')
        self.assertFalse(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())

    # ---- scoping ----

    def test_the_comment_must_belong_to_the_todo_and_the_chart_in_the_url(self):
        self.assertEqual(self._patch('x', todo_id=self.other_todo.id).status_code, 404)
        self.client.logout()
        self._login(self.admin_user)
        self.assertEqual(self._patch('x', patient_id=self.other_patient.id).status_code, 404)
        self.assertEqual(self._text(), 'scheduled for Tuesday')

    def test_an_unknown_comment_404s(self):
        self.assertEqual(self._patch('x', comment_id=987654321).status_code, 404)

    def test_get_and_delete_405(self):
        self.assertEqual(self.client.get(self._url()).status_code, 405)
        self.assertEqual(self.client.delete(self._url()).status_code, 405)
        self.assertEqual(self._text(), 'scheduled for Tuesday')


class MobileRemoveTodoLabelTests(_RBACTestBase):
    """DELETE /api/patient/<pid>/todo/<id>/label/<label_id>.

    Until 2026-10-09 a label could be added to a todo from the app and never
    taken off: the app deleted its local row, the server kept the link, and
    the next pull put the label back.
    """

    def setUp(self):
        super().setUp()
        self.imaging = Label.objects.create(name='Imaging', css_class='todo-label-purple', is_all=True)
        self.lab = Label.objects.create(name='Laboratory', css_class='todo-label-red', is_all=True)
        self.todo = ToDo.objects.create(todo='chest ct', patient=self.patient)
        self.sibling = ToDo.objects.create(todo='mri brain', patient=self.patient)
        self.other_todo = ToDo.objects.create(todo='xray', patient=self.other_patient)
        self.todo.labels.add(self.imaging, self.lab)
        self.sibling.labels.add(self.imaging)
        self.other_todo.labels.add(self.imaging)
        self._login(self.team_nurse)

    def _url(self, label=None, patient_id=None, todo_id=None):
        pid = patient_id if patient_id is not None else self.patient.id
        tid = todo_id if todo_id is not None else self.todo.id
        lid = (label or self.imaging).id
        return f'/api/patient/{pid}/todo/{tid}/label/{lid}'

    def _labels(self, todo=None):
        return sorted((todo or self.todo).labels.values_list('name', flat=True))

    def test_the_label_comes_off_this_todo_only(self):
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(json.loads(resp.content), {'success': True, 'removed': True})
        self.assertEqual(self._labels(), ['Laboratory'])
        # A label is one shared row for the whole practice: the row survives,
        # and every other todo keeps it.
        self.assertTrue(Label.objects.filter(id=self.imaging.id).exists())
        self.assertEqual(self._labels(self.sibling), ['Imaging'])
        self.assertEqual(self._labels(self.other_todo), ['Imaging'])

    def test_it_is_gone_from_patient_full(self):
        self.client.delete(self._url())
        full = json.loads(self.client.get(f'/api/patient/{self.patient.id}/full').content)
        todo = next(t for t in full['todos'] if t['id'] == self.todo.id)
        self.assertEqual([l['name'] for l in todo['labels']], ['Laboratory'])

    def test_removing_it_twice_is_still_a_success(self):
        self.client.delete(self._url())
        resp = self.client.delete(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.content), {'success': True, 'removed': False})
        self.assertEqual(self._labels(), ['Laboratory'])

    def test_a_label_the_todo_never_had_or_that_does_not_exist_is_a_success(self):
        never = Label.objects.create(name='Referral', is_all=True)
        self.assertEqual(self.client.delete(self._url(never)).status_code, 200)
        resp = self.client.delete(
            f'/api/patient/{self.patient.id}/todo/{self.todo.id}/label/987654321')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self._labels(), ['Imaging', 'Laboratory'])

    def test_it_bumps_the_patient_stamp_and_writes_no_activity_row(self):
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self.client.delete(self._url())
        self.assertTrue(
            PatientMutationStamp.objects.filter(patient=self.patient).exists())
        self.assertEqual(TodoActivity.objects.filter(todo=self.todo).count(), 0)

    def test_a_caller_without_access_404s_and_nothing_comes_off(self):
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertEqual(self.client.delete(self._url()).status_code, 404)
        self.assertEqual(self._labels(), ['Imaging', 'Laboratory'])

    def test_another_charts_todo_404s_and_keeps_its_label(self):
        resp = self.client.delete(self._url(todo_id=self.other_todo.id))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._labels(self.other_todo), ['Imaging'])

    def test_only_delete_is_accepted(self):
        for call in (self.client.get, self.client.post, self.client.patch):
            self.assertEqual(call(self._url()).status_code, 405)
        self.assertEqual(self._labels(), ['Imaging', 'Laboratory'])


class MobileCreateTodoProblemBeltTests(TestCase):
    """
    Server-side belt for the todo->problem invariant (2026-08-07, the c. diff
    orphan): mobile_create_todo must reject a create whose problem_id is
    missing, null, unknown, or another patient's — an accepted orphan is
    permanent (nothing re-links a null row) and propagates to every machine
    on the next pull. The pre-belt endpoint silently orphaned on all four
    shapes, and its unscoped Problem.get() could link a foreign chart's
    problem.
    """

    def setUp(self):
        self.physician = User.objects.create_user(
            username='doc_belt', password='top_secret',
            email='doc_belt@example.com',
        )
        self.patient = User.objects.create_user(
            username='pt_belt', password='unused',
            email='pt_belt@example.com',
        )
        self.other_patient = User.objects.create_user(
            username='pt_belt_other', password='unused',
            email='pt_belt_other@example.com',
        )
        self.problem = Problem.objects.create(
            patient=self.patient, problem_name='Clostridium difficile colitis (disorder)',
        )
        self.foreign_problem = Problem.objects.create(
            patient=self.other_patient, problem_name='Unrelated (disorder)',
        )
        self.url = f'/api/patient/{self.patient.id}/todo'
        self.client = Client()
        self.client.login(username='doc_belt', password='top_secret')
        _give_chart(self.physician, self.patient, self.other_patient)

    def _post(self, body):
        return self.client.post(
            self.url, data=json.dumps(body), content_type='application/json'
        )

    # ---- success path ----

    def test_linked_create_succeeds_and_writes_both_activity_rows(self):
        resp = self._post({'todo': 'c. diff', 'problem_id': self.problem.id})
        self.assertEqual(resp.status_code, 200)
        todo = ToDo.objects.get(id=resp.json()['id'])
        self.assertEqual(todo.problem_id, self.problem.id)
        # The c. diff signature was the MISSING mirrored problem-side row —
        # a linked create must write both.
        self.assertEqual(
            TodoActivity.objects.filter(todo=todo, activity__contains='Added todo').count(), 1)
        self.assertEqual(
            ProblemActivity.objects.filter(
                problem=self.problem, activity__contains='Added todo').count(), 1)

    # ---- the four orphan doors ----

    def test_missing_problem_id_is_rejected(self):
        # What iOS actually sends on the false-nil read: the key OMITTED
        # (Codable drops nil optionals), not an explicit null.
        resp = self._post({'todo': 'c. diff'})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(ToDo.objects.count(), 0)

    def test_null_problem_id_is_rejected(self):
        resp = self._post({'todo': 'c. diff', 'problem_id': None})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(ToDo.objects.count(), 0)

    def test_unknown_problem_id_is_rejected_not_silently_orphaned(self):
        # Pre-belt this was `except Problem.DoesNotExist: pass` — the todo
        # was created problem-less with a 200.
        resp = self._post({'todo': 'c. diff', 'problem_id': 999999})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(ToDo.objects.count(), 0)

    def test_another_patients_problem_is_rejected(self):
        # Pre-belt the lookup was unscoped: this request linked the todo to
        # a DIFFERENT chart's problem.
        resp = self._post({'todo': 'c. diff', 'problem_id': self.foreign_problem.id})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(ToDo.objects.count(), 0)

    def test_rejection_writes_no_activity_rows(self):
        self._post({'todo': 'c. diff'})
        self.assertEqual(TodoActivity.objects.count(), 0)
        self.assertEqual(ProblemActivity.objects.count(), 0)


class ProblemAuthenticationRuleTests(TestCase):
    """`Problem.authenticated` — the physician-attestation rule.

    Spec agreed with the owner 2026-08-31; the rule itself lives in
    `emr.problem_authentication`. Read that module's docstring before
    changing any expectation here — several of these assertions encode
    decisions that look like bugs in isolation:

    * mid-level and admin are NOT attesting roles (narrower than the legacy
      web rule, which used `role in ('physician','admin')`);
    * a non-physician write that is not one of the three de-authenticating
      actions leaves the flag exactly as it was, rather than clearing it;
    * a physician cannot un-authenticate, by design.
    """

    def setUp(self):
        self.patient = User.objects.create_user(username='authpt')
        UserProfile.objects.create(user=self.patient, role='patient')

        self.physician = User.objects.create_user(username='authdoc')
        UserProfile.objects.create(user=self.physician, role='physician')
        PatientController.objects.create(patient=self.patient, physician=self.physician)

        self.nurse = User.objects.create_user(username='authnurse')
        UserProfile.objects.create(user=self.nurse, role='nurse')

        self.midlevel = User.objects.create_user(username='authnp')
        UserProfile.objects.create(user=self.midlevel, role='mid-level')

        self.admin = User.objects.create_user(username='authadmin')
        UserProfile.objects.create(user=self.admin, role='admin')

        self.problem = Problem.objects.create(
            patient=self.patient, problem_name='Hypertension')
        self.pid = self.patient.id
        # Both can open the chart: what is under test is the attestation rule.
        for member in (self.nurse, self.midlevel):
            PhysicianTeam.objects.create(physician=self.physician, member=member)

    # -- helpers -------------------------------------------------------

    def _flag(self):
        self.problem.refresh_from_db()
        return self.problem.authenticated

    def _set_flag(self, value):
        Problem.objects.filter(pk=self.problem.pk).update(authenticated=value)

    def _note_url(self):
        return f'/api/patient/{self.pid}/problem/{self.problem.id}/note'

    def _post_note(self, text='a note'):
        return self.client.post(
            self._note_url(),
            data=json.dumps({'note': text, 'note_type': 'wiki'}),
            content_type='application/json')

    def _post_todo(self, title='an order'):
        return self.client.post(
            f'/api/patient/{self.pid}/todo',
            data=json.dumps({'todo': title, 'problem_id': self.problem.id}),
            content_type='application/json')

    # -- creation ------------------------------------------------------

    def test_physician_created_problem_is_authenticated(self):
        """The bug this replaces: the endpoint ignored the field entirely, so
        a physician-created problem was ALWAYS false server-side and the app
        showed "Authenticated" only until the next pull took it away."""
        self.client.force_login(self.physician)
        res = self.client.post(
            f'/api/patient/{self.pid}/problem',
            data=json.dumps({'problem_name': 'Asthma'}),
            content_type='application/json')
        self.assertEqual(res.status_code, 200)
        created = Problem.objects.get(id=json.loads(res.content)['id'])
        self.assertTrue(created.authenticated)

    def test_nurse_created_problem_is_not_authenticated(self):
        self.client.force_login(self.nurse)
        res = self.client.post(
            f'/api/patient/{self.pid}/problem',
            data=json.dumps({'problem_name': 'Asthma'}),
            content_type='application/json')
        created = Problem.objects.get(id=json.loads(res.content)['id'])
        self.assertFalse(created.authenticated)

    # -- roles ---------------------------------------------------------

    def test_only_physician_attests(self):
        """Owner decision: `physician` alone. Admin and mid-level do NOT
        attest, which is a deliberate narrowing from the legacy web rule."""
        for user in (self.nurse, self.midlevel, self.admin):
            self._set_flag(False)
            self.client.force_login(user)
            self.client.post(
                f'/api/patient/{self.pid}/problem/{self.problem.id}',
                data=json.dumps({'is_controlled': True}),
                content_type='application/json')
            self.assertFalse(
                self._flag(), f'{user.username} must not authenticate')

        self._set_flag(False)
        self.client.force_login(self.physician)
        self.client.post(
            f'/api/patient/{self.pid}/problem/{self.problem.id}',
            data=json.dumps({'is_controlled': True}),
            content_type='application/json')
        self.assertTrue(self._flag())

    # -- the three de-authenticating actions ---------------------------

    def test_nurse_note_creation_clears(self):
        self._set_flag(True)
        self.client.force_login(self.nurse)
        self._post_note()
        self.assertFalse(self._flag())

    def test_nurse_todo_creation_clears(self):
        self._set_flag(True)
        self.client.force_login(self.nurse)
        self._post_todo()
        self.assertFalse(self._flag())

    def test_nurse_todo_accomplished_flip_clears(self):
        todo = ToDo.objects.create(
            todo='draw labs', patient=self.patient,
            problem=self.problem, user=self.physician)
        self._set_flag(True)
        self.client.force_login(self.nurse)
        self.client.post(
            f'/api/patient/{self.pid}/todo/{todo.id}',
            data=json.dumps({'accomplished': True}),
            content_type='application/json')
        self.assertFalse(self._flag())

    def test_nurse_todo_edit_that_is_not_a_status_flip_leaves_flag_alone(self):
        """The asymmetry is the point: retitling an order does not change
        what a physician would need to re-read."""
        todo = ToDo.objects.create(
            todo='draw labs', patient=self.patient,
            problem=self.problem, user=self.physician)
        self._set_flag(True)
        self.client.force_login(self.nurse)
        self.client.post(
            f'/api/patient/{self.pid}/todo/{todo.id}',
            data=json.dumps({'todo': 'draw labs (fasting)'}),
            content_type='application/json')
        self.assertTrue(self._flag())

    def test_nurse_repeating_an_accomplished_value_is_not_a_flip(self):
        todo = ToDo.objects.create(
            todo='draw labs', patient=self.patient, problem=self.problem,
            user=self.physician, accomplished=True)
        self._set_flag(True)
        self.client.force_login(self.nurse)
        self.client.post(
            f'/api/patient/{self.pid}/todo/{todo.id}',
            data=json.dumps({'accomplished': True}),
            content_type='application/json')
        self.assertTrue(self._flag())

    def test_nurse_note_edit_and_delete_leave_flag_alone(self):
        """Only CREATING a note clears. Editing or deleting one does not."""
        note = ProblemNote.objects.create(
            problem=self.problem, note='original',
            note_type='wiki', author=self.physician)
        url = f'/api/patient/{self.pid}/problem/{self.problem.id}/note/{note.id}'
        self._set_flag(True)
        self.client.force_login(self.nurse)
        self.client.patch(
            url, data=json.dumps({'note': 'amended'}),
            content_type='application/json')
        self.assertTrue(self._flag())
        self.client.delete(url)
        self.assertTrue(self._flag())

    # -- physician writes set the flag ---------------------------------

    def test_physician_note_creation_authenticates(self):
        self._set_flag(False)
        self.client.force_login(self.physician)
        self._post_note()
        self.assertTrue(self._flag())

    def test_physician_todo_creation_authenticates(self):
        self._set_flag(False)
        self.client.force_login(self.physician)
        self._post_todo()
        self.assertTrue(self._flag())

    def test_physician_todo_accomplished_flip_authenticates(self):
        """Same action, opposite outcome by role — a physician checking off
        an order has just read it."""
        todo = ToDo.objects.create(
            todo='draw labs', patient=self.patient,
            problem=self.problem, user=self.physician)
        self._set_flag(False)
        self.client.force_login(self.physician)
        self.client.post(
            f'/api/patient/{self.pid}/todo/{todo.id}',
            data=json.dumps({'accomplished': True}),
            content_type='application/json')
        self.assertTrue(self._flag())

    def test_physician_label_image_pin_and_document_link_authenticate(self):
        doc = Document.objects.create(
            patient=self.patient, document_name='fax.pdf', author=self.physician)
        observation = Observation.objects.create(
            subject=self.patient, name='Weight', author=self.physician)

        cases = [
            ('label', lambda: self.client.post(
                f'/api/patient/{self.pid}/problem/{self.problem.id}/label',
                data=json.dumps({'name': 'urgent'}),
                content_type='application/json')),
            ('document link', lambda: self.client.post(
                f'/api/patient/{self.pid}/document/{doc.id}'
                f'/link/problem/{self.problem.id}')),
            ('observation pin', lambda: self.client.post(
                f'/api/patient/{self.pid}/observation/{observation.id}'
                f'/pin/{self.problem.id}')),
        ]
        for name, call in cases:
            self._set_flag(False)
            self.client.force_login(self.physician)
            res = call()
            self.assertEqual(res.status_code, 200, name)
            self.assertTrue(self._flag(), f'{name} should authenticate')

    def test_nurse_label_and_document_link_leave_flag_alone(self):
        """Not among the three clearing actions — so the flag is untouched
        in BOTH directions for a non-physician."""
        doc = Document.objects.create(
            patient=self.patient, document_name='fax.pdf', author=self.physician)
        for value in (True, False):
            self._set_flag(value)
            self.client.force_login(self.nurse)
            self.client.post(
                f'/api/patient/{self.pid}/problem/{self.problem.id}/label',
                data=json.dumps({'name': 'routine'}),
                content_type='application/json')
            self.assertEqual(self._flag(), value)
            self.client.post(
                f'/api/patient/{self.pid}/document/{doc.id}'
                f'/link/problem/{self.problem.id}')
            self.assertEqual(self._flag(), value)

    def test_relationship_write_flags_both_problems(self):
        other = Problem.objects.create(
            patient=self.patient, problem_name='Diabetes')
        self._set_flag(False)
        self.client.force_login(self.physician)
        res = self.client.post(
            f'/api/patient/{self.pid}/problem/relationship',
            data=json.dumps({'source_id': self.problem.id, 'target_id': other.id}),
            content_type='application/json')
        self.assertEqual(res.status_code, 200)
        other.refresh_from_db()
        self.assertTrue(self._flag())
        self.assertTrue(other.authenticated)

        # ... and so does removing it.
        rel_id = json.loads(res.content)['id']
        self._set_flag(False)
        Problem.objects.filter(pk=other.pk).update(authenticated=False)
        self.client.delete(
            f'/api/patient/{self.pid}/problem/relationship/{rel_id}')
        other.refresh_from_db()
        self.assertTrue(self._flag())
        self.assertTrue(other.authenticated)

    def test_moving_a_todo_flags_both_problems(self):
        other = Problem.objects.create(
            patient=self.patient, problem_name='Diabetes')
        todo = ToDo.objects.create(
            todo='draw labs', patient=self.patient,
            problem=self.problem, user=self.physician)
        self._set_flag(False)
        self.client.force_login(self.physician)
        self.client.post(
            f'/api/patient/{self.pid}/todo/{todo.id}',
            data=json.dumps({'problem_id': other.id}),
            content_type='application/json')
        other.refresh_from_db()
        self.assertTrue(self._flag(), 'the problem that lost the order')
        self.assertTrue(other.authenticated, 'the problem that gained it')

    # -- second level is out of scope ----------------------------------

    def test_todo_children_do_not_touch_the_parent_problem(self):
        """Scope is ONE level. A todo's own comments, labels, members and
        attached documents are second-level writes."""
        todo = ToDo.objects.create(
            todo='draw labs', patient=self.patient,
            problem=self.problem, user=self.physician)
        doc = Document.objects.create(
            patient=self.patient, document_name='fax.pdf', author=self.physician)
        calls = [
            ('comment', lambda: self.client.post(
                f'/api/patient/{self.pid}/todo/{todo.id}/comment',
                data=json.dumps({'comment': 'drawn'}),
                content_type='application/json')),
            ('todo label', lambda: self.client.post(
                f'/api/patient/{self.pid}/todo/{todo.id}/label',
                data=json.dumps({'name': 'stat'}),
                content_type='application/json')),
            ('document->todo link', lambda: self.client.post(
                f'/api/patient/{self.pid}/document/{doc.id}'
                f'/link/todo/{todo.id}')),
        ]
        for name, call in calls:
            self._set_flag(False)
            self.client.force_login(self.physician)
            call()
            self.assertFalse(
                self._flag(), f'{name} is second-level and must not attest')

    # -- the manual chip endpoint --------------------------------------

    def test_physician_can_authenticate_manually(self):
        self._set_flag(False)
        self.client.force_login(self.physician)
        res = self.client.post(
            f'/api/patient/{self.pid}/problem/{self.problem.id}/authenticate')
        self.assertEqual(res.status_code, 200)
        payload = json.loads(res.content)
        self.assertTrue(payload['authenticated'])
        self.assertTrue(payload['updated'])
        self.assertTrue(self._flag())

    def test_manual_authenticate_is_idempotent_and_writes_one_row(self):
        self._set_flag(False)
        self.client.force_login(self.physician)
        url = f'/api/patient/{self.pid}/problem/{self.problem.id}/authenticate'
        self.client.post(url)
        res = self.client.post(url)
        self.assertEqual(res.status_code, 200)
        self.assertFalse(json.loads(res.content)['updated'])
        rows = ProblemActivity.objects.filter(
            problem=self.problem, activity__startswith='Changed authentication')
        self.assertEqual(rows.count(), 1)

    def test_non_physician_cannot_authenticate_manually(self):
        for user in (self.nurse, self.midlevel, self.admin):
            self._set_flag(False)
            self.client.force_login(user)
            res = self.client.post(
                f'/api/patient/{self.pid}/problem/{self.problem.id}/authenticate')
            self.assertEqual(res.status_code, 403, user.username)
            self.assertEqual(
                json.loads(res.content)['error'], 'authenticate_forbidden')
            self.assertFalse(self._flag())

    # -- audit-row policy ----------------------------------------------

    def test_derived_flips_write_no_activity_row(self):
        """Only the manual press is audited. A derived flip is already
        implied by the note/todo row beside it, naming the same actor at the
        same instant."""
        self._set_flag(False)
        self.client.force_login(self.physician)
        self._post_note()
        self.assertTrue(self._flag())
        self.assertEqual(
            ProblemActivity.objects.filter(
                activity__startswith='Changed authentication').count(), 0)

    # -- the PATCH body no longer carries the flag ----------------------

    def test_update_problem_ignores_authenticated_in_the_body(self):
        """A stale client sends this key on EVERY problem update. Honouring
        it let a client that had not pulled since a de-authentication
        silently re-assert the flag — the concept_id stale-echo shape."""
        self._set_flag(False)
        self.client.force_login(self.nurse)
        res = self.client.post(
            f'/api/patient/{self.pid}/problem/{self.problem.id}',
            data=json.dumps({'authenticated': True, 'is_controlled': True}),
            content_type='application/json')
        self.assertEqual(res.status_code, 200)
        self.assertFalse(self._flag())
        self.problem.refresh_from_db()
        self.assertTrue(self.problem.is_controlled, 'the real edit still applied')

    def test_physician_cannot_un_authenticate_through_the_body(self):
        """One-way by design: there is no un-authenticate anywhere."""
        self._set_flag(True)
        self.client.force_login(self.physician)
        self.client.post(
            f'/api/patient/{self.pid}/problem/{self.problem.id}',
            data=json.dumps({'authenticated': False}),
            content_type='application/json')
        self.assertTrue(self._flag())


class MobileDocumentLabelTests(_RBACTestBase):
    """POST/DELETE on `/api/patient/<pid>/document/<doc_id>/label[/<label_id>]`.

    Closes the pull-only gap: `DocumentLabel` had no client->server path at
    all, so a label applied on one Mac stayed there forever and the
    insert-only pull never reconciled it away.

    The first caller is auto-labelling at import, which is why idempotency
    and canonical-row reuse are tested rather than assumed — an automated
    caller re-creates the duplicate-Label mess `consolidate_labels` cleaned
    up an order of magnitude faster than a human could.
    """

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='P1')
        self.doc = Document.objects.create(
            document=SimpleUploadedFile('fax.pdf', b'fake', content_type='application/pdf'),
            document_name='fax.pdf',
            author=self.attending,
            patient=self.patient,
        )
        self.url = f'/api/patient/{self.patient.id}/document/{self.doc.id}/label'

    def _label_url(self, label_id):
        return f'{self.url}/{label_id}'

    def _post(self, name):
        return self.client.post(
            self.url, data=json.dumps({'name': name}),
            content_type='application/json',
        )

    def test_post_attaches_label_and_emits_audit(self):
        self.assertTrue(self._login(self.attending))
        resp = self._post('Laboratory')
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data['created'])
        self.assertTrue(self.doc.labels.filter(id=data['id']).exists())
        latest = ProblemActivity.objects.order_by('-id').first()
        self.assertIn('Added label: Laboratory', latest.activity)
        # Patient-scope, never attached to a problem — see the endpoint's
        # docstring. A label is document metadata; the problem timeline is a
        # clinical record read back years later.
        self.assertIsNone(latest.problem)

    def test_post_is_idempotent_no_double_attach_no_double_audit(self):
        self.assertTrue(self._login(self.attending))
        self._post('Laboratory')
        audit_after_first = ProblemActivity.objects.count()
        resp = self._post('Laboratory')
        data = json.loads(resp.content)
        self.assertFalse(data['created'])
        self.assertEqual(self.doc.labels.count(), 1)
        self.assertEqual(ProblemActivity.objects.count(), audit_after_first)

    def test_reuses_the_canonical_global_row_rather_than_minting_one(self):
        """Production accumulated 15 Label rows for 6 categories because the
        older endpoints created unconditionally. An automated labeller would
        have multiplied that, so the canonical row must win."""
        canonical = Label.objects.create(name='Laboratory', css_class='todo-label-red', is_all=True)
        stray = Label.objects.create(name='Laboratory', css_class='', is_all=False)
        self.assertTrue(self._login(self.attending))
        data = json.loads(self._post('Laboratory').content)
        self.assertEqual(data['id'], canonical.id)
        self.assertNotEqual(data['id'], stray.id)
        self.assertEqual(Label.objects.filter(name__iexact='Laboratory').count(), 2)

    def test_name_match_is_case_insensitive(self):
        canonical = Label.objects.create(name='Imaging', is_all=True)
        self.assertTrue(self._login(self.attending))
        data = json.loads(self._post('imaging').content)
        self.assertEqual(data['id'], canonical.id)
        self.assertEqual(Label.objects.filter(name__iexact='imaging').count(), 1)

    def test_existing_label_styling_is_left_alone(self):
        """One document acquiring a label must not recolour it for everyone."""
        canonical = Label.objects.create(name='Laboratory', css_class='todo-label-red', is_all=True)
        self.assertTrue(self._login(self.attending))
        self.client.post(
            self.url,
            data=json.dumps({'name': 'Laboratory', 'css_class': 'todo-label-blue'}),
            content_type='application/json',
        )
        canonical.refresh_from_db()
        self.assertEqual(canonical.css_class, 'todo-label-red')
        self.assertTrue(canonical.is_all)

    def test_delete_detaches_and_emits_audit(self):
        label = Label.objects.create(name='Imaging', is_all=True)
        self.doc.labels.add(label)
        self.assertTrue(self._login(self.attending))
        resp = self.client.delete(self._label_url(label.id))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(self.doc.labels.filter(id=label.id).exists())
        latest = ProblemActivity.objects.order_by('-id').first()
        self.assertIn('Removed label: Imaging', latest.activity)
        self.assertIsNone(latest.problem)

    def test_delete_of_an_unattached_label_is_a_silent_success(self):
        label = Label.objects.create(name='Imaging', is_all=True)
        self.assertTrue(self._login(self.attending))
        before = ProblemActivity.objects.count()
        resp = self.client.delete(self._label_url(label.id))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ProblemActivity.objects.count(), before)

    def test_delete_of_a_nonexistent_label_is_a_silent_success(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.delete(self._label_url(999999))
        self.assertEqual(resp.status_code, 200)

    def test_name_is_required(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(
            self.url, data=json.dumps({'name': '   '}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)

    def test_stranger_physician_404(self):
        self.assertTrue(self._login(self.stranger_doc))
        resp = self._post('Laboratory')
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.doc.labels.count(), 0)

    def test_labelling_does_not_flip_problem_authentication(self):
        """Attestation reaches ONE level from the problem. A label on a
        document is the document's own child - second level - and the
        2026-08-31 rule states outright that adding a label is not a change
        a physician would need to re-read. An automated labeller flipping
        attestation on every inbound fax would be exactly wrong."""
        DocumentProblem.objects.create(document=self.doc, problem=self.problem, author=self.attending)
        self.problem.authenticated = False
        self.problem.save(update_fields=['authenticated'])
        self.assertTrue(self._login(self.attending))
        self._post('Laboratory')
        self.problem.refresh_from_db()
        self.assertFalse(self.problem.authenticated)

    def test_audit_never_lands_on_a_linked_problem(self):
        """Owner decision 2026-09-08: "adding a label does not need to
        generate a note in a problem". The first version of this endpoint
        used `_emit_document_audit`, which fans out one ProblemActivity per
        linked problem — correct for linking/renaming/deleting a document,
        wrong for a label, and badly wrong once the caller is an automated
        labeller writing thousands of them."""
        second = Problem.objects.create(patient=self.patient, problem_name='P2')
        DocumentProblem.objects.create(document=self.doc, problem=self.problem, author=self.attending)
        DocumentProblem.objects.create(document=self.doc, problem=second, author=self.attending)
        self.assertTrue(self._login(self.attending))
        before = {p.id: ProblemActivity.objects.filter(problem=p).count()
                  for p in (self.problem, second)}
        self._post('Laboratory')
        for problem in (self.problem, second):
            self.assertEqual(
                ProblemActivity.objects.filter(problem=problem).count(),
                before[problem.id],
                'a label must not write a row onto a problem timeline',
            )
        # The trail still exists, patient-scope.
        latest = ProblemActivity.objects.filter(problem=None).order_by('-id').first()
        self.assertIsNotNone(latest)
        self.assertIn('Added label: Laboratory', latest.activity)


class UntranscribedEncounterAccessTests(_RBACTestBase):
    """`mobile_untranscribed_encounters` — what it lists, and for whom.

    The filter has two independent halves and both matter: the caller must
    have RECORDED the visit, and must still have clinical access to the
    patient. Dropping either half produces a list the client cannot act on
    (a colleague's visit it may not PATCH; a transferred patient's audio the
    media proxy 404s), and the pass re-meets those rows on every run.
    """

    URL = '/api/encounters/untranscribed'

    def _encounter(self, physician, patient, transcript='', audio='e.m4a',
                   recorder_status=2, starttime=None):
        enc = Encounter.objects.create(
            physician=physician,
            patient=patient,
            stoptime=timezone.now(),
            recorder_status=recorder_status,
            transcript=transcript,
        )
        enc.audio = audio
        if starttime is not None:
            Encounter.objects.filter(id=enc.id).update(starttime=starttime)
        enc.save()
        return enc

    def test_lists_own_untranscribed_encounter_with_audio(self):
        enc = self._encounter(self.attending, self.patient)
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['total'], 1)
        self.assertEqual([e['id'] for e in body['encounters']], [enc.id])
        row = body['encounters'][0]
        self.assertEqual(row['patient_id'], self.patient.id)
        self.assertIsNotNone(row['start_time'])

    def test_excludes_an_encounter_that_already_has_a_transcript(self):
        self._encounter(self.attending, self.patient, transcript='words')
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL).json()['total'], 0)

    def test_excludes_an_encounter_with_no_audio(self):
        self._encounter(self.attending, self.patient, audio='')
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL).json()['total'], 0)

    def test_excludes_an_encounter_still_recording(self):
        # recorder_status 0 = recording, 1 = paused. Only a stopped visit is
        # finished enough to transcribe.
        self._encounter(self.attending, self.patient, recorder_status=0)
        self._encounter(self.attending, self.patient, recorder_status=1)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL).json()['total'], 0)

    def test_the_schema_forbids_a_null_transcript(self):
        """Why the filter is a plain `transcript=''` with no isnull branch.

        The column is NOT NULL, so "" is the only way a row can say
        "never transcribed". A defensive `Q(transcript__isnull=True)` would
        be a claim about data that cannot exist.
        """
        enc = self._encounter(self.attending, self.patient)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Encounter.objects.filter(id=enc.id).update(transcript=None)

    def test_does_not_list_a_colleagues_recording(self):
        # Same patient, recorded by another physician. Visible to this caller
        # in the chart, but not theirs to transcribe.
        PatientController.objects.create(
            patient=self.patient, physician=self.stranger_doc)
        self._encounter(self.stranger_doc, self.patient)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL).json()['total'], 0)

    def test_does_not_list_a_patient_the_caller_can_no_longer_see(self):
        # Recorded by this physician, but the patient has since transferred:
        # mobile_encounter_audio would 404 the download, so listing it would
        # hand the pass work it can never finish.
        enc = self._encounter(self.attending, self.patient)
        PatientController.objects.filter(
            patient=self.patient, physician=self.attending).delete()
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL).json()
        self.assertEqual(body['total'], 0)
        self.assertNotIn(enc.id, [e['id'] for e in body['encounters']])

    def test_newest_first(self):
        old = self._encounter(
            self.attending, self.patient,
            starttime=timezone.now() - datetime.timedelta(days=30))
        new = self._encounter(
            self.attending, self.patient,
            starttime=timezone.now() - datetime.timedelta(days=1))
        self.assertTrue(self._login(self.attending))
        ids = [e['id'] for e in self.client.get(self.URL).json()['encounters']]
        self.assertEqual(ids, [new.id, old.id])

    def test_total_counts_every_match_not_just_the_page(self):
        for _ in range(3):
            self._encounter(self.attending, self.patient)
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'limit': 1}).json()
        self.assertEqual(body['total'], 3)
        self.assertEqual(len(body['encounters']), 1)

    def test_limit_is_clamped_and_a_bad_limit_is_a_400(self):
        self._encounter(self.attending, self.patient)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL, {'limit': 0}).status_code, 200)
        self.assertEqual(self.client.get(self.URL, {'limit': 99999}).status_code, 200)
        self.assertEqual(
            self.client.get(self.URL, {'limit': 'lots'}).status_code, 400)

    def test_requires_login_and_rejects_post(self):
        self.client.logout()
        self.assertIn(self.client.get(self.URL).status_code, (302, 401, 403))
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.post(self.URL).status_code, 405)

    def test_admin_sees_their_own_recordings_across_patients(self):
        self._encounter(self.admin_user, self.patient)
        self._encounter(self.admin_user, self.other_patient)
        self.assertTrue(self._login(self.admin_user))
        self.assertEqual(self.client.get(self.URL).json()['total'], 2)

    def test_accessible_patient_ids_agrees_with_the_per_id_gate(self):
        """The lockstep guard for `_accessible_patient_ids`.

        The set-wise helper exists only so this endpoint can filter a
        cross-patient queryset in one query instead of one per row. If it ever
        disagrees with `_assert_patient_access`, this endpoint either leaks a
        chart or hides one — so the agreement is asserted rather than
        reviewed, role by role, over every patient in the fixture.
        """
        from apps.mobile_api.views import (
            _accessible_patient_ids, _assert_patient_access,
        )
        patients = [self.patient, self.other_patient]
        users = [
            self.attending, self.stranger_doc, self.team_nurse,
            self.stranger_nurse, self.admin_user, self.patient,
            self.other_patient, self.no_profile,
        ]
        for user in users:
            allowed = _accessible_patient_ids(user)
            for pt in patients:
                set_wise = True if allowed is None else pt.id in set(allowed)
                per_id = _assert_patient_access(user, pt.id)
                self.assertEqual(
                    set_wise, per_id,
                    f'{user.username} vs patient {pt.id}: '
                    f'set-wise={set_wise} per-id={per_id}',
                )


class EncounterAudioMissingObjectTests(_RBACTestBase):
    """A row naming an object the bucket does not have answers 404, not 500.

    Field case 2026-09-20: three legacy rows pointed at .mp3 files absent from
    the bucket. `enc.audio.open()` raised, Django turned it into a 500, and the
    bulk transcription pass read three consecutive 5xx as a network outage and
    sat backing off against files no amount of waiting would produce.
    """

    def _encounter(self, audio='gone/missing.mp3'):
        enc = Encounter.objects.create(
            physician=self.attending, patient=self.patient,
            stoptime=timezone.now(), recorder_status=2,
        )
        enc.audio = audio
        enc.save()
        return enc

    def test_missing_object_is_404_not_500(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
            FieldFile, 'open', side_effect=FileNotFoundError('File does not exist')
        ):
            resp = self.client.get('/api/media/encounter/%d/audio' % enc.id)
        self.assertEqual(resp.status_code, 404)

    def test_a_size_failure_is_also_404(self):
        # `.open()` can succeed lazily and `.size` be the call that raises,
        # depending on the storage backend — both paths must answer 404.
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(FieldFile, 'open', return_value=io.BytesIO(b'x')), \
             mock.patch.object(
                 type(enc.audio), 'size',
                 new_callable=mock.PropertyMock,
                 side_effect=FileNotFoundError('File does not exist')):
            resp = self.client.get('/api/media/encounter/%d/audio' % enc.id)
        self.assertEqual(resp.status_code, 404)

    def test_an_empty_audio_field_is_still_404(self):
        enc = self._encounter(audio='')
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/media/encounter/%d/audio' % enc.id)
        self.assertEqual(resp.status_code, 404)

    def test_access_gate_still_applies_before_any_storage_call(self):
        # The uniform-404 privacy rule must not be weakened by the new branch.
        enc = self._encounter()
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.get('/api/media/encounter/%d/audio' % enc.id)
        self.assertEqual(resp.status_code, 404)


class EncounterTranscriptsByIdTests(_RBACTestBase):
    """`mobile_encounter_transcripts` — filling a Mac's local rows.

    The transcription pass writes only to the server, and the app's per-chart
    pull would take ~2,000 chart visits to catch up, so this is the route that
    actually gets the words onto a machine.
    """

    URL = '/api/encounters/transcripts'

    def _encounter(self, physician, patient, transcript='some words'):
        enc = Encounter.objects.create(
            physician=physician, patient=patient,
            stoptime=timezone.now(), recorder_status=2, transcript=transcript,
        )
        return enc

    def test_returns_the_transcript_for_an_accessible_encounter(self):
        enc = self._encounter(self.attending, self.patient)
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertTrue(body['success'])
        self.assertEqual(body['transcripts'], [{'id': enc.id, 'transcript': 'some words'}])

    def test_an_untranscribed_encounter_is_simply_absent(self):
        # Absence is the answer a client needs to stop asking. Returning
        # thousands of empty strings would be megabytes of noise.
        enc = self._encounter(self.attending, self.patient, transcript='')
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual(body['transcripts'], [])

    def test_a_colleagues_recording_on_a_shared_chart_is_returned(self):
        # Deliberately unlike mobile_untranscribed_encounters: PRODUCING a
        # transcript is the recording clinician's job, but READING one is
        # ordinary chart access.
        enc = self._encounter(self.stranger_doc, self.patient)
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual([r['id'] for r in body['transcripts']], [enc.id])

    def test_an_inaccessible_patients_encounter_is_not_returned(self):
        enc = self._encounter(self.stranger_doc, self.other_patient)
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual(body['transcripts'], [])

    def test_a_mixed_batch_returns_only_what_is_allowed(self):
        mine = self._encounter(self.attending, self.patient)
        theirs = self._encounter(self.stranger_doc, self.other_patient)
        self.assertTrue(self._login(self.attending))
        ids = '%d,%d' % (mine.id, theirs.id)
        body = self.client.get(self.URL, {'ids': ids}).json()
        self.assertEqual([r['id'] for r in body['transcripts']], [mine.id])

    def test_admin_sees_any_patients_transcript(self):
        enc = self._encounter(self.attending, self.patient)
        self.assertTrue(self._login(self.admin_user))
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual([r['id'] for r in body['transcripts']], [enc.id])

    def test_bad_input(self):
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL).status_code, 400)
        self.assertEqual(self.client.get(self.URL, {'ids': ''}).status_code, 400)
        self.assertEqual(self.client.get(self.URL, {'ids': 'a,b'}).status_code, 400)
        over = ','.join(str(n) for n in range(300))
        self.assertEqual(self.client.get(self.URL, {'ids': over}).status_code, 400)

    def test_requires_login_and_rejects_post(self):
        self.client.logout()
        self.assertIn(self.client.get(self.URL, {'ids': '1'}).status_code,
                      (302, 401, 403))
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.post(self.URL, {'ids': '1'}).status_code, 405)


class EncounterAudioLargeFileRedirectTests(_RBACTestBase):
    """Audio too large for Cloud Run to relay is handed over as a signed URL.

    Cloud Run caps a non-streamed response at 32 MiB and answers 500 when it
    is exceeded, while Django logs a perfectly good 200 — which is why this
    went unnoticed until sizes were compared. Measured 2026-09-20: every
    failing download was >= 32.1 MiB, every succeeding one <= 10.5 MiB, and
    ~9.8% of the untranscribed backlog is over the line.
    """

    def _encounter(self):
        enc = Encounter.objects.create(
            physician=self.attending, patient=self.patient,
            stoptime=timezone.now(), recorder_status=2,
        )
        enc.audio = 'p/visit.m4a'
        enc.save()
        return enc

    def _get(self, enc):
        return self.client.get('/api/media/encounter/%d/audio' % enc.id)

    def test_a_large_file_redirects_to_a_signed_url(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                return_value=40 * 1024 * 1024), \
             mock.patch('apps.mobile_api.views._signed_media_url',
                        return_value='https://storage.example/signed?sig=x') as signer:
            resp = self._get(enc)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp['Location'], 'https://storage.example/signed?sig=x')
        self.assertTrue(signer.called)

    def test_a_small_file_is_still_served_directly(self):
        # The redirect is for what cannot be relayed, not a wholesale change
        # of how audio is served — 90% of files keep the existing path.
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                return_value=5 * 1024 * 1024), \
             mock.patch.object(FieldFile, 'open', return_value=io.BytesIO(b'abc')), \
             mock.patch('apps.mobile_api.views._signed_media_url') as signer:
            resp = self._get(enc)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(signer.called, 'signed a file that did not need it')

    def test_a_signing_failure_falls_back_to_serving_the_bytes(self):
        # A signing outage must not take the endpoint down; falling through is
        # exactly the behaviour that existed before the redirect.
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                return_value=40 * 1024 * 1024), \
             mock.patch.object(FieldFile, 'open', return_value=io.BytesIO(b'abc')), \
             mock.patch('apps.mobile_api.views._signed_media_url', return_value=None):
            resp = self._get(enc)
        self.assertEqual(resp.status_code, 200)

    def test_the_access_gate_runs_before_any_redirect(self):
        # The redirect must never become a way around the PHI gate.
        enc = self._encounter()
        self.assertTrue(self._login(self.stranger_doc))
        with mock.patch('apps.mobile_api.views._signed_media_url',
                        return_value='https://storage.example/signed') as signer:
            resp = self._get(enc)
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(signer.called, 'signed a URL for a forbidden patient')

    def test_a_missing_object_is_404_even_when_large(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                side_effect=FileNotFoundError('gone')), \
             mock.patch('apps.mobile_api.views._signed_media_url') as signer:
            resp = self._get(enc)
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(signer.called)

    def test_the_threshold_sits_below_cloud_runs_cap(self):
        # Headers count toward Cloud Run's 32 MiB, so the margin is the point.
        from apps.mobile_api.views import _AUDIO_REDIRECT_THRESHOLD
        self.assertLess(_AUDIO_REDIRECT_THRESHOLD, 32 * 1024 * 1024)


class UsualVitalsEndpointTests(TestCase):
    """The endpoints that apply `emr.usual_vitals` (owner decisions 2026-10-01).

    Unit coverage of the rule itself is in emr/tests/test_usual_vitals.py;
    these pin down where it fires: creating a problem, re-coding one, and a
    physician's pin that makes a pairing qualify — and what an unpin leaves
    behind.
    """

    HTN = '38341003'
    WEIGHT = '3141-9'

    def setUp(self):
        from emr.models import ObservationPinOptOut  # noqa: F401 — fail loudly if missing
        self.physician = self._user('uv_doc', 'physician')
        self.nurse = self._user('uv_nurse', 'nurse')
        self.patient = self._user('uv_pt', 'patient')
        PatientController.objects.create(patient=self.patient, physician=self.physician)
        PhysicianTeam.objects.create(physician=self.physician, member=self.nurse)
        self.weight = self._record(self.patient)
        self._seeded = 0
        self.client = Client()

    def _user(self, name, role):
        user = User.objects.create_user(username=name, password='pw')
        UserProfile.objects.create(user=user, role=role)
        return user

    def _record(self, patient):
        observation = Observation.objects.create(subject=patient, name='weight', code=self.WEIGHT)
        ObservationComponent.objects.create(observation=observation, name='weight', component_code=self.WEIGHT)
        return observation

    def _seed_physician_pins(self, charts):
        for _ in range(charts):
            self._seeded += 1
            other = self._user(f'uv_seed{self._seeded}', 'patient')
            problem = Problem.objects.create(patient=other, problem_name='Hypertension', concept_id=self.HTN)
            ObservationPinToProblem.objects.create(
                observation=self._record(other), problem=problem, author=self.physician)

    def _login(self, user):
        self.client.login(username=user.username, password='pw')

    def _create_problem(self, concept_id=HTN):
        return self.client.post(
            f'/api/patient/{self.patient.id}/problem',
            data=json.dumps({'problem_name': 'Hypertension', 'concept_id': concept_id}),
            content_type='application/json')

    def _pin_url(self, problem):
        return f'/api/patient/{self.patient.id}/observation/{self.weight.id}/pin/{problem.id}'

    # -- creation ------------------------------------------------------

    def test_creating_a_problem_pins_its_usual_vitals_and_says_so(self):
        self._seed_physician_pins(3)
        self._login(self.nurse)

        resp = self._create_problem()

        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)
        self.assertEqual(body['auto_pinned'], 1)
        pin = ObservationPinToProblem.objects.get(problem_id=body['id'])
        self.assertEqual(pin.observation, self.weight)
        self.assertIsNone(pin.author)

    def test_automatic_pins_do_not_authenticate_a_nurses_problem(self):
        self._seed_physician_pins(3)
        self._login(self.nurse)

        body = json.loads(self._create_problem().content)

        self.assertEqual(body['auto_pinned'], 1)
        self.assertFalse(Problem.objects.get(id=body['id']).authenticated)

    def test_nothing_to_pin_reports_zero(self):
        self._login(self.physician)
        body = json.loads(self._create_problem().content)
        self.assertEqual(body['auto_pinned'], 0)
        self.assertFalse(ObservationPinToProblem.objects.filter(problem_id=body['id']).exists())

    def test_a_usual_vitals_failure_never_fails_the_create(self):
        # The create endpoint has no client_uuid: an error here would make the
        # app retry a create the server already did, minting a duplicate.
        from unittest import mock
        self._seed_physician_pins(3)
        self._login(self.physician)
        with mock.patch('apps.mobile_api.views.apply_usual_vitals', side_effect=RuntimeError('boom')):
            resp = self._create_problem()
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)
        self.assertEqual(body['auto_pinned'], 0)
        self.assertTrue(Problem.objects.filter(id=body['id']).exists())

    # -- re-coding -----------------------------------------------------

    def test_recoding_a_problem_pins_the_new_concepts_vitals(self):
        self._seed_physician_pins(3)
        problem = Problem.objects.create(patient=self.patient, problem_name='High BP', concept_id='')
        self._login(self.physician)

        resp = self.client.patch(
            f'/api/patient/{self.patient.id}/problem/{problem.id}',
            data=json.dumps({'concept_id': self.HTN}), content_type='application/json')

        self.assertEqual(json.loads(resp.content)['auto_pinned'], 1)
        self.assertTrue(ObservationPinToProblem.objects.filter(problem=problem).exists())

    def test_echoing_the_same_concept_pins_nothing(self):
        # Clients send concept_id on every problem update; that is not a re-code.
        problem = Problem.objects.create(patient=self.patient, problem_name='Hypertension', concept_id=self.HTN)
        self._seed_physician_pins(3)
        self._login(self.physician)

        resp = self.client.patch(
            f'/api/patient/{self.patient.id}/problem/{problem.id}',
            data=json.dumps({'concept_id': self.HTN, 'is_controlled': True}), content_type='application/json')

        self.assertEqual(json.loads(resp.content)['auto_pinned'], 0)
        self.assertFalse(ObservationPinToProblem.objects.filter(problem=problem).exists())

    # -- unpin / re-pin ------------------------------------------------

    def test_an_unpin_is_remembered_and_a_manual_pin_forgets_it(self):
        from emr.models import ObservationPinOptOut
        problem = Problem.objects.create(patient=self.patient, problem_name='Hypertension', concept_id=self.HTN)
        ObservationPinToProblem.objects.create(observation=self.weight, problem=problem)
        self._login(self.nurse)

        self.client.delete(self._pin_url(problem))
        self.assertTrue(ObservationPinOptOut.objects.filter(problem=problem, code=self.WEIGHT).exists())

        self.client.post(self._pin_url(problem))
        self.assertFalse(ObservationPinOptOut.objects.filter(problem=problem).exists())

    # -- the crossing --------------------------------------------------

    def _bystander(self):
        other = self._user('uv_bystander', 'patient')
        self._record(other)
        return Problem.objects.create(patient=other, problem_name='Hypertension', concept_id=self.HTN)

    def test_a_physicians_third_chart_pins_the_vital_everywhere(self):
        self._seed_physician_pins(2)
        bystander = self._bystander()
        problem = Problem.objects.create(patient=self.patient, problem_name='Hypertension', concept_id=self.HTN)
        self._login(self.physician)

        self.assertEqual(self.client.post(self._pin_url(problem)).status_code, 200)

        self.assertTrue(ObservationPinToProblem.objects.filter(problem=bystander, author=None).exists())

    def test_a_nurses_pin_never_makes_a_pairing_qualify(self):
        self._seed_physician_pins(2)
        bystander = self._bystander()
        problem = Problem.objects.create(patient=self.patient, problem_name='Hypertension', concept_id=self.HTN)
        self._login(self.nurse)

        self.client.post(self._pin_url(problem))

        self.assertFalse(ObservationPinToProblem.objects.filter(problem=bystander).exists())


class MobilePatientFullTodoPrefetchTests(TestCase):
    """mobile_patient_full sends the todos block on EVERY call, whatever
    `sections` asks for, and it used to run three queries per todo — tagged
    members, labels, comments. A week of production requests fit ~2.9 ms per
    query, so a chart with 229 todos spent about two seconds here on every
    pull, including the Encounters tab's first open (2026-10-06).

    The block now prefetches the three child collections. These tests pin the
    two things that change must never trade away: the query count does not
    grow with the chart, and the JSON a client receives is what it was.
    """

    def setUp(self):
        from emr.models import ToDoComment
        self.ToDoComment = ToDoComment
        self.physician = User.objects.create_user(
            username='pf_doc', password='pw12345678',
            first_name='Pat', last_name='Physician')
        UserProfile.objects.create(user=self.physician, role='physician')
        self.nurse = User.objects.create_user(
            username='pf_nurse', password='unused',
            first_name='Nan', last_name='Nurse')
        UserProfile.objects.create(user=self.nurse, role='nurse')
        self.patient = User.objects.create_user(
            username='pf_pt', password='unused')
        UserProfile.objects.create(user=self.patient, role='patient')
        PatientController.objects.create(
            physician=self.physician, patient=self.patient)
        self.label_a = Label.objects.create(name='Imaging', css_class='todo-label-blue')
        self.label_b = Label.objects.create(name='Labs', css_class='todo-label-red')
        self.client = Client()
        self.client.login(username='pf_doc', password='pw12345678')
        self._clock = timezone.now() - datetime.timedelta(days=30)

    def _todo(self, text, patient=None, order=0):
        return ToDo.objects.create(
            todo=text, patient=patient or self.patient,
            user=self.physician, order=order)

    def _comment(self, todo, text, at=None):
        """ToDoComment.datetime is auto_now, so the timestamp is set with an
        UPDATE — the only way to give a test comment a chosen time."""
        c = self.ToDoComment.objects.create(todo=todo, user=self.nurse, comment=text)
        if at is None:
            self._clock += datetime.timedelta(minutes=1)
            at = self._clock
        self.ToDoComment.objects.filter(id=c.id).update(datetime=at)
        return c

    def _populated_todo(self, i):
        t = self._todo(f'order {i}', order=i)
        TaggedToDoOrder.objects.create(todo=t, user=self.nurse, order=0)
        t.labels.add(self.label_a)
        self._comment(t, f'first on {i}')
        self._comment(t, f'second on {i}')
        return t

    def _get(self, sections='todos'):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        url = f'/api/patient/{self.patient.id}/full'
        if sections:
            url += f'?sections={sections}'
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.json(), len(ctx.captured_queries)

    def test_query_count_does_not_grow_with_the_number_of_todos(self):
        for i in range(2):
            self._populated_todo(i)
        _, with_two = self._get()
        for i in range(2, 12):
            self._populated_todo(i)
        body, with_twelve = self._get()

        self.assertEqual(len(body['todos']), 12)
        self.assertEqual(
            with_two, with_twelve,
            'the todos block must cost the same number of queries for 2 todos '
            'as for 12 — a difference means a per-todo query is back '
            '(a .filter()/.order_by() on a related manager inside the loop '
            'bypasses the prefetch)')

    def test_query_count_is_flat_on_the_encounters_section_too(self):
        """The Encounters tab asks for sections=encounters and still gets the
        whole todos block — that request is where the cost was felt."""
        self._populated_todo(0)
        _, with_one = self._get('encounters')
        for i in range(1, 9):
            self._populated_todo(i)
        _, with_nine = self._get('encounters')
        self.assertEqual(with_one, with_nine)

    def test_children_arrive_complete_and_in_the_order_clients_have_always_seen(self):
        t = self._todo('echocardiogram')
        first_tag = TaggedToDoOrder.objects.create(todo=t, user=self.nurse, order=5)
        second_tag = TaggedToDoOrder.objects.create(todo=t, user=self.physician, order=1)
        t.labels.add(self.label_a, self.label_b)
        base = timezone.now() - datetime.timedelta(days=2)
        oldest = self._comment(t, 'oldest', at=base)
        # Two comments saved in the same second: newest-first cannot order
        # them, and the serializer has always returned such a pair id-ascending.
        tie_low = self._comment(t, 'tie, lower id', at=base + datetime.timedelta(hours=1))
        tie_high = self._comment(t, 'tie, higher id', at=base + datetime.timedelta(hours=1))
        newest = self._comment(t, 'newest', at=base + datetime.timedelta(hours=2))

        body, _ = self._get()
        todo = next(x for x in body['todos'] if x['id'] == t.id)

        self.assertEqual(
            [c['id'] for c in todo['comments']],
            [newest.id, tie_low.id, tie_high.id, oldest.id])
        self.assertEqual(todo['comments'][0]['comment'], 'newest')
        self.assertEqual(todo['comments'][0]['user_id'], self.nurse.id)
        self.assertEqual(todo['comments'][0]['user_name'], 'Nan Nurse')

        self.assertEqual([m['id'] for m in todo['members']], [first_tag.id, second_tag.id])
        nurse_row = todo['members'][0]
        self.assertEqual(nurse_row['user_id'], self.nurse.id)
        self.assertEqual(nurse_row['username'], 'pf_nurse')
        self.assertEqual(nurse_row['user_name'], 'Nan Nurse')
        self.assertEqual(nurse_row['role'], 'nurse')
        self.assertEqual(todo['members'][1]['role'], 'physician')

        self.assertEqual(
            sorted((lbl['id'], lbl['name'], lbl['css_class']) for lbl in todo['labels']),
            sorted([(self.label_a.id, 'Imaging', 'todo-label-blue'),
                    (self.label_b.id, 'Labs', 'todo-label-red')]))

    def test_a_todo_with_no_children_gets_empty_lists_not_missing_keys(self):
        t = self._todo('bare order')
        body, _ = self._get()
        todo = next(x for x in body['todos'] if x['id'] == t.id)
        self.assertEqual(todo['members'], [])
        self.assertEqual(todo['labels'], [])
        self.assertEqual(todo['comments'], [])

    def test_children_stay_with_their_own_todo_and_their_own_chart(self):
        """A prefetch fetches children for many parents in one query and
        hands them out by foreign key — the failure to guard against is a
        child attached to the wrong parent."""
        mine_a = self._populated_todo(0)
        mine_b = self._todo('second order', order=1)
        self._comment(mine_b, 'only on b')
        other_patient = User.objects.create_user(username='pf_other', password='unused')
        UserProfile.objects.create(user=other_patient, role='patient')
        PatientController.objects.create(physician=self.physician, patient=other_patient)
        theirs = self._todo('someone else', patient=other_patient)
        self._comment(theirs, 'must not appear on this chart')
        TaggedToDoOrder.objects.create(todo=theirs, user=self.physician, order=0)

        body, _ = self._get()
        by_id = {x['id']: x for x in body['todos']}

        self.assertEqual(set(by_id), {mine_a.id, mine_b.id})
        self.assertEqual([c['comment'] for c in by_id[mine_b.id]['comments']], ['only on b'])
        self.assertEqual(by_id[mine_b.id]['members'], [])
        self.assertEqual(
            [c['comment'] for c in by_id[mine_a.id]['comments']],
            ['second on 0', 'first on 0'])
        self.assertNotIn('must not appear on this chart', json.dumps(body))


class ProblemIcdGuardTests(IcdFixtureMixin, TestCase):
    """Problem create/update never store a code that is not billable ICD-10-CM.

    The rule and its reasons live in `emr.icd_codes`; `emr.tests.test_icd_codes`
    covers the helper. These go through the endpoints, because that is where
    it failed: both stored whatever non-empty code the client sent, and every
    app build stamps a code from a map bundled into it — so a build carrying a
    bad map wrote category headers and WHO codes straight into the database,
    and a Mac that had not pulled since a repair pushed the old code back.
    """

    def setUp(self):
        super().setUp()
        self.load_map_rows()
        self.patient = User.objects.create_user(username='icdguardpt')
        UserProfile.objects.create(user=self.patient, role='patient')
        self.physician = User.objects.create_user(username='icdguarddoc')
        UserProfile.objects.create(user=self.physician, role='physician')
        PatientController.objects.create(patient=self.patient, physician=self.physician)
        self.client.force_login(self.physician)

    def create(self, **body):
        body.setdefault('problem_name', 'A problem')
        res = self.client.post(
            f'/api/patient/{self.patient.id}/problem',
            data=json.dumps(body), content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        return Problem.objects.get(id=json.loads(res.content)['id'])

    def update(self, problem, **body):
        res = self.client.patch(
            f'/api/patient/{self.patient.id}/problem/{problem.id}',
            data=json.dumps(body), content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)
        problem.refresh_from_db()
        return problem

    def stored(self, concept, code):
        return Problem.objects.create(
            patient=self.patient, problem_name='Stored', concept_id=concept, icd10_code=code)

    # -- create --------------------------------------------------------

    def test_an_old_builds_category_header_is_replaced_on_create(self):
        self.assertEqual(self.create(concept_id=icd.CHOL, icd10_code='E78.0').icd10_code, 'E78.00')

    def test_a_placeholder_is_never_stored_on_create(self):
        self.assertEqual(self.create(concept_id=icd.SPRAIN, icd10_code='S93.409?').icd10_code, '')
        self.assertEqual(self.create(concept_id=icd.SPRAIN).icd10_code, '')

    def test_a_non_billable_code_for_an_unmapped_concept_is_blank(self):
        self.assertEqual(self.create(concept_id=icd.UNKNOWN, icd10_code='M25.56').icd10_code, '')

    def test_a_deliberate_billable_code_is_kept_on_create(self):
        # A Common Problem's staged code: not what the map would pick.
        self.assertEqual(self.create(concept_id=icd.CHOL, icd10_code='K21.9').icd10_code, 'K21.9')

    def test_an_old_builds_billable_pick_is_replaced_on_create(self):
        self.assertEqual(self.create(concept_id=icd.DEPRESSION, icd10_code='F32.9').icd10_code, 'F32.A')

    def test_a_recorded_decision_codes_a_new_problem(self):
        self.assertEqual(self.create(concept_id=icd.FIT).icd10_code, 'Z00.00')

    def test_a_free_text_problem_stays_uncoded(self):
        self.assertEqual(self.create().icd10_code, '')

    # -- update --------------------------------------------------------

    def test_a_stale_client_cannot_undo_a_repair(self):
        # The row was repaired E78.0 -> E78.00; this Mac has not pulled since
        # and sends what it still holds with an unrelated edit.
        problem = self.stored(icd.CHOL, 'E78.00')
        self.update(problem, concept_id=icd.CHOL, icd10_code='E78.0', is_controlled=True)
        self.assertEqual(problem.icd10_code, 'E78.00')
        self.assertTrue(problem.is_controlled)

    def test_a_stale_client_cannot_restore_the_old_tables_billable_pick(self):
        problem = self.stored(icd.DEPRESSION, 'F32.A')
        self.update(problem, concept_id=icd.DEPRESSION, icd10_code='F32.9')
        self.assertEqual(problem.icd10_code, 'F32.A')

    def test_a_stale_client_cannot_restore_a_conditional_pick(self):
        # Repaired E84.8 (cystic fibrosis) -> R74.8; this Mac still holds
        # E84.8 and sends it with an unrelated edit (2026-12-01).
        problem = self.stored(icd.LIVER, 'R74.8')
        self.update(problem, concept_id=icd.LIVER, icd10_code='E84.8', is_controlled=True)
        self.assertEqual(problem.icd10_code, 'R74.8')
        self.assertTrue(problem.is_controlled)

    def test_a_conditional_code_is_kept_on_create(self):
        # A Common Problem may stage one deliberately.
        self.assertEqual(self.create(concept_id=icd.BPH, icd10_code='N40.1').icd10_code, 'N40.1')

    def test_an_empty_code_does_not_blank_the_stored_one(self):
        problem = self.stored(icd.CHOL, 'E78.00')
        self.update(problem, concept_id=icd.CHOL, icd10_code='')
        self.assertEqual(problem.icd10_code, 'E78.00')

    def test_a_deliberate_billable_code_is_kept_on_update(self):
        problem = self.stored(icd.CHOL, 'E78.00')
        self.update(problem, icd10_code='K21.9')
        self.assertEqual(problem.icd10_code, 'K21.9')

    def test_recoding_a_problem_replaces_the_old_concepts_code(self):
        # Before: an empty incoming code left hypertension's I10 beside the
        # cough's SNOMED code.
        problem = self.stored(icd.HTN, 'I10')
        self.update(problem, concept_id=icd.COUGH, icd10_code='')
        self.assertEqual((problem.concept_id, problem.icd10_code), (icd.COUGH, 'R05.9'))

    def test_recoding_to_a_concept_with_no_code_blanks_the_old_one(self):
        problem = self.stored(icd.HTN, 'I10')
        self.update(problem, concept_id=icd.SPRAIN, icd10_code='')
        self.assertEqual(problem.icd10_code, '')

    def test_clearing_the_concept_keeps_the_code(self):
        # Clients send `conceptId ?? ""`; a code-less shell problem pushed
        # dirty must not take the stored code with it.
        problem = self.stored(icd.CHOL, 'E78.00')
        self.update(problem, concept_id='', icd10_code='')
        self.assertEqual(problem.icd10_code, 'E78.00')

    def test_coding_a_free_text_problem_assigns_its_code(self):
        problem = self.stored('', '')
        self.update(problem, concept_id=icd.CHOL)
        self.assertEqual(problem.icd10_code, 'E78.00')

    def test_an_update_that_mentions_neither_field_leaves_the_code_alone(self):
        problem = self.stored(icd.CHOL, 'E78.0')   # not yet repaired
        self.update(problem, is_controlled=True)
        self.assertEqual(problem.icd10_code, 'E78.0')

    def test_the_replacement_is_logged_with_the_client_that_sent_it(self):
        with self.assertLogs('smallbrain.icd_guard', level='INFO') as logs:
            self.client.post(
                f'/api/patient/{self.patient.id}/problem',
                data=json.dumps({'problem_name': 'Chol', 'concept_id': icd.CHOL, 'icd10_code': 'E78.0'}),
                content_type='application/json', HTTP_USER_AGENT='SBR1/71 CFNetwork')
        row = json.loads(logs.output[0].split(':', 2)[2])
        self.assertEqual(
            (row['reason'], row['incoming'], row['stored'], row['endpoint'], row['user_agent']),
            ('not_billable', 'E78.0', 'E78.00', 'create_problem', 'SBR1/71 CFNetwork'))

    # -- the Common Problems code picker ---------------------------------

    def test_the_code_picker_offers_only_billable_codes(self):
        res = self.client.get('/api/mapping/snomed-to-icd/', {'concept_id': icd.HTN})
        self.assertEqual([option['code'] for option in json.loads(res.content)], ['I10'])
        res = self.client.get('/api/mapping/snomed-to-icd/', {'concept_id': icd.SPRAIN})
        self.assertEqual(json.loads(res.content), [])


# ---------------------------------------------------------------------------
# Transcript word timing
# ---------------------------------------------------------------------------

class _TimingTestBase(_RBACTestBase):
    """Helpers shared by the word-timing suites."""

    WORDS = ['Good', 'morning,', 'how', 'are', 'you', 'feeling?']

    def _encounter(self, physician=None, patient=None, transcript='',
                   audio='e.m4a', recorder_status=2, starttime=None,
                   audio_end_offset=None):
        enc = Encounter.objects.create(
            physician=physician or self.attending,
            patient=patient or self.patient,
            stoptime=timezone.now(),
            recorder_status=recorder_status,
            transcript=transcript,
            audio_end_offset=audio_end_offset,
        )
        enc.audio = audio
        enc.save()
        if starttime is not None:
            Encounter.objects.filter(id=enc.id).update(starttime=starttime)
        return enc

    def _timing_url(self, enc, patient=None):
        return '/api/patient/%d/encounter/%d/transcript-timing' % (
            (patient or enc.patient).id, enc.id)

    def _timed_body(self, words=None, **overrides):
        words = list(self.WORDS if words is None else words)
        body = {
            'outcome': 'timed',
            'transcript': ' '.join(words),
            'words': words,
            'starts_ms': [index * 400 for index in range(len(words))],
            'durations_ms': [300] * len(words),
            'confidences': [90] * len(words),
            'audio_duration_ms': 61000,
            'engine': 'apple-speech;test',
        }
        body.update(overrides)
        return body

    def _post(self, enc, body, patient=None):
        return self.client.post(
            self._timing_url(enc, patient),
            data=json.dumps(body), content_type='application/json')

    def _row(self, enc, outcome='timed', words=None):
        words = list(self.WORDS if words is None else words)
        timed = outcome == 'timed'
        return EncounterTranscriptTiming.objects.create(
            encounter=enc, outcome=outcome,
            word_count=len(words) if timed else 0,
            transcript_sha256='a' * 64 if timed else '',
            payload=json.dumps({
                'words': words,
                'starts_ms': [0] * len(words),
                'durations_ms': [1] * len(words),
                'confidences': [50] * len(words),
            }, separators=(',', ':')) if timed else '',
        )


class UntimedEncounterListTests(_TimingTestBase):
    """`mobile_untimed_encounters` — what Settings -> Transcribe is offered.

    "Done" here is a timing ROW, not a non-empty transcript: a visit that
    already has words is still listed until it has been re-transcribed with
    timings, and a visit that can never be timed leaves once that is recorded.
    """

    URL = '/api/encounters/untimed'

    def _ids(self, user=None):
        self.assertTrue(self._login(user or self.attending))
        body = self.client.get(self.URL).json()
        self.assertTrue(body['success'])
        return [row['id'] for row in body['encounters']], body['total']

    def test_lists_a_visit_that_already_has_a_transcript(self):
        # The whole point of the new list: an existing transcript is not
        # "done", because it has no timings.
        enc = self._encounter(transcript='already has words')
        ids, total = self._ids()
        self.assertEqual(ids, [enc.id])
        self.assertEqual(total, 1)

    def test_lists_a_visit_with_no_transcript(self):
        enc = self._encounter()
        self.assertEqual(self._ids()[0], [enc.id])

    def test_a_timing_row_of_any_outcome_takes_the_visit_off_the_list(self):
        # `silent` and `no_audio` are done-signals too — without them the
        # remaining count could never reach zero.
        for outcome in ('timed', 'silent', 'no_audio'):
            self._row(self._encounter(), outcome=outcome)
        open_one = self._encounter()
        ids, total = self._ids()
        self.assertEqual(ids, [open_one.id])
        self.assertEqual(total, 1)

    def test_excludes_no_audio_and_unfinished_recordings(self):
        self._encounter(audio='')
        self._encounter(recorder_status=0)
        self._encounter(recorder_status=1)
        self.assertEqual(self._ids(), ([], 0))

    def test_does_not_list_a_colleagues_recording(self):
        PatientController.objects.create(
            patient=self.patient, physician=self.stranger_doc)
        self._encounter(physician=self.stranger_doc)
        self.assertEqual(self._ids(), ([], 0))

    def test_does_not_list_a_patient_the_caller_can_no_longer_see(self):
        self._encounter()
        PatientController.objects.filter(
            patient=self.patient, physician=self.attending).delete()
        self.assertEqual(self._ids(), ([], 0))

    def test_newest_first_and_limit_with_full_total(self):
        now = timezone.now()
        old = self._encounter(starttime=now - datetime.timedelta(days=30))
        new = self._encounter(starttime=now - datetime.timedelta(days=1))
        mid = self._encounter(starttime=now - datetime.timedelta(days=10))
        self.assertEqual(self._ids()[0], [new.id, mid.id, old.id])
        body = self.client.get(self.URL, {'limit': '2'}).json()
        self.assertEqual([r['id'] for r in body['encounters']], [new.id, mid.id])
        self.assertEqual(body['total'], 3)

    def test_carries_what_the_client_needs_to_transcribe(self):
        self._encounter(audio='recordings/visit.mp3', audio_end_offset=12.5)
        self.assertTrue(self._login(self.attending))
        row = self.client.get(self.URL).json()['encounters'][0]
        self.assertEqual(row['patient_id'], self.patient.id)
        self.assertEqual(row['audio_name'], 'visit.mp3')
        self.assertEqual(row['audio_end_offset'], 12.5)
        self.assertIsNotNone(row['start_time'])

    def test_does_not_read_transcripts_to_build_the_page(self):
        # These rows mostly HAVE a transcript; a page of 1,000 must not pull
        # megabytes of text it never sends.
        self._encounter(transcript='w ' * 5000)
        self.assertTrue(self._login(self.attending))
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries:
            self.client.get(self.URL)
        page_selects = [q['sql'] for q in queries
                        if 'emr_encounter' in q['sql'] and 'ORDER BY' in q['sql']]
        self.assertTrue(page_selects)
        for sql in page_selects:
            self.assertNotIn('`transcript`', sql)

    def test_bad_limit_and_method(self):
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL, {'limit': 'x'}).status_code, 400)
        self.assertEqual(self.client.post(self.URL).status_code, 405)
        self.client.logout()
        self.assertIn(self.client.get(self.URL).status_code, (302, 401, 403))


class EncounterTranscriptTimingWriteTests(_TimingTestBase):
    """`mobile_encounter_transcript_timing` — recording the result of timing
    one visit."""

    def test_timed_replaces_the_transcript_and_stores_the_words(self):
        enc = self._encounter(transcript='an older transcript of the visit')
        self.assertTrue(self._login(self.attending))
        resp = self._post(enc, self._timed_body())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['word_count'], len(self.WORDS))
        self.assertTrue(resp.json()['transcript_replaced'])

        enc.refresh_from_db()
        self.assertEqual(enc.transcript, ' '.join(self.WORDS))
        row = EncounterTranscriptTiming.objects.get(encounter=enc)
        self.assertEqual(row.outcome, 'timed')
        self.assertEqual(row.word_count, len(self.WORDS))
        self.assertEqual(row.audio_duration_ms, 61000)
        self.assertEqual(row.engine, 'apple-speech;test')
        self.assertEqual(row.created_by, self.attending)
        import hashlib
        self.assertEqual(
            row.transcript_sha256,
            hashlib.sha256(enc.transcript.encode('utf-8')).hexdigest())
        payload = json.loads(row.payload)
        self.assertEqual(payload['words'], self.WORDS)
        self.assertEqual(payload['starts_ms'], [0, 400, 800, 1200, 1600, 2000])
        self.assertEqual(len(payload['durations_ms']), len(self.WORDS))
        self.assertEqual(len(payload['confidences']), len(self.WORDS))

    def test_the_words_always_rebuild_the_transcript(self):
        # The invariant every reader relies on: word N of the transcript is
        # timing N.
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body())
        enc.refresh_from_db()
        row = EncounterTranscriptTiming.objects.get(encounter=enc)
        self.assertEqual(enc.transcript.split(' '), json.loads(row.payload)['words'])

    def test_non_ascii_words_survive(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        words = ['Sjögren’s', 'café', '37°C']
        self.assertEqual(self._post(enc, self._timed_body(words=words)).status_code, 200)
        self.assertEqual(
            json.loads(EncounterTranscriptTiming.objects.get(encounter=enc).payload)['words'],
            words)

    def test_a_transcript_that_does_not_match_its_words_is_refused(self):
        enc = self._encounter(transcript='original')
        self.assertTrue(self._login(self.attending))
        for bad in (
            self._timed_body(transcript='Good morning, how are you'),
            self._timed_body(transcript=' '.join(self.WORDS) + ' '),
            self._timed_body(transcript='  '.join(self.WORDS)),
        ):
            resp = self._post(enc, bad)
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json()['error'], 'transcript_words_mismatch')
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'original')
        self.assertFalse(EncounterTranscriptTiming.objects.filter(encounter=enc).exists())

    def test_malformed_bodies_are_refused_and_write_nothing(self):
        enc = self._encounter(transcript='original')
        self.assertTrue(self._login(self.attending))
        base = self._timed_body()
        bad_bodies = [
            {'outcome': 'nonsense'},
            {},
            self._timed_body(transcript=''),
            self._timed_body(words=[], transcript=''),
            dict(base, starts_ms=base['starts_ms'][:-1]),
            dict(base, durations_ms=base['durations_ms'] + [1]),
            dict(base, confidences=[101] * len(self.WORDS)),
            dict(base, confidences=[-2] * len(self.WORDS)),
            dict(base, starts_ms=[-2] * len(self.WORDS)),
            dict(base, starts_ms=[1.5] * len(self.WORDS)),
            dict(base, starts_ms=[True] * len(self.WORDS)),
            dict(base, starts_ms='nope'),
            dict(base, audio_duration_ms=-1),
            dict(base, audio_duration_ms='long'),
            # A word with a space inside still satisfies the join, and would
            # make "word N" ambiguous.
            dict(base, words=['Good morning,', 'how', 'are', 'you', 'feeling?'] + ['x'],
                 transcript='Good morning, how are you feeling? x'),
            dict(base, words=self.WORDS[:-1] + ['']),
            dict(base, words=self.WORDS[:-1] + [7]),
        ]
        for body in bad_bodies:
            resp = self._post(enc, body)
            self.assertEqual(resp.status_code, 400, (body, resp.content))
        resp = self.client.post(self._timing_url(enc), data='not json',
                                content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'original')
        self.assertFalse(EncounterTranscriptTiming.objects.filter(encounter=enc).exists())

    def test_too_many_words_is_refused(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        from apps.mobile_api import views
        with mock.patch.object(views, '_TIMING_MAX_WORDS', 3):
            self.assertEqual(self._post(enc, self._timed_body()).status_code, 400)

    def test_posting_again_replaces_rather_than_duplicates(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self._post(enc, self._timed_body()).status_code, 200)
        again = self._post(enc, self._timed_body(words=['Second', 'pass']))
        self.assertEqual(again.status_code, 200)
        self.assertEqual(EncounterTranscriptTiming.objects.filter(encounter=enc).count(), 1)
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'Second pass')
        self.assertEqual(EncounterTranscriptTiming.objects.get(encounter=enc).word_count, 2)

    def test_an_identical_repost_reports_nothing_replaced(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body())
        self.assertFalse(self._post(enc, self._timed_body()).json()['transcript_replaced'])

    # ---- who may write ----

    def test_a_colleague_with_access_may_not_replace_someone_elses_transcript(self):
        PatientController.objects.create(
            patient=self.patient, physician=self.stranger_doc)
        enc = self._encounter(transcript='original')
        self.assertTrue(self._login(self.stranger_doc))
        resp = self._post(enc, self._timed_body())
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()['error'], 'transcript_timing_forbidden')
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'original')

    def test_admin_and_team_nurse_may_not_write_either(self):
        enc = self._encounter(transcript='original')
        for user in (self.admin_user, self.team_nurse):
            self.assertTrue(self._login(user))
            self.assertEqual(self._post(enc, self._timed_body()).status_code, 403)
            self.client.logout()
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'original')

    def test_no_access_is_a_uniform_404(self):
        # The gate mobile_update_encounter lacks: a caller with no clinical
        # access learns nothing, not even that the encounter exists.
        enc = self._encounter(transcript='original')
        for user in (self.stranger_doc, self.stranger_nurse,
                     self.other_patient, self.no_profile):
            self.assertTrue(self._login(user))
            self.assertEqual(self._post(enc, self._timed_body()).status_code, 404)
            self.client.logout()
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'original')

    def test_the_recording_physician_loses_the_right_with_the_patient(self):
        enc = self._encounter(transcript='original')
        PatientController.objects.filter(
            patient=self.patient, physician=self.attending).delete()
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self._post(enc, self._timed_body()).status_code, 404)

    def test_encounter_must_belong_to_the_patient_in_the_url(self):
        PatientController.objects.create(
            patient=self.other_patient, physician=self.attending)
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        resp = self._post(enc, self._timed_body(), patient=self.other_patient)
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(EncounterTranscriptTiming.objects.exists())

    def test_requires_login_and_post(self):
        enc = self._encounter()
        self.assertIn(self._post(enc, self._timed_body()).status_code, (302, 401, 403))
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self._timing_url(enc)).status_code, 405)

    # ---- the end mark ----

    def test_a_result_made_under_a_stale_end_mark_is_refused(self):
        # The physician cut the visit short after this client read the list.
        # A transcript made from the whole file must not overwrite that.
        enc = self._encounter(transcript='', audio_end_offset=30.0)
        self.assertTrue(self._login(self.attending))
        resp = self._post(enc, self._timed_body())            # sent no mark
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()['error'], 'audio_end_offset_changed')
        self.assertEqual(resp.json()['audio_end_offset'], 30.0)
        resp = self._post(enc, self._timed_body(audio_end_offset=45.0))
        self.assertEqual(resp.status_code, 409)
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, '')
        self.assertFalse(EncounterTranscriptTiming.objects.exists())

    def test_a_result_made_under_the_current_end_mark_is_accepted(self):
        enc = self._encounter(audio_end_offset=30.0)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(
            self._post(enc, self._timed_body(audio_end_offset=30.0)).status_code, 200)

    def test_a_mark_sent_for_an_unmarked_visit_is_refused(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self.assertEqual(
            self._post(enc, self._timed_body(audio_end_offset=10.0)).status_code, 409)

    # ---- silent ----

    def test_silent_is_recorded_and_never_clears_an_existing_transcript(self):
        # A transcript is never cleared without a replacement in hand.
        enc = self._encounter(transcript='words from an earlier pass')
        self.assertTrue(self._login(self.attending))
        resp = self._post(enc, {'outcome': 'silent', 'audio_duration_ms': 4000})
        self.assertEqual(resp.status_code, 200)
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'words from an earlier pass')
        row = EncounterTranscriptTiming.objects.get(encounter=enc)
        self.assertEqual((row.outcome, row.word_count, row.payload), ('silent', 0, ''))
        self.assertEqual(row.audio_duration_ms, 4000)

    def test_silent_may_not_replace_a_timed_row(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body())
        resp = self._post(enc, {'outcome': 'silent'})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(EncounterTranscriptTiming.objects.get(encounter=enc).outcome, 'timed')

    def test_timed_may_replace_a_silent_row(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self._post(enc, {'outcome': 'silent'})
        self.assertEqual(self._post(enc, self._timed_body()).status_code, 200)
        self.assertEqual(EncounterTranscriptTiming.objects.get(encounter=enc).outcome, 'timed')

    # ---- no_audio ----

    def test_no_audio_is_recorded_when_the_server_finds_the_object_missing(self):
        enc = self._encounter(transcript='kept', audio='gone/missing.mp3')
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                side_effect=FileNotFoundError('File does not exist')):
            resp = self._post(enc, {'outcome': 'no_audio'})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(EncounterTranscriptTiming.objects.get(encounter=enc).outcome, 'no_audio')
        enc.refresh_from_db()
        self.assertEqual(enc.transcript, 'kept')

    def test_no_audio_is_refused_when_the_object_is_there(self):
        # The client's download failed for some other reason. Recording
        # "no audio" would take a good recording off the list for ever.
        enc = self._encounter(audio='present.mp3')
        self.assertTrue(self._login(self.attending))
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                return_value=1234):
            resp = self._post(enc, {'outcome': 'no_audio'})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()['error'], 'audio_present')
        self.assertFalse(EncounterTranscriptTiming.objects.exists())

    def test_no_audio_may_not_replace_a_timed_row(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body())
        with mock.patch.object(
                type(enc.audio), 'size', new_callable=mock.PropertyMock,
                side_effect=FileNotFoundError('x')):
            self.assertEqual(self._post(enc, {'outcome': 'no_audio'}).status_code, 409)

    # ---- the change signal ----

    def test_a_successful_write_bumps_the_patient_stamp(self):
        enc = self._encounter()
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body())
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_a_refused_write_does_not_bump_the_stamp(self):
        enc = self._encounter()
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body(transcript='mismatch'))
        self.assertFalse(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_the_log_line_carries_counts_and_never_the_words(self):
        enc = self._encounter(transcript='three words before')
        self.assertTrue(self._login(self.attending))
        with self.assertLogs('smallbrain.transcript_timing', level='INFO') as captured:
            self._post(enc, self._timed_body())
        line = json.loads(captured.records[0].getMessage())
        self.assertEqual(line['word_count'], len(self.WORDS))
        self.assertEqual(line['previous_word_count'], 3)
        self.assertTrue(line['transcript_replaced'])
        joined = ' '.join(r.getMessage() for r in captured.records)
        for word in self.WORDS + ['three', 'before']:
            self.assertNotIn(word, joined)


class EncounterTranscriptTimingReadTests(_TimingTestBase):
    """`mobile_encounter_transcript_timings` — a Mac fetching its own copy."""

    URL = '/api/encounters/transcript-timings'

    def _timed(self, **kwargs):
        enc = self._encounter(**kwargs)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self._post(enc, self._timed_body()).status_code, 200)
        self.client.logout()
        return enc

    def test_meta_returns_hash_and_count_only(self):
        enc = self._timed()
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'ids': str(enc.id), 'meta': '1'}).json()
        row = EncounterTranscriptTiming.objects.get(encounter=enc)
        self.assertEqual(body['timings'], [{
            'id': enc.id,
            'transcript_sha256': row.transcript_sha256,
            'word_count': len(self.WORDS),
        }])

    def test_full_returns_exactly_what_was_stored(self):
        enc = self._timed()
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.URL, {'ids': str(enc.id)})
        self.assertEqual(resp['Content-Type'], 'application/json')
        body = resp.json()
        self.assertTrue(body['success'])
        self.assertEqual(body['deferred'], [])
        (row,) = body['timings']
        self.assertEqual(row['id'], enc.id)
        self.assertEqual(row['word_count'], len(self.WORDS))
        self.assertEqual(row['audio_duration_ms'], 61000)
        self.assertEqual(row['engine'], 'apple-speech;test')
        self.assertEqual(row['format_version'], 1)
        self.assertEqual(row['payload']['words'], self.WORDS)
        self.assertEqual(row['payload']['starts_ms'], [0, 400, 800, 1200, 1600, 2000])
        self.assertEqual(row['payload']['durations_ms'], [300] * len(self.WORDS))
        self.assertEqual(row['payload']['confidences'], [90] * len(self.WORDS))

    def test_non_ascii_round_trips_through_the_spliced_response(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        words = ['Sjögren’s', 'café', '“quoted”', 'back\\slash']
        self.assertEqual(self._post(enc, self._timed_body(words=words)).status_code, 200)
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual(body['timings'][0]['payload']['words'], words)

    def test_silent_and_no_audio_rows_are_not_timings(self):
        silent = self._encounter()
        missing = self._encounter()
        self._row(silent, outcome='silent')
        self._row(missing, outcome='no_audio')
        self.assertTrue(self._login(self.attending))
        ids = '%d,%d' % (silent.id, missing.id)
        self.assertEqual(self.client.get(self.URL, {'ids': ids}).json()['timings'], [])
        self.assertEqual(
            self.client.get(self.URL, {'ids': ids, 'meta': '1'}).json()['timings'], [])

    def test_an_untimed_encounter_is_simply_absent(self):
        enc = self._encounter(transcript='words, no timing')
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.URL, {'ids': str(enc.id), 'meta': '1'}).json()
        self.assertEqual(body['timings'], [])

    def test_a_colleague_on_a_shared_chart_may_read(self):
        enc = self._timed()
        self.assertTrue(self._login(self.team_nurse))
        body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual([r['id'] for r in body['timings']], [enc.id])

    def test_an_inaccessible_patients_timing_is_not_returned(self):
        enc = self._timed()
        for user in (self.stranger_doc, self.stranger_nurse,
                     self.other_patient, self.no_profile):
            self.assertTrue(self._login(user))
            for params in ({'ids': str(enc.id)}, {'ids': str(enc.id), 'meta': '1'}):
                self.assertEqual(self.client.get(self.URL, params).json()['timings'], [])
            self.client.logout()

    def test_admin_may_read(self):
        enc = self._timed()
        self.assertTrue(self._login(self.admin_user))
        body = self.client.get(self.URL, {'ids': str(enc.id), 'meta': '1'}).json()
        self.assertEqual([r['id'] for r in body['timings']], [enc.id])

    def test_rows_over_the_byte_budget_are_deferred_not_dropped(self):
        encs = [self._timed() for _ in range(3)]
        self.assertTrue(self._login(self.attending))
        ids = ','.join(str(e.id) for e in encs)
        from apps.mobile_api import views
        one_row = len(EncounterTranscriptTiming.objects.get(encounter=encs[0]).payload) * 4
        with mock.patch.object(views, '_TIMING_RESPONSE_BYTE_BUDGET', one_row + 1):
            body = self.client.get(self.URL, {'ids': ids}).json()
        self.assertEqual([r['id'] for r in body['timings']], [encs[0].id])
        self.assertEqual(body['deferred'], [encs[1].id, encs[2].id])

    def test_one_row_larger_than_the_budget_still_comes_back(self):
        # Otherwise a single very long visit could never be fetched.
        enc = self._timed()
        self.assertTrue(self._login(self.attending))
        from apps.mobile_api import views
        with mock.patch.object(views, '_TIMING_RESPONSE_BYTE_BUDGET', 1):
            body = self.client.get(self.URL, {'ids': str(enc.id)}).json()
        self.assertEqual([r['id'] for r in body['timings']], [enc.id])
        self.assertEqual(body['deferred'], [])

    def test_bad_input_and_limits(self):
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.URL).status_code, 400)
        self.assertEqual(self.client.get(self.URL, {'ids': ''}).status_code, 400)
        self.assertEqual(self.client.get(self.URL, {'ids': 'a,b'}).status_code, 400)
        many = ','.join(str(n) for n in range(1, 52))
        self.assertEqual(self.client.get(self.URL, {'ids': many}).status_code, 400)
        # The meta form may name more, because it returns almost nothing.
        self.assertEqual(
            self.client.get(self.URL, {'ids': many, 'meta': '1'}).status_code, 200)
        too_many = ','.join(str(n) for n in range(1, 502))
        self.assertEqual(
            self.client.get(self.URL, {'ids': too_many, 'meta': '1'}).status_code, 400)

    def test_requires_login_and_rejects_post(self):
        self.assertIn(self.client.get(self.URL, {'ids': '1'}).status_code, (302, 401, 403))
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.post(self.URL, {'ids': '1'}).status_code, 405)


class TranscriptTimingInvalidationTests(_TimingTestBase):
    """A timing row is only true of the transcript, end mark and audio it was
    made with. Every other writer of those three must drop it."""

    def setUp(self):
        super().setUp()
        self.enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self._post(self.enc, self._timed_body()).status_code, 200)

    def _patch(self, body):
        return self.client.patch(
            '/api/patient/%d/encounter/%d' % (self.patient.id, self.enc.id),
            data=json.dumps(body), content_type='application/json')

    def _has_timing(self):
        return EncounterTranscriptTiming.objects.filter(encounter=self.enc).exists()

    def test_a_patch_that_changes_the_transcript_drops_the_timing(self):
        self.assertEqual(self._patch({'transcript': 'something else'}).status_code, 200)
        self.assertFalse(self._has_timing())

    def test_a_patch_that_empties_the_transcript_drops_the_timing(self):
        # The end-mark flow empties the transcript before re-transcribing.
        self.assertEqual(self._patch({'transcript': ''}).status_code, 200)
        self.assertFalse(self._has_timing())

    def test_a_patch_echoing_the_same_transcript_keeps_the_timing(self):
        # pushUpdateEncounter sends the transcript on every encounter update.
        self.assertEqual(
            self._patch({'transcript': ' '.join(self.WORDS), 'note': 'n'}).status_code, 200)
        self.assertTrue(self._has_timing())

    def test_a_patch_without_a_transcript_keeps_the_timing(self):
        self.assertEqual(self._patch({'note': 'only the note'}).status_code, 200)
        self.assertTrue(self._has_timing())

    def test_changing_the_end_mark_drops_the_timing(self):
        self.assertEqual(self._patch({'audio_end_offset': 12.0}).status_code, 200)
        self.assertFalse(self._has_timing())

    def test_echoing_an_unchanged_end_mark_keeps_the_timing(self):
        self.assertEqual(self._patch({'audio_end_offset': None}).status_code, 200)
        self.assertTrue(self._has_timing())

    def test_a_dropped_visit_returns_to_the_untimed_list(self):
        self.assertEqual(self.client.get('/api/encounters/untimed').json()['total'], 0)
        self._patch({'transcript': 'something else'})
        body = self.client.get('/api/encounters/untimed').json()
        self.assertEqual([r['id'] for r in body['encounters']], [self.enc.id])

    def test_silent_and_no_audio_rows_are_dropped_by_a_new_transcript_too(self):
        for outcome in ('silent', 'no_audio'):
            EncounterTranscriptTiming.objects.filter(encounter=self.enc).delete()
            Encounter.objects.filter(id=self.enc.id).update(transcript='')
            self._row(self.enc, outcome=outcome)
            self.assertEqual(self._patch({'transcript': 'words arrived'}).status_code, 200)
            self.assertFalse(self._has_timing(), outcome)

    def test_a_retried_audio_upload_drops_the_timing(self):
        import uuid
        client_uuid = uuid.uuid4()
        Encounter.objects.filter(id=self.enc.id).update(client_uuid=client_uuid)
        resp = self.client.post(
            '/api/patient/%d/encounter/upload-audio' % self.patient.id,
            {'file': SimpleUploadedFile('again.m4a', b'audio-bytes'),
             'client_uuid': str(client_uuid)})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()['id'], self.enc.id)
        self.assertFalse(self._has_timing())

    def test_deleting_the_encounter_removes_its_timing(self):
        self.enc.delete()
        self.assertFalse(EncounterTranscriptTiming.objects.exists())


class TranscriptTimingStaysOutOfPatientFullTests(_TimingTestBase):
    """The reason this is a side table: opening a chart must not pay for it."""

    def test_patient_full_never_reads_the_timing_table(self):
        enc = self._encounter()
        self.assertTrue(self._login(self.attending))
        self._post(enc, self._timed_body())
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries:
            resp = self.client.get('/api/patient/%d/full' % self.patient.id)
        self.assertEqual(resp.status_code, 200)
        touched = [q['sql'] for q in queries
                   if 'emr_encountertranscripttiming' in q['sql']]
        self.assertEqual(touched, [])
        self.assertNotIn('starts_ms', resp.content.decode())


class MobileTodoSuggestionsTests(_RBACTestBase):
    """GET /api/patient/<pid>/problem/<problem_id>/todo-suggestions — what the
    calling physician usually orders on this kind of problem.

    The counting rule is tested in `emr/tests/test_todo_suggestions.py`; this
    is the door: who may ask, whose habits they get, and the switch that turns
    it off for everyone.
    """

    DM2 = '44054006'

    def setUp(self):
        super().setUp()
        self.problem = Problem.objects.create(
            patient=self.patient, problem_name='Diabetes mellitus type 2 (disorder)',
            concept_id=self.DM2)
        self.url = '/api/patient/%d/problem/%d/todo-suggestions' % (self.patient.id, self.problem.id)

    def _stat(self, title, orders, opens, physician=None, key=None, due_months=None):
        return TodoSuggestionStat.objects.create(
            physician_user_id=(physician or self.attending).id,
            problem_key=key or 'c:' + self.DM2,
            title_key=title.lower(), title=title,
            n_orders=orders, n_opens=opens, n_patients=12, built_on=timezone.now(),
            usual_due_months=due_months)

    def _todo(self, title, created_on, accomplished=False):
        todo = ToDo.objects.create(
            patient=self.patient, problem=self.problem, todo=title, accomplished=accomplished)
        ToDo.objects.filter(id=todo.id).update(created_on=created_on)
        return todo

    def test_a_narrower_diagnosis_gets_the_broader_ones_titles(self):
        """2026-12-15: a coded problem with no titles of its own borrows those
        of the broader diagnosis it falls under; `problem_key` stays its own,
        because the app files dismissals under it."""
        from emr import snomed_hierarchy
        snomed_hierarchy.use_links([('9990001', self.DM2)])
        self.addCleanup(snomed_hierarchy.use_links, None)
        Problem.objects.filter(id=self.problem.id).update(concept_id='9990001')
        self._stat('A1C', 62, 200)
        self.assertTrue(self._login(self.attending))
        body = self.client.get(self.url).json()
        self.assertEqual([s['title'] for s in body['suggestions']], ['A1C'])
        self.assertEqual(body['problem_key'], 'c:9990001')
        self.assertEqual(body['based_on'], 'c:' + self.DM2)

    def test_a_physician_gets_their_habits_most_often_ordered_first(self):
        self._stat('microalbumin', 20, 200)
        self._stat('A1C', 62, 200)
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body['success'])
        self.assertTrue(body['enabled'])
        self.assertEqual(body['problem_key'], 'c:' + self.DM2)
        self.assertTrue(body['built_on'].endswith('Z'))
        self.assertEqual([s['title'] for s in body['suggestions']], ['A1C', 'microalbumin'])
        first = body['suggestions'][0]
        self.assertEqual(
            (first['key'], first['orders'], first['opens'], first['patients'], first['probability']),
            ('a1c', 62, 200, 12, 0.31))
        # This patient has never had it.
        self.assertIsNone(first['last_ordered_on'])
        self.assertIsNone(first['pending_since'])

    def test_each_suggestion_carries_its_usual_due_months_or_null(self):
        self._stat('annual', 62, 200, due_months=13)
        self._stat('microalbumin', 20, 200)
        self.assertTrue(self._login(self.attending))
        by_key = {s['key']: s for s in self.client.get(self.url).json()['suggestions']}
        self.assertEqual(by_key['annual']['due_months'], 13)
        self.assertIn('due_months', by_key['microalbumin'])
        self.assertIsNone(by_key['microalbumin']['due_months'])

    def test_each_suggestion_says_when_this_patient_last_had_it(self):
        self._stat('A1C', 62, 200)
        self._stat('microalbumin', 20, 200)
        march = datetime.datetime(2026, 3, 12, 15, 0, tzinfo=datetime.timezone.utc)
        june = datetime.datetime(2026, 6, 2, 15, 0, tzinfo=datetime.timezone.utc)
        self._todo('A1C', march, accomplished=True)
        self._todo('a1c.', june)
        self._todo('Microalbumin', march, accomplished=True)
        self.assertTrue(self._login(self.attending))
        by_key = {s['key']: s for s in self.client.get(self.url).json()['suggestions']}
        self.assertEqual(by_key['a1c']['last_ordered_on'], '2026-06-02T15:00:00Z')
        self.assertEqual(by_key['a1c']['pending_since'], '2026-06-02T15:00:00Z')
        self.assertEqual(by_key['microalbumin']['last_ordered_on'], '2026-03-12T15:00:00Z')
        self.assertIsNone(by_key['microalbumin']['pending_since'])

    def test_a_patient_the_caller_cannot_see_answers_404(self):
        self._stat('A1C', 62, 200, physician=self.stranger_doc)
        self.assertTrue(self._login(self.stranger_doc))
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 404)
        self.assertNotIn('suggestions', resp.json())

    def test_a_problem_on_another_chart_answers_404(self):
        theirs = Problem.objects.create(
            patient=self.other_patient, problem_name='Gout (disorder)', concept_id='90560007')
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(
            '/api/patient/%d/problem/%d/todo-suggestions' % (self.patient.id, theirs.id))
        self.assertEqual(resp.status_code, 404)

    def test_other_roles_get_an_empty_list_not_an_error(self):
        # Physicians only (owner decision). A nurse or an admin with access to
        # the chart is answered, quietly, with nothing.
        self._stat('A1C', 62, 200)
        self._stat('A1C', 62, 200, physician=self.team_nurse)
        self._stat('A1C', 62, 200, physician=self.admin_user)
        for user in (self.team_nurse, self.admin_user):
            self.client.logout()
            self.assertTrue(self._login(user))
            resp = self.client.get(self.url)
            self.assertEqual(resp.status_code, 200, user.username)
            self.assertEqual(resp.json(), {'success': True, 'enabled': True, 'suggestions': []})

    def test_a_physician_is_never_offered_a_colleagues_habits(self):
        colleague = User.objects.create_user(username='doc_c', password='top_secret')
        UserProfile.objects.create(user=colleague, role='physician')
        PatientController.objects.create(patient=self.patient, physician=colleague)
        self._stat('A1C', 62, 200)
        self.assertTrue(self._login(colleague))
        body = self.client.get(self.url).json()
        self.assertEqual(body['suggestions'], [])
        self.assertIsNone(body['built_on'])

    def test_a_different_kind_of_problem_has_its_own_list(self):
        self._stat('lipids', 62, 200, key='c:38341003')
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.url).json()['suggestions'], [])

    def test_the_switch_turns_it_off_for_everyone(self):
        self._stat('A1C', 62, 200)
        self.assertTrue(self._login(self.attending))
        with self.settings(TODO_SUGGESTIONS_ENABLED=False):
            resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'success': True, 'enabled': False, 'suggestions': []})

    def test_the_switch_does_not_open_a_chart_the_caller_cannot_see(self):
        self.assertTrue(self._login(self.stranger_doc))
        with self.settings(TODO_SUGGESTIONS_ENABLED=False):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_only_get_is_allowed(self):
        self.assertTrue(self._login(self.attending))
        for method in (self.client.post, self.client.patch, self.client.delete):
            self.assertEqual(method(self.url).status_code, 405)

    def test_an_unauthenticated_request_is_turned_away(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_it_only_reads(self):
        self._stat('A1C', 62, 200)
        self._todo('A1C', timezone.now())
        self.assertTrue(self._login(self.attending))
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(self.url).status_code, 200)
        writes = [q['sql'] for q in queries
                  if q['sql'].lstrip().split(' ', 1)[0].upper() in ('INSERT', 'UPDATE', 'DELETE')
                  and 'django_session' not in q['sql']]
        self.assertEqual(writes, [])
        self.assertFalse(PatientMutationStamp.objects.filter(patient=self.patient).exists())



class MobileTodoProblemLinkTests(_RBACTestBase):
    """POST/DELETE `/api/patient/<pid>/todo/<todo_id>/link/problem/<problem_id>`
    — a todo that is ALSO for another problem (`TodoProblem`, 2026-10-16).

    Pins the owner's decisions: the home problem stays the todo's problem and
    is never also an extra; a link writes no activity row on either end; and
    a link never changes any problem's `authenticated`, the home problem's
    included."""

    def setUp(self):
        super().setUp()
        self.home = Problem.objects.create(patient=self.patient, problem_name='Diabetes')
        self.extra = Problem.objects.create(patient=self.patient, problem_name='Hypertension')
        self.third = Problem.objects.create(patient=self.patient, problem_name='Hyperlipidemia')
        self.todo = ToDo.objects.create(
            todo='cbc, cmp, lipids', patient=self.patient,
            user=self.attending, problem=self.home)
        self.url = self._url(self.todo, self.extra)

    def _url(self, todo, problem, patient=None):
        pid = (patient or self.patient).id
        return f'/api/patient/{pid}/todo/{todo.id}/link/problem/{problem.id}'

    def _activity_counts(self):
        return (ProblemActivity.objects.count(), TodoActivity.objects.count())

    # -- writes --------------------------------------------------------

    def test_post_creates_the_link_with_its_author(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self.url)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data['success'])
        self.assertTrue(data['created'])
        link = TodoProblem.objects.get(todo=self.todo, problem=self.extra)
        self.assertEqual(data['id'], link.id)
        self.assertEqual(link.author, self.attending)
        # The home problem is untouched: the todo is still listed under it.
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.problem, self.home)

    def test_post_twice_returns_the_same_row(self):
        self.assertTrue(self._login(self.attending))
        first = self.client.post(self.url).json()
        second = self.client.post(self.url).json()
        self.assertFalse(second['created'])
        self.assertEqual(first['id'], second['id'])
        self.assertEqual(TodoProblem.objects.filter(todo=self.todo).count(), 1)

    def test_delete_removes_the_link_and_a_missing_link_still_succeeds(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.extra, author=self.attending)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.delete(self.url).status_code, 200)
        self.assertFalse(TodoProblem.objects.filter(todo=self.todo).exists())
        resp = self.client.delete(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'success': True})

    def test_delete_leaves_the_todos_other_links_alone(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        TodoProblem.objects.create(todo=self.todo, problem=self.third)
        self.assertTrue(self._login(self.attending))
        self.client.delete(self.url)
        self.assertEqual(
            list(TodoProblem.objects.filter(todo=self.todo).values_list('problem_id', flat=True)),
            [self.third.id])

    def test_linking_the_home_problem_is_a_no_op(self):
        self.assertTrue(self._login(self.attending))
        resp = self.client.post(self._url(self.todo, self.home))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {'success': True, 'id': None, 'created': False, 'home': True})
        self.assertFalse(TodoProblem.objects.exists())

    def test_the_pair_is_unique_in_the_database(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TodoProblem.objects.create(todo=self.todo, problem=self.extra)

    def test_deleting_the_problem_or_the_todo_takes_the_link_with_it(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        TodoProblem.objects.create(todo=self.todo, problem=self.third)
        self.extra.delete()
        self.assertEqual(TodoProblem.objects.count(), 1)
        self.todo.delete()
        self.assertEqual(TodoProblem.objects.count(), 0)

    # -- silent: no activity, no authentication -----------------------

    def test_adding_and_removing_writes_no_activity_row_anywhere(self):
        self.assertTrue(self._login(self.attending))
        before = self._activity_counts()
        self.client.post(self.url)
        self.client.delete(self.url)
        self.assertEqual(self._activity_counts(), before)

    def test_a_physician_link_authenticates_no_problem(self):
        self.assertTrue(self._login(self.attending))
        self.client.post(self.url)
        self.client.delete(self._url(self.todo, self.third))
        for p in (self.home, self.extra, self.third):
            p.refresh_from_db()
            self.assertFalse(p.authenticated, p.problem_name)

    def test_a_non_physician_link_clears_no_problem(self):
        Problem.objects.filter(patient=self.patient).update(authenticated=True)
        self.assertTrue(self._login(self.team_nurse))
        self.assertEqual(self.client.post(self.url).status_code, 200)
        self.assertEqual(self.client.delete(self.url).status_code, 200)
        for p in (self.home, self.extra, self.third):
            p.refresh_from_db()
            self.assertTrue(p.authenticated, p.problem_name)

    def test_the_patient_stamp_moves_so_other_macs_pull(self):
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self.assertTrue(self._login(self.attending))
        self.client.post(self.url)
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self.client.delete(self.url)
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    # -- who and what --------------------------------------------------

    def test_a_team_nurse_may_link(self):
        self.assertTrue(self._login(self.team_nurse))
        self.assertEqual(self.client.post(self.url).status_code, 200)
        self.assertTrue(TodoProblem.objects.filter(todo=self.todo, problem=self.extra).exists())

    def test_someone_who_cannot_see_the_chart_gets_404_and_writes_nothing(self):
        for user in (self.stranger_doc, self.stranger_nurse, self.other_patient, self.no_profile):
            self.client.logout()
            self.assertTrue(self._login(user))
            self.assertEqual(self.client.post(self.url).status_code, 404, user.username)
            self.assertEqual(self.client.delete(self.url).status_code, 404, user.username)
        self.assertFalse(TodoProblem.objects.exists())

    def test_both_ends_must_belong_to_the_patient_in_the_url(self):
        other_problem = Problem.objects.create(patient=self.other_patient, problem_name='Elsewhere')
        other_todo = ToDo.objects.create(todo='x', patient=self.other_patient, problem=other_problem)
        self.assertTrue(self._login(self.admin_user))
        self.assertEqual(self.client.post(self._url(self.todo, other_problem)).status_code, 404)
        self.assertEqual(self.client.post(self._url(other_todo, self.extra)).status_code, 404)
        self.assertEqual(self.client.delete(self._url(self.todo, other_problem)).status_code, 404)
        self.assertFalse(TodoProblem.objects.exists())

    def test_only_post_and_delete(self):
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.patch(self.url).status_code, 405)

    def test_an_unauthenticated_request_is_turned_away(self):
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertFalse(TodoProblem.objects.exists())

    # -- moving the todo -----------------------------------------------

    def _move(self, problem):
        return self.client.patch(
            f'/api/patient/{self.patient.id}/todo/{self.todo.id}',
            data=json.dumps({'problem_id': problem.id}),
            content_type='application/json')

    def test_moving_onto_an_extra_removes_that_link_and_does_not_keep_the_old_home(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        TodoProblem.objects.create(todo=self.todo, problem=self.third)
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self._move(self.extra).status_code, 200)
        self.todo.refresh_from_db()
        self.assertEqual(self.todo.problem, self.extra)
        self.assertEqual(
            sorted(TodoProblem.objects.filter(todo=self.todo).values_list('problem_id', flat=True)),
            [self.third.id])

    def test_moving_elsewhere_keeps_the_extras(self):
        other = Problem.objects.create(patient=self.patient, problem_name='Fatigue')
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        self.assertTrue(self._login(self.attending))
        self._move(other)
        self.assertEqual(
            list(TodoProblem.objects.filter(todo=self.todo).values_list('problem_id', flat=True)),
            [self.extra.id])

    def test_an_edit_that_does_not_move_the_todo_keeps_the_extras(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        self.assertTrue(self._login(self.attending))
        self._move(self.home)
        self.assertEqual(TodoProblem.objects.filter(todo=self.todo).count(), 1)

    # -- what the app pulls --------------------------------------------

    def _full_todo(self, sections='todos'):
        self.assertTrue(self._login(self.attending))
        body = self.client.get(f'/api/patient/{self.patient.id}/full?sections={sections}').json()
        return next(t for t in body['todos'] if t['id'] == self.todo.id)

    def test_patient_full_sends_the_extras_in_link_order(self):
        TodoProblem.objects.create(todo=self.todo, problem=self.third)
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        todo = self._full_todo()
        self.assertEqual(todo['extra_problem_ids'], [self.third.id, self.extra.id])
        self.assertEqual(todo['problem_id'], self.home.id)

    def test_patient_full_sends_an_empty_list_not_a_missing_key(self):
        self.assertEqual(self._full_todo('encounters')['extra_problem_ids'], [])

    def test_patient_full_never_lists_the_home_problem_as_an_extra(self):
        # A row that names the home (written before a move, or by hand) is
        # not an extra: the app must never see the home problem twice.
        TodoProblem.objects.create(todo=self.todo, problem=self.home)
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        self.assertEqual(self._full_todo()['extra_problem_ids'], [self.extra.id])

    def test_my_tagged_todos_sends_the_extras_too(self):
        TaggedToDoOrder.objects.create(todo=self.todo, user=self.attending)
        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        self.assertTrue(self._login(self.attending))
        body = self.client.get('/api/my-tagged-todos/').json()
        todo = next(t for t in body['todos'] if t['id'] == self.todo.id)
        self.assertEqual(todo['extra_problem_ids'], [self.extra.id])

    def test_extras_add_no_per_todo_query_to_patient_full(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.assertTrue(self._login(self.attending))

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(f'/api/patient/{self.patient.id}/full?sections=todos')
            return len(ctx.captured_queries)

        TodoProblem.objects.create(todo=self.todo, problem=self.extra)
        with_one = count()
        for i in range(8):
            t = ToDo.objects.create(todo=f'order {i}', patient=self.patient, problem=self.home)
            TodoProblem.objects.create(todo=t, problem=self.extra)
            TodoProblem.objects.create(todo=t, problem=self.third)
        self.assertEqual(count(), with_one)


@override_settings(PATIENT_FULL_ACCESS_ENFORCED=True)
class MobilePatientFullAccessTests(_RBACTestBase):
    """`mobile_patient_full` answers only for a chart the caller may see,
    while `PATIENT_FULL_ACCESS_ENFORCED` is on, as it is by default (see the
    report-only tests below for the switched-off behaviour).

    Until 2026-10-22 it checked only that someone was signed in, so any
    account — a patient's included — could read any chart by id.

    The refusal is a 404 with a JSON body, NEVER a 403: the app reads 401 and
    403 as "signed out" (`APIError.isSessionExpired`) and ends the session,
    and a physician on a shared clinic Mac can open a chart another login
    pulled, so this refusal is met in ordinary use. A 404 fails that one
    chart's load and leaves the session alone.
    """

    def _get(self, user, patient_id=None, **params):
        self.assertTrue(self._login(user))
        return self.client.get(
            '/api/patient/%d/full' % (patient_id or self.patient.id), params)

    def _assert_refused(self, resp):
        self.assertEqual(resp.status_code, 404)
        body = resp.json()
        self.assertEqual(body['error'], 'patient_unavailable')
        self.assertNotIn('problems', body)
        self.assertNotIn('patient', body)

    def setUp(self):
        super().setUp()
        Problem.objects.create(patient=self.patient, problem_name='Hypertension')

    def test_staff_with_access_are_answered(self):
        for user in (self.attending, self.team_nurse, self.admin_user):
            resp = self._get(user)
            self.assertEqual(resp.status_code, 200, user.username)
            self.assertEqual(
                [p['problem_name'] for p in resp.json()['problems']], ['Hypertension'])

    def test_a_patient_reads_their_own_chart(self):
        self.assertEqual(self._get(self.patient).status_code, 200)

    def test_staff_without_access_are_refused(self):
        for user in (self.stranger_doc, self.stranger_nurse):
            self._assert_refused(self._get(user))

    def test_another_patient_is_refused(self):
        self._assert_refused(self._get(self.other_patient))

    def test_a_user_without_a_role_is_refused(self):
        self._assert_refused(self._get(self.no_profile))

    def test_a_section_fetch_is_refused_too(self):
        # The app's per-section loads go through the same route.
        self._assert_refused(self._get(self.stranger_doc, sections='todos'))

    def test_an_unknown_id_is_answered_like_an_inaccessible_one(self):
        # Uniform, so nothing about which ids exist is revealed.
        self._assert_refused(self._get(self.attending, patient_id=999999))
        self._assert_refused(self._get(self.admin_user, patient_id=999999))

    def test_a_staff_member_is_not_a_patient_chart(self):
        # Admins may read every PATIENT; a staff account's id is not a chart.
        self._assert_refused(self._get(self.admin_user, patient_id=self.attending.id))


class MobilePatientFullReportOnlyTests(_RBACTestBase):
    """With `PATIENT_FULL_ACCESS_ENFORCED` switched off (the emergency
    switch), a request the check would refuse is served and logged."""

    LOGGER = 'smallbrain.patient_access'

    def setUp(self):
        super().setUp()
        Problem.objects.create(patient=self.patient, problem_name='Hypertension')

    def test_enforcement_is_on_unless_the_environment_turns_it_off(self):
        from django.conf import settings
        self.assertTrue(settings.PATIENT_FULL_ACCESS_ENFORCED)

    @override_settings(PATIENT_FULL_ACCESS_ENFORCED=False)
    def test_a_request_it_would_refuse_is_served_and_logged(self):
        self.assertTrue(self._login(self.stranger_nurse))
        with self.assertLogs(self.LOGGER, level='WARNING') as logs:
            resp = self.client.get('/api/patient/%d/full' % self.patient.id)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [p['problem_name'] for p in resp.json()['problems']], ['Hypertension'])
        [line] = logs.records
        entry = json.loads(line.getMessage())
        self.assertEqual(entry['event'], 'patient_full_would_refuse')
        self.assertEqual(entry['user_id'], self.stranger_nurse.id)
        self.assertEqual(entry['role'], 'nurse')
        self.assertEqual(entry['patient_id'], self.patient.id)

    def test_an_allowed_request_logs_nothing(self):
        self.assertTrue(self._login(self.attending))
        with self.assertNoLogs(self.LOGGER, level='WARNING'):
            resp = self.client.get('/api/patient/%d/full' % self.patient.id)
        self.assertEqual(resp.status_code, 200)

    @override_settings(PATIENT_FULL_ACCESS_ENFORCED=True)
    def test_an_enforced_refusal_is_logged_as_refused(self):
        self.assertTrue(self._login(self.stranger_doc))
        with self.assertLogs(self.LOGGER, level='WARNING') as logs:
            resp = self.client.get('/api/patient/%d/full' % self.patient.id)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(json.loads(logs.records[0].getMessage())['event'],
                         'patient_full_refused')


class ChartSearchListTests(_RBACTestBase):
    """`mobile_search_charts`: the charts a login may search, and when each
    last changed.

    The list is the app's access list for search — a chart that is not on it
    is never answered from, whatever the Mac's index holds — so most of these
    are about who sees which row.
    """

    URL = '/api/search/charts'

    def _rows(self, user):
        self.assertTrue(self._login(user))
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 200)
        return resp.json()['patients']

    def _ids(self, user):
        return {row['id'] for row in self._rows(user)}

    def test_a_physician_lists_their_own_patients_only(self):
        self.assertEqual(self._ids(self.attending), {self.patient.id})

    def test_a_team_nurse_lists_the_team_physicians_patients(self):
        self.assertEqual(self._ids(self.team_nurse), {self.patient.id})

    def test_staff_with_no_patients_list_none(self):
        self.assertEqual(self._ids(self.stranger_doc), set())
        self.assertEqual(self._ids(self.stranger_nurse), set())

    def test_an_admin_lists_every_patient(self):
        self.assertEqual(
            self._ids(self.admin_user), {self.patient.id, self.other_patient.id})

    def test_the_list_agrees_with_the_per_patient_gate(self):
        # The per-chart endpoint answers through `_assert_patient_access`; a
        # chart listed here that it then refused would sit in the Mac's queue
        # failing forever, and one it allowed but this left out could never
        # be searched.
        from apps.mobile_api.views import _assert_patient_access
        for user in (self.attending, self.stranger_doc, self.team_nurse,
                     self.stranger_nurse, self.admin_user):
            listed = self._ids(user)
            for candidate in (self.patient, self.other_patient):
                self.assertEqual(
                    candidate.id in listed,
                    _assert_patient_access(user, candidate.id),
                    '%s / %s' % (user.username, candidate.username))

    def test_patients_and_users_without_a_role_are_refused(self):
        for user in (self.patient, self.no_profile):
            self.assertTrue(self._login(user))
            resp = self.client.get(self.URL)
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.json()['error'], 'staff_only')

    def test_a_signed_out_request_is_sent_to_login(self):
        self.assertEqual(self.client.get(self.URL).status_code, 302)

    def test_only_get_is_accepted(self):
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.post(self.URL).status_code, 405)

    def test_an_inactive_patient_is_listed_as_inactive(self):
        self.patient.is_active = False
        self.patient.save()
        [row] = self._rows(self.attending)
        self.assertEqual(row['id'], self.patient.id)
        self.assertFalse(row['is_active'])

    def test_server_time_is_z_suffixed(self):
        self.assertTrue(self._login(self.attending))
        self.assertTrue(self.client.get(self.URL).json()['server_time'].endswith('Z'))

    def test_changed_at_is_null_when_nothing_was_recorded(self):
        [row] = self._rows(self.attending)
        self.assertIsNone(row['changed_at'])

    def test_changed_at_is_the_newest_of_the_three_signals(self):
        # Document text and My Story entries are written by endpoints that do
        # not move the patient stamp, so both are read beside it.
        from apps.mobile_api.views import _iso_z
        base = timezone.now() - datetime.timedelta(days=10)

        def changed_at():
            [row] = self._rows(self.attending)
            return row['changed_at']

        stamp = PatientMutationStamp.objects.create(
            patient=self.patient, last_mutation_at=base)
        self.assertEqual(changed_at(), _iso_z(base))

        document = Document.objects.create(
            author=self.attending, patient=self.patient,
            document_name='labs', extracted_text='potassium 4.1')
        Document.objects.filter(id=document.id).update(
            extracted_text_at=base + datetime.timedelta(days=1))
        self.assertEqual(changed_at(), _iso_z(base + datetime.timedelta(days=1)))

        entry = MyStoryTextComponentEntry.objects.create(
            text='quit smoking', patient=self.patient, author=self.attending)
        MyStoryTextComponentEntry.objects.filter(id=entry.id).update(
            datetime=base + datetime.timedelta(days=2))
        self.assertEqual(changed_at(), _iso_z(base + datetime.timedelta(days=2)))

        stamp.last_mutation_at = base + datetime.timedelta(days=3)
        stamp.save()
        self.assertEqual(changed_at(), _iso_z(base + datetime.timedelta(days=3)))

    def test_another_patients_changes_do_not_move_this_chart(self):
        PatientMutationStamp.objects.create(
            patient=self.other_patient, last_mutation_at=timezone.now())
        [row] = self._rows(self.attending)
        self.assertIsNone(row['changed_at'])

    def test_changed_at_reads_an_index_not_the_documents(self):
        # 2026-11-06: with no index on (patient, extracted_text_at), the
        # document half of `_search_changed_at` read every document ROW, each
        # carrying its fax text inline after the 2026-11 text backfill. On
        # production's db-f1-micro the list call passed the app's 60 s
        # timeout, the app re-asked while the server was still working, and
        # chart loads queued behind the abandoned queries. Ask MySQL how it
        # answers the query the function really sends, for each kind of
        # login: from the index alone, never the rows.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from apps.mobile_api.views import _accessible_patient_ids, _search_changed_at
        if connection.vendor != 'mysql':
            self.skipTest('query plans are checked on MySQL, which production runs')

        for n in range(3):
            Document.objects.create(
                author=self.attending, patient=self.patient,
                document_name='fax %d' % n, extracted_text='potassium 4.1 ' * 300)
        Document.objects.update(extracted_text_at=timezone.now())

        for user in (self.attending, self.team_nurse):
            with CaptureQueriesContext(connection) as queries:
                _search_changed_at(_accessible_patient_ids(user))
            [sql] = [q['sql'] for q in queries.captured_queries
                     if 'FROM `emr_document`' in q['sql']]
            with connection.cursor() as cursor:
                cursor.execute('EXPLAIN FORMAT=TREE ' + sql)
                plan = cursor.fetchone()[0]
            self.assertIn('Covering index', plan, '%s:\n%s' % (user.username, plan))
            self.assertIn('emr_doc_patient_text_at', plan, '%s:\n%s' % (user.username, plan))


class SearchListTimingReportTests(_RBACTestBase):
    """`report_search_list_timing`: the read-only production check of the
    chart-search list query (2026-11-06)."""

    def _report(self):
        from django.core.management import call_command
        out = io.StringIO()
        call_command('report_search_list_timing', stdout=out)
        return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    def test_one_line_per_active_staff_login_then_a_summary(self):
        lines = self._report()
        logins = {line['user_id']: line for line in lines if line['kind'] == 'login'}
        self.assertEqual(lines[-1]['kind'], 'summary')
        for user in (self.attending, self.team_nurse, self.admin_user,
                     self.stranger_doc, self.stranger_nurse):
            self.assertIn(user.id, logins, user.username)
        self.assertNotIn(self.patient.id, logins)
        self.assertEqual(logins[self.attending.id]['patients'], 1)
        self.assertEqual(logins[self.team_nurse.id]['patients'], 1)
        self.assertEqual(logins[self.stranger_nurse.id]['patients'], 0)
        self.assertEqual(lines[-1]['logins'], len(logins))

    def test_it_says_whether_the_plan_uses_the_index(self):
        from django.db import connection
        if connection.vendor != 'mysql':
            self.skipTest('query plans are checked on MySQL, which production runs')
        Document.objects.create(
            author=self.attending, patient=self.patient,
            document_name='labs', extracted_text='potassium 4.1 ' * 300)
        Document.objects.update(extracted_text_at=timezone.now())
        lines = self._report()
        logins = {line['user_id']: line for line in lines if line['kind'] == 'login'}
        for user in (self.attending, self.team_nurse):
            self.assertTrue(logins[user.id]['document_plan_uses_index'], logins[user.id])
            self.assertEqual(logins[user.id]['charts_with_a_change'], 1)
        self.assertNotIn('document_plan_uses_index', logins[self.stranger_nurse.id])
        self.assertTrue(lines[-1]['every_plan_uses_index'])

    def test_nothing_is_written(self):
        before = (Document.objects.count(), PatientMutationStamp.objects.count())
        self._report()
        self.assertEqual((Document.objects.count(), PatientMutationStamp.objects.count()), before)


class ChartSearchTextTests(_RBACTestBase):
    """`mobile_patient_search_text`: everything searchable on one chart.

    The rule under most of these: search may never show text the chart itself
    hides — a private My Story entry, a pool fax, another patient's rows —
    and must carry every kind of text the chart does show.
    """

    def setUp(self):
        super().setUp()
        p = self.patient
        UserProfile.objects.filter(user=p).update(
            summary='Retired machinist, lives with his daughter')

        self.problem = Problem.objects.create(
            patient=p, problem_name='Hypertension',
            old_problem_name='High blood pressure',
            concept_id='38341003', icd10_code='I10')
        self.problem.labels.add(ProblemLabel.objects.create(name='cardio', patient=p))
        self.note = ProblemNote.objects.create(
            problem=self.problem, author=self.attending,
            note='Started lisinopril 10 mg', note_type='wiki')

        self.todo = ToDo.objects.create(
            todo='ref to cardiology', patient=p, problem=self.problem)
        self.todo.labels.add(Label.objects.create(name='referral'))
        self.comment = ToDoComment.objects.create(
            todo=self.todo, user=self.team_nurse, comment='Faxed the referral')

        self.visit = Encounter.objects.create(
            physician=self.attending, patient=p,
            transcript='we talked about eliquis and the bleeding')
        self.event = EncounterEvent.objects.create(
            encounter=self.visit, summary='bp < 120 or dbp < 70>')
        # No transcript, note or timeline row: nothing to search.
        self.silent_visit = Encounter.objects.create(
            physician=self.attending, patient=p)

        self.problem_activity = ProblemActivity.objects.create(
            problem=self.problem, author=self.attending,
            activity='Added wiki note: <b>Started lisinopril</b>')
        self.todo_activity = TodoActivity.objects.create(
            todo=self.todo, author=self.attending,
            activity='Added todo: ref to cardiology')
        # Patient-scope audit row: reaches no chart.
        ProblemActivity.objects.create(
            problem=None, author=self.attending, activity='Added label: Lab')

        tab = MyStoryTab.objects.create(
            name='Social History', private=False, patient=p, author=self.attending)
        tobacco = MyStoryTextComponent.objects.create(
            name='Tobacco', private=False, tab=tab, patient=p, author=self.attending)
        self.story = MyStoryTextComponentEntry.objects.create(
            text='smokes 1 ppd', component=tobacco, patient=p, author=self.attending)
        private_component = MyStoryTextComponent.objects.create(
            name='Private', private=True, tab=tab, patient=p, author=self.attending)
        MyStoryTextComponentEntry.objects.create(
            text='private words', component=private_component, patient=p,
            author=self.attending)
        private_tab = MyStoryTab.objects.create(
            name='Hidden', private=True, patient=p, author=self.attending)
        under_private_tab = MyStoryTextComponent.objects.create(
            name='Under hidden', private=False, tab=private_tab, patient=p,
            author=self.attending)
        MyStoryTextComponentEntry.objects.create(
            text='hidden by its tab', component=under_private_tab, patient=p,
            author=self.attending)
        # A shared section the patient's own physician wrote for everyone ...
        shared_tab = MyStoryTab.objects.create(
            name='Family History', private=False, is_all=True,
            patient=self.other_patient, author=self.attending)
        father = MyStoryTextComponent.objects.create(
            name='Father', private=False, is_all=True, tab=shared_tab,
            patient=self.other_patient, author=self.attending)
        self.shared_story = MyStoryTextComponentEntry.objects.create(
            text='father had an MI at 50', component=father, patient=p,
            author=self.attending)
        # ... and one shared by a physician who is not this patient's.
        strangers_tab = MyStoryTab.objects.create(
            name='Stranger History', private=False, is_all=True,
            patient=self.other_patient, author=self.stranger_doc)
        strangers = MyStoryTextComponent.objects.create(
            name='Stranger', private=False, is_all=True, tab=strangers_tab,
            patient=self.other_patient, author=self.stranger_doc)
        MyStoryTextComponentEntry.objects.create(
            text='not shared with this chart', component=strangers, patient=p,
            author=self.stranger_doc)

        self.read_doc = Document.objects.create(
            author=self.attending, patient=p, document_name='echo report',
            extracted_text='EF 55%\fmild MR', extracted_text_at=timezone.now())
        self.read_doc.labels.add(Label.objects.create(name='Imaging'))
        self.unread_doc = Document.objects.create(
            author=self.attending, patient=p, document_name='old fax')
        # Not this chart's: a pool fax and another patient's document.
        Document.objects.create(
            author=self.attending, team=self.attending,
            document_name='pool fax', extracted_text='pool words')
        Document.objects.create(
            author=self.attending, patient=self.other_patient,
            document_name='theirs', extracted_text='their words')
        Problem.objects.create(patient=self.other_patient, problem_name='Gout')

    @property
    def url(self):
        return '/api/patient/%d/search-text' % self.patient.id

    def _get(self, user=None, **params):
        self.assertTrue(self._login(user or self.attending))
        return self.client.get(self.url, params)

    def test_staff_with_access_are_answered(self):
        for user in (self.attending, self.team_nurse, self.admin_user):
            self.assertEqual(self._get(user).status_code, 200, user.username)

    def test_staff_without_access_get_a_uniform_refusal(self):
        for user in (self.stranger_doc, self.stranger_nurse):
            resp = self._get(user)
            self.assertEqual(resp.status_code, 403, user.username)
            self.assertEqual(resp.json()['error'], 'patient_unavailable')
        self.assertTrue(self._login(self.attending))
        resp = self.client.get('/api/patient/999999/search-text')
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()['error'], 'patient_unavailable')

    def test_patients_are_refused_even_their_own_chart(self):
        # The text includes staff-side records the patient app never shows.
        for user in (self.patient, self.no_profile):
            resp = self._get(user)
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.json()['error'], 'staff_only')

    def test_only_get_is_accepted(self):
        self.assertTrue(self._login(self.attending))
        self.assertEqual(self.client.post(self.url).status_code, 405)

    def test_carries_every_kind_of_chart_text(self):
        body = self._get().json()
        self.assertTrue(body['success'])
        self.assertEqual(body['patient_id'], self.patient.id)
        self.assertTrue(body['is_active'])
        self.assertEqual(body['summary'], 'Retired machinist, lives with his daughter')

        [problem] = body['problems']
        self.assertEqual(problem['id'], self.problem.id)
        self.assertEqual(problem['name'], 'Hypertension')
        self.assertEqual(problem['old_name'], 'High blood pressure')
        self.assertEqual(problem['concept_id'], '38341003')
        self.assertEqual(problem['icd10_code'], 'I10')
        self.assertEqual(problem['labels'], ['cardio'])

        [note] = body['notes']
        self.assertEqual(
            (note['id'], note['problem_id'], note['note_type'], note['text']),
            (self.note.id, self.problem.id, 'wiki', 'Started lisinopril 10 mg'))
        self.assertEqual(note['author_name'], 'doc_a')

        [todo] = body['todos']
        self.assertEqual(
            (todo['id'], todo['problem_id'], todo['text'], todo['labels']),
            (self.todo.id, self.problem.id, 'ref to cardiology', ['referral']))
        self.assertFalse(todo['accomplished'])

        [comment] = body['comments']
        self.assertEqual(
            (comment['id'], comment['todo_id'], comment['text'], comment['author_name']),
            (self.comment.id, self.todo.id, 'Faxed the referral', 'nurse_a'))

        [visit] = body['encounters']
        self.assertEqual(visit['id'], self.visit.id)
        self.assertEqual(visit['transcript'], 'we talked about eliquis and the bleeding')
        self.assertEqual([e['id'] for e in visit['events']], [self.event.id])

        self.assertEqual(
            {(a['kind'], a['id']) for a in body['activities']},
            {('problem', self.problem_activity.id), ('todo', self.todo_activity.id)})

        self.assertEqual(
            {s['text'] for s in body['my_story']},
            {'smokes 1 ppd', 'father had an MI at 50'})
        tobacco = next(s for s in body['my_story'] if s['id'] == self.story.id)
        self.assertEqual(
            (tobacco['tab_name'], tobacco['component_name']), ('Social History', 'Tobacco'))

        self.assertEqual(
            [d['id'] for d in body['documents']], [self.read_doc.id, self.unread_doc.id])
        read = body['documents'][0]
        self.assertEqual(read['name'], 'echo report')
        self.assertEqual(read['text'], 'EF 55%\fmild MR')
        self.assertEqual(read['labels'], ['Imaging'])
        # Never read: null, which the app counts as "not read yet" rather
        # than as a blank page.
        self.assertIsNone(body['documents'][1]['text'])
        self.assertIsNone(body['documents_next'])

    def test_text_is_sent_raw(self):
        # The app strips legacy markup with its own renderer. The blanket strip
        # patient_full applies to timeline rows would eat "< 120 or dbp < 70>".
        body = self._get().json()
        self.assertEqual(body['encounters'][0]['events'][0]['summary'],
                         'bp < 120 or dbp < 70>')
        problem_row = next(a for a in body['activities'] if a['kind'] == 'problem')
        self.assertEqual(problem_row['text'], 'Added wiki note: <b>Started lisinopril</b>')

    def test_my_story_hides_what_the_chart_hides(self):
        texts = {s['text'] for s in self._get().json()['my_story']}
        self.assertNotIn('private words', texts)
        self.assertNotIn('hidden by its tab', texts)
        self.assertNotIn('not shared with this chart', texts)

    def test_an_inactive_patients_chart_is_still_served(self):
        # The chart's own Search tab works for an inactive patient.
        self.patient.is_active = False
        self.patient.save()
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['is_active'])

    def test_documents_come_in_pages_cut_at_the_budget(self):
        from apps.mobile_api import views
        big = Document.objects.create(
            author=self.attending, patient=self.patient, document_name='big',
            extracted_text='x' * 100)
        # 14 characters of echo text cost 56 bytes; the 100-character document
        # (400) cannot follow it under a 100-byte budget.
        with mock.patch.object(views, '_SEARCH_DOCUMENT_TEXT_BUDGET', 100):
            first = self._get().json()
            self.assertEqual(
                [d['id'] for d in first['documents']],
                [self.read_doc.id, self.unread_doc.id])
            self.assertEqual(first['documents_next'], self.unread_doc.id)

            second = self.client.get(
                self.url, {'documents_after': first['documents_next']}).json()
        # Over the budget on its own, and still returned: a page always
        # carries at least one document.
        self.assertEqual([d['id'] for d in second['documents']], [big.id])
        self.assertIsNone(second['documents_next'])
        # A document page carries the documents only.
        self.assertNotIn('problems', second)
        self.assertNotIn('encounters', second)
        self.assertEqual(second['patient_id'], self.patient.id)

    def test_documents_after_must_be_an_integer(self):
        self.assertEqual(self._get(documents_after='x').status_code, 400)

    def test_changed_at_matches_the_list(self):
        PatientMutationStamp.objects.create(
            patient=self.patient,
            last_mutation_at=timezone.now() - datetime.timedelta(hours=1))
        chart = self._get().json()['changed_at']
        [row] = self.client.get('/api/search/charts').json()['patients']
        self.assertIsNotNone(chart)
        self.assertEqual(row['changed_at'], chart)

    def test_compressed_for_a_client_that_accepts_gzip(self):
        import gzip
        self.assertTrue(self._login(self.attending))
        resp = self.client.get(self.url, HTTP_ACCEPT_ENCODING='gzip')
        self.assertEqual(resp['Content-Encoding'], 'gzip')
        self.assertTrue(json.loads(gzip.decompress(resp.content))['success'])

    def test_query_count_does_not_grow_with_the_chart(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.assertTrue(self._login(self.attending))

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(self.url).status_code, 200)
            return len(ctx.captured_queries)

        before = count()
        for i in range(5):
            problem = Problem.objects.create(patient=self.patient, problem_name='p%d' % i)
            problem.labels.add(ProblemLabel.objects.create(name='l%d' % i, patient=self.patient))
            ProblemNote.objects.create(problem=problem, author=self.attending,
                                       note='n%d' % i, note_type='history')
            ProblemActivity.objects.create(problem=problem, author=self.attending,
                                           activity='a%d' % i)
            todo = ToDo.objects.create(todo='t%d' % i, patient=self.patient, problem=problem)
            todo.labels.add(Label.objects.create(name='tl%d' % i))
            ToDoComment.objects.create(todo=todo, user=self.attending, comment='c%d' % i)
            TodoActivity.objects.create(todo=todo, author=self.attending, activity='ta%d' % i)
            visit = Encounter.objects.create(physician=self.attending, patient=self.patient,
                                             transcript='words %d' % i)
            EncounterEvent.objects.create(encounter=visit, summary='e%d' % i)
            document = Document.objects.create(author=self.attending, patient=self.patient,
                                               document_name='d%d' % i, extracted_text='dt%d' % i)
            document.labels.add(Label.objects.create(name='dl%d' % i))
        self.assertEqual(count(), before)


@override_settings(REGISTRATION_FORMS_ENABLED=True)
class RegistrationOpenEMRStampTests(_RBACTestBase):
    """`mobile_registration_openemr` moves the chart's stamp only when the
    import created, changed or disputed something (2026-12-04): the check-in
    sheet brings OpenEMR in on its own for every linked chart, and an import
    that keeps everything must not make every Mac re-pull the chart."""

    SNAPSHOT = {'address': {'line1': '12 Oak St', 'city': 'Ludington', 'state': 'MI', 'zip': '49431'}}

    def _stamp(self):
        row = PatientMutationStamp.objects.filter(patient_id=self.patient.id).first()
        return row.last_mutation_at if row else None

    def _import(self, snapshot):
        response = self.client.post('/api/patient/%d/registration/openemr' % self.patient.id,
                                    data=json.dumps(snapshot), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['imported']

    def test_only_an_import_that_changes_something_moves_the_stamp(self):
        self._login(self.team_nurse)
        PatientMutationStamp.objects.filter(patient_id=self.patient.id).delete()
        self.assertEqual(self._import(self.SNAPSHOT)['created'], 1)
        first = self._stamp()
        self.assertIsNotNone(first)
        PatientMutationStamp.objects.filter(patient_id=self.patient.id).delete()
        self.assertEqual(self._import(self.SNAPSHOT)['kept'], 1)       # the same again: nothing changed
        self.assertIsNone(self._stamp())
        self.assertEqual(self._import({'address': dict(self.SNAPSHOT['address'], line1='40 Elm St')})['updated'], 1)
        self.assertIsNotNone(self._stamp())


class OpenEMRPatientLinkTests(_RBACTestBase):
    """`mobile_openemr_patient_link`: which OpenEMR chart a patient is.

    ⌃O puts the linked chart's medications into a de-identified paste, where
    a wrong link cannot be seen. So: only people with access to the chart see
    or change its link, a patient never writes one, and one OpenEMR chart can
    never belong to two Small Brain patients.
    """

    UUID = '9a6c2f4e-1b3d-4e5f-8a7b-0c1d2e3f4a5b'
    OTHER_UUID = '0f1e2d3c-4b5a-4968-8776-655443322110'

    def _url(self, patient=None):
        return '/api/patient/%d/openemr-link' % (patient or self.patient).id

    def _put(self, uuid, patient=None):
        return self.client.put(
            self._url(patient), data=json.dumps({'openemr_patient_uuid': uuid}),
            content_type='application/json')

    def _link_count(self):
        from emr.models import OpenEMRPatientLink
        return OpenEMRPatientLink.objects.count()

    def test_unlinked_chart_reads_as_not_linked(self):
        self._login(self.attending)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'linked': False})

    def test_put_links_and_get_returns_who_confirmed_it(self):
        self._login(self.attending)
        response = self._put(self.UUID)
        self.assertEqual(response.status_code, 200)
        body = self.client.get(self._url()).json()
        self.assertTrue(body['linked'])
        self.assertEqual(body['openemr_patient_uuid'], self.UUID)
        self.assertEqual(body['confirmed_by_id'], self.attending.id)
        self.assertTrue(body['confirmed_at'].endswith('Z'))

    def test_uuid_is_stored_lowercase(self):
        self._login(self.attending)
        self._put('  ' + self.UUID.upper() + ' ')
        self.assertEqual(
            self.client.get(self._url()).json()['openemr_patient_uuid'], self.UUID)

    def test_malformed_uuid_is_refused(self):
        self._login(self.attending)
        for bad in ('', '12', 'not-a-uuid', None, 42, self.UUID + 'x'):
            response = self._put(bad)
            self.assertEqual(response.status_code, 400, bad)
        self.assertEqual(self._link_count(), 0)

    def test_same_uuid_again_changes_nothing(self):
        self._login(self.attending)
        first = self._put(self.UUID).json()
        self._login(self.team_nurse)
        again = self._put(self.UUID).json()
        self.assertEqual(again['confirmed_by_id'], self.attending.id)
        self.assertEqual(again['confirmed_at'], first['confirmed_at'])
        self.assertEqual(self._link_count(), 1)

    def test_put_of_another_uuid_replaces_the_link_and_logs_the_old_one(self):
        self._login(self.attending)
        self._put(self.UUID)
        with self.assertLogs('smallbrain.openemr_links', level='INFO') as logs:
            response = self._put(self.OTHER_UUID)
        self.assertEqual(response.json()['openemr_patient_uuid'], self.OTHER_UUID)
        self.assertEqual(self._link_count(), 1)
        row = json.loads(logs.records[0].getMessage())
        self.assertEqual(row['message'], 'openemr_link_set')
        self.assertEqual(row['previous_openemr_patient_uuid'], self.UUID)
        self.assertEqual(row['openemr_patient_uuid'], self.OTHER_UUID)
        self.assertEqual(row['actor_id'], self.attending.id)

    def test_a_chart_linked_to_another_patient_is_refused_without_naming_them(self):
        PatientController.objects.create(
            patient=self.other_patient, physician=self.attending)
        self._login(self.attending)
        self._put(self.UUID, patient=self.other_patient)
        response = self._put(self.UUID)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {'error': 'openemr_chart_already_linked'})
        self.assertFalse(self.client.get(self._url()).json()['linked'])

    def test_delete_removes_the_link_and_logs_it(self):
        self._login(self.attending)
        self._put(self.UUID)
        with self.assertLogs('smallbrain.openemr_links', level='INFO') as logs:
            response = self.client.delete(self._url())
        self.assertEqual(response.json(), {'success': True, 'linked': False})
        self.assertEqual(self._link_count(), 0)
        row = json.loads(logs.records[0].getMessage())
        self.assertEqual(row['message'], 'openemr_link_removed')
        self.assertEqual(row['previous_openemr_patient_uuid'], self.UUID)

    def test_delete_of_an_unlinked_chart_is_a_no_op(self):
        self._login(self.attending)
        response = self.client.delete(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['linked'])

    def test_team_member_and_admin_may_link(self):
        for user in (self.team_nurse, self.admin_user):
            self._login(user)
            self.client.delete(self._url())
            self.assertEqual(self._put(self.UUID).status_code, 200, user.username)

    def test_callers_without_access_get_404_for_read_and_write(self):
        for user in (self.stranger_doc, self.stranger_nurse,
                     self.other_patient, self.no_profile):
            self._login(user)
            self.assertEqual(self.client.get(self._url()).status_code, 404, user.username)
            self.assertEqual(self._put(self.UUID).status_code, 404, user.username)
            self.assertEqual(self.client.delete(self._url()).status_code, 404, user.username)
        self.assertEqual(self._link_count(), 0)

    def test_patient_reads_own_link_but_cannot_write_it(self):
        self._login(self.attending)
        self._put(self.UUID)
        self._login(self.patient)
        self.assertTrue(self.client.get(self._url()).json()['linked'])
        self.assertEqual(self._put(self.OTHER_UUID).status_code, 403)
        self.assertEqual(self.client.delete(self._url()).status_code, 403)
        self.assertEqual(
            self.client.get(self._url()).json()['openemr_patient_uuid'], self.UUID)

    def test_post_is_refused(self):
        self._login(self.attending)
        response = self.client.post(
            self._url(), data=json.dumps({'openemr_patient_uuid': self.UUID}),
            content_type='application/json')
        self.assertEqual(response.status_code, 405)

    def test_logged_out_caller_is_redirected_to_login(self):
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 302)

    def test_links_logger_reaches_info(self):
        self.assertLessEqual(
            logging.getLogger('smallbrain.openemr_links').getEffectiveLevel(),
            logging.INFO)


class _FakeRingCentral:
    """Stands in for `emr.ringcentral_fax`: records what was sent and
    answers what the test says."""

    def __init__(self):
        self.configured = True
        self.sent = []
        self.send_error = None
        # RingCentral's HTTP status for `send_error` (429: too many this minute).
        self.send_status = None
        self.send_reading = {'state': 'queued', 'rc_status': 'Queued', 'error': '', 'page_count': None}
        self.status_reading = {'state': 'queued', 'rc_status': 'Queued', 'error': '', 'page_count': None}
        self.status_calls = 0
        self.next_id = 9000
        self.filenames = []
        self.attachments = []

    def install(self, test):
        from unittest import mock
        from emr import ringcentral_fax
        for name, replacement in (
            ('is_configured', lambda: self.configured),
            ('send_fax', self._send),
            ('message_status', self._status),
        ):
            patcher = mock.patch.object(ringcentral_fax, name, replacement)
            patcher.start()
            test.addCleanup(patcher.stop)

    def _send(self, pdf_bytes, to_number, filename='requisition.pdf', attachments=()):
        from emr import ringcentral_fax
        if self.send_error:
            raise ringcentral_fax.FaxError(self.send_error, self.send_status)
        self.sent.append((pdf_bytes, to_number))
        self.filenames.append(filename)
        self.attachments.append(list(attachments))
        self.next_id += 1
        return dict(self.send_reading, message_id=str(self.next_id))

    def _status(self, message_id):
        self.status_calls += 1
        return dict(self.status_reading)


class MobileFaxSetTests(_RBACTestBase):
    """POST /api/fax/sets and PATCH/DELETE /api/fax/set/<id> (2026-11-25):
    named groups of directory entries one fax can go to at once. Shared by
    the practice, maintained by any staff role, at most 5 numbers, an entry
    joins only once a fax to it has been delivered, and sets are retired,
    never deleted. Listed with the directory."""

    def setUp(self):
        super().setUp()
        from emr.models import FaxRecipient
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self._login(self.team_nurse)
        self.entries = [
            FaxRecipient.objects.create(
                name='Corewell Lab %s' % letter, fax_number='1586555%04d' % n, delivered_count=3)
            for n, letter in enumerate('ABCDEF', start=1)]
        self.unproven = FaxRecipient.objects.create(name='New Clinic', fax_number='15865559999')

    def _ids(self, *indexes):
        return [self.entries[i].id for i in indexes]

    def _post(self, name='Corewell lab', ids=None):
        body = {'name': name, 'recipient_ids': self._ids(0, 1, 2) if ids is None else ids}
        return self.client.post('/api/fax/sets', data=json.dumps(body), content_type='application/json')

    def _patch(self, set_id, **body):
        return self.client.generic(
            'PATCH', '/api/fax/set/%d' % set_id, json.dumps(body), content_type='application/json')

    def _sets(self):
        return json.loads(self.client.get('/api/fax/recipients').content).get('sets')

    def test_a_nurse_makes_a_set_and_the_directory_lists_it(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        made = resp.json()['set']
        self.assertEqual(made['name'], 'Corewell lab')
        self.assertEqual([m['name'] for m in made['members']],
                         ['Corewell Lab A', 'Corewell Lab B', 'Corewell Lab C'])
        self.assertEqual(made['created_by_name'],
                         self.team_nurse.get_full_name() or self.team_nurse.username)
        listed = self._sets()
        self.assertEqual([s['name'] for s in listed], ['Corewell lab'])
        self.assertEqual(listed[0]['members'][0]['delivered_count'], 3)
        self.assertEqual(listed[0]['members'][0]['display_number'], '586-555-0001')

    def test_every_staff_role_and_no_patient(self):
        self._login(self.attending)
        made = self._post().json()['set']
        self._login(self.patient)
        self.assertEqual(self._post(name='Other').status_code, 404)
        self.assertEqual(self._patch(made['id'], name='Mine').status_code, 404)
        self.assertEqual(self.client.delete('/api/fax/set/%d' % made['id']).status_code, 404)
        self.assertEqual(self.client.get('/api/fax/recipients').status_code, 404)

    def test_the_name_is_required_and_unique_among_sets_in_use(self):
        self.assertEqual(self._post(name='   ').json()['error'], 'name_required')
        first = self._post().json()['set']
        again = self._post(name='  COREWELL LAB ', ids=self._ids(3))
        self.assertEqual((again.status_code, again.json()['error']), (409, 'set_name_taken'))
        self.assertEqual(again.json()['existing']['id'], first['id'])
        self.assertEqual(self.client.delete('/api/fax/set/%d' % first['id']).status_code, 200)
        self.assertEqual(self._post(ids=self._ids(3)).status_code, 200, 'a removed set frees its name')

    def test_a_set_holds_one_to_five_numbers(self):
        self.assertEqual(self._post(ids=[]).json()['error'], 'set_needs_a_number')
        too_many = self._post(ids=self._ids(0, 1, 2, 3, 4, 5))
        self.assertEqual((too_many.json()['error'], too_many.json()['limit']), ('set_too_many_numbers', 5))
        self.assertEqual(self._post(name='Single', ids=self._ids(0)).status_code, 200)
        repeats = self._post(name='Repeats', ids=self._ids(1, 1, 2)).json()['set']
        self.assertEqual([m['name'] for m in repeats['members']], ['Corewell Lab B', 'Corewell Lab C'],
                         'a repeated id counts once')

    def test_only_entries_proven_and_in_use_can_join(self):
        from emr.models import FaxSet
        unproven = self._post(ids=[self.unproven.id])
        self.assertEqual((unproven.json()['error'], unproven.json()['recipient_id']),
                         ('recipient_not_proven', self.unproven.id))
        self.client.delete('/api/fax/recipient/%d' % self.entries[3].id)
        self.assertEqual(self._post(ids=self._ids(3)).json()['error'], 'recipient_retired')
        self.assertEqual(self._post(ids=[999999]).json()['error'], 'recipient_not_found')
        self.assertEqual(self._post(ids='not a list').json()['error'], 'set_needs_a_number')
        self.assertEqual(FaxSet.objects.count(), 0)

    def test_a_member_retired_or_reset_after_joining_stays_listed(self):
        made = self._post().json()['set']
        self.client.delete('/api/fax/recipient/%d' % self.entries[0].id)
        changed = self.client.generic(
            'PATCH', '/api/fax/recipient/%d' % self.entries[1].id,
            json.dumps({'fax_number': '586-555-7777', 'fax_number_confirm': '586-555-7777'}),
            content_type='application/json')
        self.assertEqual(changed.status_code, 200)
        members = {m['name']: m for m in self._sets()[0]['members']}
        self.assertFalse(members['Corewell Lab A']['is_active'])
        self.assertEqual(members['Corewell Lab B']['delivered_count'], 0)
        renamed = self._patch(made['id'], name='Corewell labs', recipient_ids=self._ids(0, 1, 2))
        self.assertEqual(renamed.status_code, 200, 'members already in the set keep their place')
        self.assertEqual(len(renamed.json()['set']['members']), 3)
        refused = self._patch(made['id'], recipient_ids=self._ids(0, 1, 2) + [self.unproven.id])
        self.assertEqual(refused.json()['error'], 'recipient_not_proven')

    def test_editing_replaces_the_members_and_logs_both_sides(self):
        from emr.models import FaxSetMember
        made = self._post().json()['set']
        with self.assertLogs('smallbrain.fax', level='INFO') as logs:
            resp = self._patch(made['id'], recipient_ids=self._ids(1, 3))
        self.assertEqual([m['name'] for m in resp.json()['set']['members']],
                         ['Corewell Lab B', 'Corewell Lab D'])
        self.assertEqual(sorted(FaxSetMember.objects.values_list('recipient_id', flat=True)),
                         sorted(self._ids(1, 3)))
        line = json.loads(logs.records[0].getMessage())
        self.assertEqual(line['event'], 'fax_set_edited')
        self.assertEqual(line['before']['recipient_ids'], sorted(self._ids(0, 1, 2)))
        self.assertEqual(line['after']['recipient_ids'], sorted(self._ids(1, 3)))
        self.assertEqual(line['actor_id'], self.team_nurse.id)
        other = self._post(name='Hospital', ids=self._ids(4)).json()['set']
        clash = self._patch(other['id'], name='corewell LAB')
        self.assertEqual((clash.status_code, clash.json()['error']), (409, 'set_name_taken'))

    def test_removing_retires_the_set_and_hides_it(self):
        from emr.models import FaxSet
        made = self._post().json()['set']
        self.assertEqual(self.client.delete('/api/fax/set/%d' % made['id']).status_code, 200)
        self.assertEqual(self.client.delete('/api/fax/set/%d' % made['id']).status_code, 200)
        self.assertFalse(FaxSet.objects.get(id=made['id']).is_active)
        self.assertEqual(self._sets(), [])
        self.assertEqual(self._patch(made['id'], name='Back').json()['error'], 'set_not_found')
        self.assertEqual(self._patch(999999, name='Nothing').status_code, 404)

    def test_an_entry_in_a_set_is_never_deleted_from_the_table(self):
        from django.db.models import ProtectedError
        self._post()
        with self.assertRaises(ProtectedError):
            self.entries[0].delete()

    @override_settings(FAX_SETS_ENABLED=False)
    def test_switched_off_the_directory_has_no_sets_and_writes_are_refused(self):
        listed = json.loads(self.client.get('/api/fax/recipients').content)
        self.assertNotIn('sets', listed)
        self.assertEqual(len(listed['recipients']), 7)
        refused = self._post()
        self.assertEqual((refused.status_code, refused.json()['error']), (503, 'fax_sets_off'))


class MobileFaxRecipientTests(_RBACTestBase):
    """GET/POST /api/fax/recipients and PATCH/DELETE /api/fax/recipient/<id>:
    the practice's fax directory. Any staff role maintains it; the number is
    typed twice; one row per number; entries are retired, never deleted."""

    def setUp(self):
        super().setUp()
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self._login(self.team_nurse)

    def _add(self, name='Quest Diagnostics', number='(586) 555-1234', confirm=None, **extra):
        body = dict(name=name, fax_number=number,
                    fax_number_confirm=number if confirm is None else confirm, **extra)
        return self.client.post(
            '/api/fax/recipients', data=json.dumps(body), content_type='application/json')

    def test_a_nurse_adds_and_lists_an_entry(self):
        resp = self._add(note='labs')
        self.assertEqual(resp.status_code, 200)
        entry = json.loads(resp.content)['recipient']
        self.assertEqual(entry['fax_number'], '15865551234')
        self.assertEqual(entry['display_number'], '586-555-1234')
        self.assertEqual(entry['delivered_count'], 0)
        listed = json.loads(self.client.get('/api/fax/recipients').content)
        self.assertTrue(listed['configured'])
        self.assertEqual([r['name'] for r in listed['recipients']], ['Quest Diagnostics'])

    def test_the_list_says_when_the_server_has_no_credential(self):
        self.rc.configured = False
        self.assertFalse(json.loads(self.client.get('/api/fax/recipients').content)['configured'])

    def test_a_patient_gets_nothing(self):
        self._login(self.patient)
        self.assertEqual(self.client.get('/api/fax/recipients').status_code, 404)
        self.assertEqual(self._add().status_code, 404)

    def test_the_number_must_be_typed_twice_and_match(self):
        resp = self._add(confirm='586-555-1235')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(resp.content)['error'], 'fax_numbers_differ')
        from emr.models import FaxRecipient
        self.assertEqual(FaxRecipient.objects.count(), 0)

    def test_a_number_that_is_not_a_fax_number_is_refused(self):
        for bad in ('555-1234', '1-086-555-1234', '586-155-1234', '2-586-555-1234', '', 'fax'):
            resp = self._add(number=bad)
            self.assertEqual(resp.status_code, 400, bad)
            self.assertEqual(json.loads(resp.content)['error'], 'invalid_fax_number', bad)

    def test_a_name_is_required(self):
        self.assertEqual(json.loads(self._add(name='  ').content)['error'], 'name_required')

    def test_a_number_already_listed_answers_with_its_entry(self):
        first = json.loads(self._add().content)['recipient']
        resp = self._add(name='Quest (again)', number='1 586 555 1234')
        self.assertEqual(resp.status_code, 409)
        body = json.loads(resp.content)
        self.assertEqual(body['error'], 'duplicate_fax_number')
        self.assertEqual(body['existing']['id'], first['id'])

    def test_retiring_hides_an_entry_and_adding_its_number_brings_it_back(self):
        from emr.models import FaxRecipient
        entry = json.loads(self._add().content)['recipient']
        self.assertEqual(self.client.delete('/api/fax/recipient/%d' % entry['id']).status_code, 200)
        self.assertEqual(FaxRecipient.objects.count(), 1)
        self.assertEqual(json.loads(self.client.get('/api/fax/recipients').content)['recipients'], [])
        self.assertEqual(self._add().status_code, 409)
        self.assertTrue(FaxRecipient.objects.get(id=entry['id']).is_active)

    def test_renaming_keeps_the_number_and_needs_no_second_typing(self):
        entry = json.loads(self._add().content)['recipient']
        resp = self.client.patch(
            '/api/fax/recipient/%d' % entry['id'],
            data=json.dumps({'name': 'Quest — Shelby'}), content_type='application/json')
        self.assertEqual(resp.status_code, 200)
        after = json.loads(resp.content)['recipient']
        self.assertEqual(after['name'], 'Quest — Shelby')
        self.assertEqual(after['fax_number'], '15865551234')

    def test_a_changed_number_is_typed_twice_and_starts_unproven(self):
        from emr.models import FaxRecipient
        entry = json.loads(self._add().content)['recipient']
        FaxRecipient.objects.filter(id=entry['id']).update(delivered_count=4)
        url = '/api/fax/recipient/%d' % entry['id']
        once = self.client.patch(
            url, data=json.dumps({'fax_number': '586-555-9999'}), content_type='application/json')
        self.assertEqual(json.loads(once.content)['error'], 'fax_numbers_differ')
        twice = self.client.patch(
            url, data=json.dumps({'fax_number': '586-555-9999', 'fax_number_confirm': '5865559999'}),
            content_type='application/json')
        self.assertEqual(twice.status_code, 200)
        after = json.loads(twice.content)['recipient']
        self.assertEqual(after['fax_number'], '15865559999')
        self.assertEqual(after['delivered_count'], 0)

    def test_a_number_cannot_be_changed_to_another_entrys(self):
        json.loads(self._add().content)
        other = json.loads(self._add(name='Labcorp', number='586-555-7777').content)['recipient']
        resp = self.client.patch(
            '/api/fax/recipient/%d' % other['id'],
            data=json.dumps({'fax_number': '5865551234', 'fax_number_confirm': '5865551234'}),
            content_type='application/json')
        self.assertEqual(resp.status_code, 409)


class MobileFaxRequisitionTests(_RBACTestBase):
    """POST /api/patient/<pid>/fax/requisition and GET /api/fax/transmissions.

    The requisition PDF goes to a directory entry through RingCentral; every
    order on it gets an Activity row; the fax settles later, once, when the
    sender's app asks."""

    PDF = b'%PDF-1.4 requisition'

    def setUp(self):
        super().setUp()
        from emr.models import FaxRecipient
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self.attending.first_name = 'Ada'
        self.attending.last_name = 'Attending'
        self.attending.save()
        self.todo = ToDo.objects.create(todo='cbc, cmp', patient=self.patient)
        self.second = ToDo.objects.create(todo='lipid panel', patient=self.patient)
        self.other_todo = ToDo.objects.create(todo='tsh', patient=self.other_patient)
        self.recipient = FaxRecipient.objects.create(name='Quest', fax_number='15865551234')
        self._login(self.team_nurse)

    def _send(self, patient_id=None, uuid='11111111-1111-1111-1111-111111111111',
              todo_ids=None, recipient_id=None, content=None, provider=True):
        from django.core.files.uploadedfile import SimpleUploadedFile
        data = {
            'file': SimpleUploadedFile('req.pdf', content or self.PDF, content_type='application/pdf'),
            'client_uuid': uuid,
            'recipient_id': str(recipient_id if recipient_id is not None else self.recipient.id),
            'todo_ids': todo_ids if todo_ids is not None else '%d,%d' % (self.todo.id, self.second.id),
        }
        if provider:
            data['provider_id'] = str(self.attending.id)
        pid = patient_id if patient_id is not None else self.patient.id
        return self.client.post('/api/patient/%d/fax/requisition' % pid, data=data)

    def _activities(self, todo):
        return list(TodoActivity.objects.filter(todo=todo).order_by('id').values_list('activity', flat=True))

    def _mine(self):
        return json.loads(self.client.get('/api/fax/transmissions').content)['transmissions']

    def _age_checks(self):
        from emr.models import FaxTransmission
        FaxTransmission.objects.update(checked_on=None)

    # ---- sending ----

    def test_a_nurse_faxes_and_every_order_says_so(self):
        resp = self._send()
        self.assertEqual(resp.status_code, 200)
        sent = json.loads(resp.content)['transmission']
        self.assertEqual(sent['status'], 'queued')
        self.assertEqual(sent['recipient_name'], 'Quest')
        self.assertEqual(self.rc.sent, [(self.PDF, '15865551234')])
        row = 'Faxed requisition signed by Ada Attending to Quest (fax 586-555-1234)'
        self.assertEqual(self._activities(self.todo), [row])
        self.assertEqual(self._activities(self.second), [row])
        self.assertEqual(
            TodoActivity.objects.filter(todo=self.todo).first().author_id, self.team_nurse.id)

    def test_without_a_provider_the_row_names_none(self):
        self._send(provider=False)
        self.assertEqual(
            self._activities(self.todo), ['Faxed requisition to Quest (fax 586-555-1234)'])

    def test_the_patient_stamp_moves(self):
        PatientMutationStamp.objects.filter(patient_id=self.patient.id).delete()
        self._send()
        self.assertTrue(PatientMutationStamp.objects.filter(patient_id=self.patient.id).exists())

    def test_the_same_request_again_never_faxes_twice(self):
        first = json.loads(self._send().content)['transmission']
        again = self._send()
        self.assertEqual(again.status_code, 200)
        body = json.loads(again.content)
        self.assertTrue(body['replayed'])
        self.assertEqual(body['transmission']['id'], first['id'])
        self.assertEqual(len(self.rc.sent), 1)
        self.assertEqual(len(self._activities(self.todo)), 1)

    # ---- refusals ----

    def test_no_access_to_the_chart_is_not_found(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self._send().status_code, 404)
        self.assertEqual(self.rc.sent, [])

    def test_a_patient_cannot_fax_their_own_orders(self):
        self._login(self.patient)
        self.assertEqual(self._send().status_code, 404)
        self.assertEqual(self.rc.sent, [])

    def test_an_order_from_another_chart_stops_the_whole_fax(self):
        resp = self._send(todo_ids='%d,%d' % (self.todo.id, self.other_todo.id))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self.rc.sent, [])
        self.assertEqual(self._activities(self.todo), [])

    def test_no_orders_is_refused(self):
        self.assertEqual(self._send(todo_ids='').status_code, 400)

    def test_a_retired_or_unknown_recipient_is_refused(self):
        self.recipient.is_active = False
        self.recipient.save()
        resp = self._send()
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(resp.content)['error'], 'recipient_not_found')
        self.assertEqual(self._send(recipient_id=999999, uuid='2').status_code, 400)
        self.assertEqual(self.rc.sent, [])

    def test_a_file_that_is_not_a_pdf_is_refused(self):
        resp = self._send(content=b'<html>')
        self.assertEqual(json.loads(resp.content)['error'], 'not_a_pdf')
        self.assertEqual(self.rc.sent, [])

    def test_a_server_without_the_credential_says_so_and_keeps_nothing(self):
        from emr.models import FaxTransmission
        self.rc.configured = False
        resp = self._send()
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(json.loads(resp.content)['error'], 'fax_not_configured')
        self.assertEqual(FaxTransmission.objects.count(), 0)

    def test_ringcentral_refusing_writes_nothing_on_the_orders_and_can_be_retried(self):
        self.rc.send_error = 'RingCentral did not accept the fax: HTTP 500'
        resp = self._send()
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(json.loads(resp.content)['error'], 'fax_send_failed')
        self.assertEqual(self._activities(self.todo), [])
        self.rc.send_error = None
        retry = self._send()
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(json.loads(retry.content)['transmission']['status'], 'queued')
        self.assertEqual(len(self.rc.sent), 1)
        self.assertEqual(len(self._activities(self.todo)), 1)

    def test_ringcentral_busy_says_busy_and_a_plain_refusal_does_not(self):
        self.rc.send_error = 'RingCentral did not accept the fax: HTTP 429'
        self.rc.send_status = 429
        busy = self._send()
        self.assertEqual((busy.status_code, busy.json()['error'], busy.json().get('busy')),
                         (502, 'fax_send_failed', True))
        self.rc.send_status = 500
        plain = self._send()
        self.assertEqual(plain.status_code, 502)
        self.assertNotIn('busy', plain.json())
        self.rc.send_error = None
        self.assertEqual(self._send().status_code, 200, 'the same id goes once RingCentral takes it')

    def test_a_second_request_while_the_first_is_still_sending_waits(self):
        from emr.models import FaxTransmission
        FaxTransmission.objects.create(
            client_uuid='11111111-1111-1111-1111-111111111111', patient=self.patient,
            sender=self.team_nurse, recipient=self.recipient, recipient_name='Quest',
            fax_number='15865551234', status=FaxTransmission.SENDING)
        resp = self._send()
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.rc.sent, [])

    # ---- settling ----

    def test_delivery_is_written_once_and_proves_the_number(self):
        from emr.models import FaxRecipient
        self._send()
        self.assertEqual(self._mine()[0]['status'], 'queued')
        self.rc.status_reading = {'state': 'delivered', 'rc_status': 'Sent', 'error': '', 'page_count': 1}
        self._age_checks()
        self.assertEqual(self._mine()[0]['status'], 'delivered')
        self._age_checks()
        self.assertEqual(self._mine()[0]['status'], 'delivered')
        self.assertEqual(self._activities(self.todo)[1:], ['Fax to Quest delivered (1 page)'])
        self.assertEqual(self._activities(self.second)[1:], ['Fax to Quest delivered (1 page)'])
        self.assertEqual(FaxRecipient.objects.get(id=self.recipient.id).delivered_count, 1)
        self.assertFalse(TaggedToDoOrder.objects.filter(todo=self.todo).exists())

    def test_a_failure_says_why_and_tags_the_sender_as_new(self):
        from emr.models import FaxRecipient
        TaggedToDoOrder.objects.create(todo=self.second, user=self.team_nurse, status=1)
        self._send()
        self.rc.status_reading = {
            'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'Busy', 'page_count': None}
        self._age_checks()
        mine = self._mine()
        self.assertEqual(mine[0]['status'], 'failed')
        self.assertEqual(mine[0]['error'], 'Busy')
        self.assertEqual(self._activities(self.todo)[1:], ['Fax to Quest failed: Busy'])
        new_tag = TaggedToDoOrder.objects.get(todo=self.todo, user=self.team_nurse)
        self.assertEqual(new_tag.status, 0)
        self.assertEqual(TaggedToDoOrder.objects.filter(todo=self.second, user=self.team_nurse).count(), 1)
        self.assertEqual(TaggedToDoOrder.objects.get(todo=self.second, user=self.team_nurse).status, 0)
        self.assertEqual(FaxRecipient.objects.get(id=self.recipient.id).delivered_count, 0)

    def test_a_queued_fax_is_not_asked_about_twice_in_a_row(self):
        self._send()
        self._mine()
        self._mine()
        self.assertEqual(self.rc.status_calls, 1)

    def test_ringcentral_settling_at_once_is_recorded_at_once(self):
        self.rc.send_reading = {
            'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'InvalidNumber', 'page_count': None}
        sent = json.loads(self._send().content)['transmission']
        self.assertEqual(sent['status'], 'failed')
        self.assertEqual(self._activities(self.todo)[1:], ['Fax to Quest failed: InvalidNumber'])

    def test_the_list_is_the_callers_own(self):
        self._send()
        self._login(self.attending)
        self.assertEqual(self._mine(), [])


class MobileFaxImportTests(_RBACTestBase):
    """GET /api/fax/import-candidates and POST /api/fax/import: seeding the
    fax directory from what the clinic already has in RingCentral — the
    credential owner's contacts, and where faxes went in the last year."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from apps.mobile_api import views
        from emr import ringcentral_fax
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self.contacts = [
            {'fax_number': '(586) 555-1234', 'name': 'Quest Diagnostics', 'note': 'Pat Smith'},
            {'fax_number': '248-555-7777', 'name': 'Henry Ford Imaging', 'note': ''},
            {'fax_number': '555-0000', 'name': 'Not a number', 'note': ''},
        ]
        self.history = [
            {'fax_number': '15865551234', 'name': '', 'times_faxed': 12,
             'times_delivered': 11, 'last_faxed': '2026-11-01T10:00:00Z'},
            {'fax_number': '+15865559000', 'name': '', 'times_faxed': 3,
             'times_delivered': 0, 'last_faxed': '2026-10-01T10:00:00Z'},
        ]
        self.contacts_error = None
        self.history_error = None
        self.reads = {'contacts': 0, 'history': 0}

        def read_contacts():
            self.reads['contacts'] += 1
            if self.contacts_error:
                raise ringcentral_fax.FaxError(self.contacts_error)
            return [dict(c) for c in self.contacts]

        def read_history(days=365):
            self.reads['history'] += 1
            if self.history_error:
                raise ringcentral_fax.FaxError(self.history_error)
            return [dict(h) for h in self.history]

        for name, replacement in (('contact_fax_numbers', read_contacts),
                                  ('sent_fax_numbers', read_history)):
            patcher = mock.patch.object(ringcentral_fax, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The five-minute cache is per process; every test starts without it.
        views._FAX_CANDIDATE_CACHE.update(at=0.0, value=None)
        self.addCleanup(lambda: views._FAX_CANDIDATE_CACHE.update(at=0.0, value=None))
        self._login(self.team_nurse)

    def _candidates(self, **params):
        resp = self.client.get('/api/fax/import-candidates', params)
        return resp, json.loads(resp.content)

    def _import(self, entries):
        resp = self.client.post(
            '/api/fax/import', data=json.dumps({'entries': entries}),
            content_type='application/json')
        return resp, json.loads(resp.content)

    def test_contacts_and_history_merge_into_one_entry_per_number(self):
        resp, body = self._candidates()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body['problems'], {})
        by_number = {c['fax_number']: c for c in body['candidates']}
        self.assertEqual(set(by_number), {'15865551234', '12485557777', '15865559000'})
        quest = by_number['15865551234']
        self.assertEqual(quest['name'], 'Quest Diagnostics')
        self.assertEqual(quest['note'], 'Pat Smith')
        self.assertTrue(quest['in_contacts'])
        self.assertEqual((quest['times_faxed'], quest['times_delivered']), (12, 11))
        self.assertEqual(quest['display_number'], '586-555-1234')
        unnamed = by_number['15865559000']
        self.assertEqual(unnamed['name'], '')
        self.assertFalse(unnamed['in_contacts'])
        # Most faxed first.
        self.assertEqual(body['candidates'][0]['fax_number'], '15865551234')

    def test_a_number_already_in_the_directory_is_not_offered(self):
        from emr.models import FaxRecipient
        FaxRecipient.objects.create(name='Quest', fax_number='15865551234')
        _, body = self._candidates()
        self.assertNotIn('15865551234', [c['fax_number'] for c in body['candidates']])

    def test_one_source_failing_is_named_and_the_other_still_answers(self):
        self.contacts_error = 'RingCentral did not answer: HTTP 403'
        resp, body = self._candidates()
        self.assertEqual(resp.status_code, 200)
        self.assertIn('contacts', body['problems'])
        self.assertNotIn('history', body['problems'])
        self.assertEqual(
            sorted(c['fax_number'] for c in body['candidates']), ['15865551234', '15865559000'])

    def test_a_failed_read_is_tried_again_and_a_good_one_is_kept(self):
        self.history_error = 'boom'
        self._candidates()
        self._candidates()
        self.assertEqual(self.reads['history'], 2)
        self.history_error = None
        self._candidates()
        self._candidates()
        self.assertEqual(self.reads, {'contacts': 3, 'history': 3})
        self._candidates(fresh='1')
        self.assertEqual(self.reads['contacts'], 4)

    def test_a_patient_and_an_unconfigured_server_get_nothing(self):
        self.rc.configured = False
        self.assertEqual(self._candidates()[0].status_code, 503)
        self.assertEqual(self._import([{'fax_number': '5865551234', 'name': 'Q'}])[0].status_code, 503)
        self.rc.configured = True
        self._login(self.patient)
        self.assertEqual(self._candidates()[0].status_code, 404)
        self.assertEqual(self._import([{'fax_number': '5865551234', 'name': 'Q'}])[0].status_code, 404)

    def test_importing_adds_entries_proven_by_their_delivered_faxes(self):
        from emr.models import FaxRecipient
        resp, body = self._import([
            {'fax_number': '15865551234', 'name': 'Quest Diagnostics', 'note': 'labs'},
            {'fax_number': '248-555-7777', 'name': 'Henry Ford Imaging'},
            {'fax_number': '15865559000', 'name': 'Labcorp'},
        ])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(body['added']), 3)
        self.assertEqual(body['skipped'], [])
        quest = FaxRecipient.objects.get(fax_number='15865551234')
        self.assertEqual((quest.name, quest.note, quest.delivered_count), ('Quest Diagnostics', 'labs', 11))
        self.assertEqual(quest.created_by_id, self.team_nurse.id)
        # In contacts only, and faxed three times but never delivered: unproven.
        self.assertEqual(FaxRecipient.objects.get(fax_number='12485557777').delivered_count, 0)
        self.assertEqual(FaxRecipient.objects.get(fax_number='15865559000').delivered_count, 0)

    def test_a_number_ringcentral_does_not_have_cannot_be_imported(self):
        from emr.models import FaxRecipient
        resp, body = self._import([{'fax_number': '313-555-4444', 'name': 'Made up'}])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(body['added'], [])
        self.assertEqual(body['skipped'], [{'fax_number': '13135554444', 'reason': 'not_in_ringcentral'}])
        self.assertEqual(FaxRecipient.objects.count(), 0)

    def test_unnamed_listed_and_malformed_entries_are_skipped_with_reasons(self):
        from emr.models import FaxRecipient
        FaxRecipient.objects.create(name='Quest', fax_number='15865551234')
        _, body = self._import([
            {'fax_number': '15865551234', 'name': 'Quest again'},
            {'fax_number': '15865559000', 'name': '  '},
            {'fax_number': '555', 'name': 'Short'},
        ])
        self.assertEqual(body['added'], [])
        self.assertEqual(
            [s['reason'] for s in body['skipped']],
            ['already_listed', 'name_required', 'invalid_fax_number'])
        self.assertEqual(FaxRecipient.objects.count(), 1)

    def test_importing_a_retired_number_brings_it_back_with_the_new_name(self):
        from emr.models import FaxRecipient
        old = FaxRecipient.objects.create(name='Old name', fax_number='15865551234', is_active=False)
        _, body = self._import([{'fax_number': '15865551234', 'name': 'Quest Diagnostics'}])
        self.assertEqual(len(body['added']), 1)
        old.refresh_from_db()
        self.assertTrue(old.is_active)
        self.assertEqual(old.name, 'Quest Diagnostics')
        self.assertEqual(old.delivered_count, 11)
        self.assertEqual(FaxRecipient.objects.count(), 1)

    def test_no_entries_is_refused(self):
        self.assertEqual(self._import([])[0].status_code, 400)


class MobileFaxInboxCheckTests(_RBACTestBase):
    """POST /api/fax/inbox/check — staff Macs ask the server to import newly
    received faxes (emr.inbound_fax). Off unless configured; one pass a
    minute per process; RingCentral trouble is a 502 the app can tell apart."""

    URL = '/api/fax/inbox/check'

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()
        self.addCleanup(cache.clear)
        self._login(self.team_nurse)

    def _configured(self):
        from emr import ringcentral_fax
        patcher = mock.patch.object(ringcentral_fax, 'is_configured', lambda: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        settings = override_settings(INBOUND_FAX_ENABLED=True, INBOUND_FAX_TEAM_ID=self.attending.id,
                                     INBOUND_FAX_START='2026-11-16T12:00:00Z')
        settings.enable()
        self.addCleanup(settings.disable)

    def test_a_patient_gets_not_found(self):
        self.client.logout()
        self._login(self.patient)
        self.assertEqual(self.client.post(self.URL).status_code, 404)

    def test_only_post(self):
        self.assertEqual(self.client.get(self.URL).status_code, 405)

    def test_switched_off_reads_nothing_and_says_why(self):
        from emr import inbound_fax
        with mock.patch.object(inbound_fax, 'import_new_faxes') as run:
            body = self.client.post(self.URL).json()
        self.assertEqual(body, {'success': True, 'configured': False, 'problem': 'disabled'})
        run.assert_not_called()

    def test_one_pass_a_minute_however_many_macs_ask(self):
        from emr import inbound_fax
        self._configured()
        summary = {'configured': True, 'listed': 3, 'imported': 2, 'already': 1, 'waiting': 0,
                   'failed': 0, 'given_up': 0, 'rate_limited': False, 'complete': True}
        with mock.patch.object(inbound_fax, 'import_new_faxes', return_value=dict(summary)) as run:
            first = self.client.post(self.URL).json()
            second = self.client.post(self.URL).json()
        self.assertEqual(run.call_count, 1)
        self.assertTrue(first['checked'])
        self.assertEqual((first['imported'], first['already']), (2, 1))
        self.assertEqual(second, {'success': True, 'configured': True, 'checked': False})

    def test_ringcentral_trouble_is_a_502(self):
        from emr import inbound_fax, ringcentral_fax
        self._configured()
        with mock.patch.object(inbound_fax, 'import_new_faxes',
                               side_effect=ringcentral_fax.FaxError('RingCentral could not be reached: timed out')):
            response = self.client.post(self.URL)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()['error'], 'ringcentral_unavailable')


class MobileUnassignedDocumentRenameTests(_RBACTestBase):
    """PATCH /api/team/unassigned-document/<id> — renaming a pool document,
    compare-and-set so an automatic name never replaces a typed one."""

    def setUp(self):
        super().setUp()
        self.doc = Document.objects.create(
            document_name='Fax from NMRL', author=self.attending, patient=None, team=self.attending)
        self.url = f'/api/team/unassigned-document/{self.doc.id}'
        self._login(self.team_nurse)

    def _patch(self, body):
        return self.client.patch(self.url, data=json.dumps(body), content_type='application/json')

    def test_a_team_member_renames_it(self):
        response = self._patch({'document_name': 'CMP', 'if_document_name': 'Fax from NMRL'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'success': True, 'document_name': 'CMP', 'changed': True})
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'CMP')

    def test_a_name_changed_meanwhile_is_not_overwritten(self):
        self.doc.document_name = 'Lipid panel, typed by Amy'
        self.doc.save()
        response = self._patch({'document_name': 'CMP', 'if_document_name': 'Fax from NMRL'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['document_name'], 'Lipid panel, typed by Amy')
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'Lipid panel, typed by Amy')

    def test_without_a_condition_it_simply_renames(self):
        self.assertEqual(self._patch({'document_name': 'CMP'}).status_code, 200)

    def test_the_same_name_changes_nothing(self):
        self.assertFalse(self._patch({'document_name': 'Fax from NMRL'}).json()['changed'])

    def test_a_nurse_on_another_team_gets_not_found(self):
        self.client.logout()
        self._login(self.stranger_nurse)
        response = self._patch({'document_name': 'CMP'})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_a_document_on_a_chart_is_not_a_pool_document(self):
        self.doc.patient, self.doc.team = self.patient, None
        self.doc.save()
        self.assertEqual(self._patch({'document_name': 'CMP'}).status_code, 404)

    def test_an_empty_or_huge_name_is_refused(self):
        self.assertEqual(self._patch({'document_name': '  '}).status_code, 400)
        self.assertEqual(self._patch({'document_name': 'x' * 256}).status_code, 400)

    def test_delete_still_deletes(self):
        self.assertEqual(self.client.delete(self.url).status_code, 200)
        # Out of the pool; the row is held for Undo Delete (2026-12-05).
        self.assertFalse(Document.objects.filter(id=self.doc.id, team__isnull=False).exists())


class UnassignedListInboundFaxFieldsTests(_RBACTestBase):
    """The pool list says which rows came from the clinic line."""

    def test_imported_rows_carry_their_fax_details(self):
        from emr.models import InboundFax
        imported = Document.objects.create(document_name='Fax from NMRL', author=self.attending,
                                           patient=None, team=self.attending)
        uploaded = Document.objects.create(document_name='scan.pdf', author=self.attending,
                                           patient=None, team=self.attending)
        InboundFax.objects.create(rc_message_id='77', received_at=timezone.now(), page_count=3,
                                  document=imported)
        self._login(self.attending)
        rows = {row['id']: row for row in self.client.get('/api/team/unassigned-documents/list').json()['documents']}
        self.assertEqual((rows[imported.id]['source'], rows[imported.id]['page_count']), ('ringcentral', 3))
        self.assertIsNotNone(rows[imported.id]['received_at'])
        self.assertEqual((rows[uploaded.id]['source'], rows[uploaded.id]['page_count']), (None, None))


class _FaxReviewBase(_RBACTestBase):
    """A fax in the attending's pool, a chart with a problem and an open
    order, and the nurse who prepares it."""

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile
        from django.core.files.base import ContentFile
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.patient.first_name, self.patient.last_name = 'Nora', 'Vance'
        self.patient.save()
        self.team_nurse.first_name, self.team_nurse.last_name = 'Amy', 'Stone'
        self.team_nurse.save()
        self.problem = Problem.objects.create(patient=self.patient, problem_name='Hypertension')
        self.other_problem = Problem.objects.create(patient=self.patient, problem_name='Diabetes')
        self.order = ToDo.objects.create(todo='CMP', patient=self.patient, user=self.attending,
                                         problem=self.problem)
        self.doc = Document.objects.create(
            document=ContentFile(b'%PDF-1.4 as received', name='fax.pdf'),
            document_name='Fax from NMRL', author=self.attending, patient=None, team=self.attending)

    def _post(self, action, body=None, doc=None):
        return self.client.post(
            f'/api/fax/review/{(doc or self.doc).id}/{action}',
            data=json.dumps(body or {}), content_type='application/json')

    def _ready(self, **extra):
        body = {'patient_id': self.patient.id, 'document_name': 'CMP', 'label': 'Laboratory',
                'problem_ids': [self.problem.id], 'order_todo_id': self.order.id,
                'note': 'K is 5.9', 'flagged': True}
        body.update(extra)
        return self._post('ready', body)

    def _prepared(self):
        self._login(self.team_nurse)
        self.assertEqual(self._ready().status_code, 200)
        self.client.logout()
        self._login(self.attending)

    def _review(self):
        from emr.models import DocumentReview
        return DocumentReview.objects.get(document=self.doc)

    def _stamp(self, patient=None):
        row = PatientMutationStamp.objects.filter(patient=patient or self.patient).first()
        return row.last_mutation_at if row else None


class FaxReviewReadyTests(_FaxReviewBase):
    """POST /api/fax/review/<id>/ready — staff file a fax and send it to the
    physician."""

    def test_ready_files_the_fax_with_what_staff_prepared(self):
        self._login(self.team_nurse)
        response = self._ready()
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id, self.doc.document_name),
                         (self.patient.id, None, 'CMP'))
        self.assertEqual([l.name for l in self.doc.labels.all()], ['Laboratory'])
        self.assertTrue(DocumentProblem.objects.filter(document=self.doc, problem=self.problem).exists())
        review = self._review()
        self.assertEqual((review.state, review.team_id, review.prepared_by_id, review.order_todo_id,
                          review.note, review.flagged),
                         ('ready', self.attending.id, self.team_nurse.id, self.order.id, 'K is 5.9', True))
        # The order is linked only when the physician approves.
        self.assertFalse(DocumentTodo.objects.filter(document=self.doc).exists())
        activities = list(ProblemActivity.objects.values_list('activity', flat=True))
        self.assertIn('Added document: CMP', activities)
        self.assertIn('Renamed document: Fax from NMRL -> CMP', activities)
        self.assertIn('Linked document: CMP', activities)

    def test_page_text_with_an_emoji_does_not_stop_ready(self):
        self._login(self.team_nurse)
        response = self._ready(extracted_text='CMP \U0001F642 potassium 5.9')
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'CMP \ufffd potassium 5.9')

    def test_staff_linking_a_problem_leaves_its_attestation_alone(self):
        self.problem.authenticated = True
        self.problem.save()
        self._login(self.team_nurse)
        self._ready()
        self.problem.refresh_from_db()
        self.assertTrue(self.problem.authenticated)

    def test_a_chart_the_caller_cannot_open_is_refused(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self._ready().status_code, 404)
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_a_patient_gets_a_json_not_found(self):
        self._login(self.patient)
        response = self._ready()
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_a_fax_someone_else_is_working_is_refused(self):
        self.doc.claimed_by, self.doc.claimed_at = self.attending, timezone.now()
        self.doc.save()
        self._login(self.team_nurse)
        self.assertEqual(self._ready().status_code, 409)

    def test_another_charts_order_and_problem_are_ignored(self):
        foreign_problem = Problem.objects.create(patient=self.other_patient, problem_name='Asthma')
        foreign_order = ToDo.objects.create(todo='PFT', patient=self.other_patient, problem=foreign_problem)
        self._login(self.team_nurse)
        self._ready(problem_ids=[foreign_problem.id], order_todo_id=foreign_order.id)
        self.assertFalse(DocumentProblem.objects.filter(document=self.doc).exists())
        self.assertIsNone(self._review().order_todo_id)

    def test_switched_off_refuses_and_changes_nothing(self):
        self._login(self.team_nurse)
        with override_settings(FAX_REVIEW_ENABLED=False):
            self.assertEqual(self._ready().status_code, 503)
            self.assertEqual(self.client.get('/api/fax/reviews').json(), {'success': True, 'enabled': False})
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_a_returned_fax_can_be_moved_to_the_right_chart(self):
        PatientController.objects.create(patient=self.other_patient, physician=self.attending)
        self._prepared()
        self._post('send-back', {'note': 'Wrong patient'})
        self.client.logout()
        self._login(self.team_nurse)
        response = self._ready(patient_id=self.other_patient.id, problem_ids=[], order_todo_id=None)
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.patient_id, self.other_patient.id)
        self.assertFalse(DocumentProblem.objects.filter(document=self.doc).exists())
        self.assertTrue(ProblemActivity.objects.filter(
            problem=self.problem, activity='Removed document: CMP').exists())
        self.assertEqual(self._review().state, 'ready')

    def test_a_chart_document_nobody_prepared_cannot_enter_review(self):
        filed = Document.objects.create(document_name='Old', author=self.attending, patient=self.patient)
        self._login(self.team_nurse)
        self.assertEqual(self._post('ready', {'patient_id': self.patient.id}, doc=filed).status_code, 409)


class FaxReviewFileTests(_FaxReviewBase):
    """POST /api/fax/review/<id>/file — staff file a fax straight to the
    chart, with no review. Staff decide, fax by fax, whatever its type
    (owner decision 2026-11-17)."""

    def _file(self, **extra):
        body = {'patient_id': self.patient.id, 'document_name': 'Records request',
                'label': 'Correspondence', 'problem_ids': [self.problem.id]}
        body.update(extra)
        return self._post('file', body)

    def test_staff_file_a_fax_with_no_review(self):
        self._login(self.team_nurse)
        response = self._file(order_todo_id=self.order.id, note='FYI')
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id, self.doc.document_name),
                         (self.patient.id, None, 'Records request'))
        self.assertEqual([l.name for l in self.doc.labels.all()], ['Correspondence'])
        self.assertTrue(DocumentProblem.objects.filter(document=self.doc, problem=self.problem).exists())
        review = self._review()
        self.assertEqual((review.state, review.team_id, review.prepared_by_id, review.note, review.flagged),
                         ('filed', self.attending.id, self.team_nurse.id, 'FYI', False))
        # No approval follows, so the order is linked now, and never checked off.
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=self.order).exists())
        self.order.refresh_from_db()
        self.assertFalse(self.order.accomplished)
        self.assertIn('Added document: Records request',
                      list(ProblemActivity.objects.values_list('activity', flat=True)))

    def test_a_result_can_be_filed_too_staff_decide(self):
        self._login(self.team_nurse)
        self.assertEqual(self._file(label='Laboratory', document_name='CMP').status_code, 200)
        self.assertEqual(self._review().state, 'filed')

    def test_a_filed_fax_never_reaches_the_physicians_queue(self):
        self._login(self.team_nurse)
        self._file()
        self.client.logout()
        self._login(self.attending)
        self.assertEqual(self.client.get('/api/fax/reviews').json()['queue'], [])
        marks = self.client.get(f'/api/patient/{self.patient.id}/document-reviews').json()['reviews']
        self.assertEqual([(m['document_id'], m['state'], m['prepared_by_name']) for m in marks],
                         [(self.doc.id, 'filed', 'Amy Stone')])
        self.assertEqual(self._post('approve', {'next_step': 'nothing_to_tell'}).status_code, 409)

    def test_a_flagged_fax_goes_to_the_physician(self):
        from emr.models import DocumentReview
        self._login(self.team_nurse)
        response = self._file(flagged=True)
        self.assertEqual((response.status_code, response.json()['error']), (409, 'flagged'))
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)
        self.assertFalse(DocumentReview.objects.filter(document=self.doc).exists())

    def test_a_label_is_required(self):
        self._login(self.team_nurse)
        response = self._file(label='')
        self.assertEqual((response.status_code, response.json()['error']), (400, 'label_required'))
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_the_owner_can_switch_filing_off(self):
        self._login(self.team_nurse)
        with override_settings(FAX_STAFF_FILE_ENABLED=False):
            response = self._file()
            self.assertFalse(self.client.get(f'/api/fax/review/{self.doc.id}').json()['staff_may_file'])
        self.assertEqual((response.status_code, response.json()['error']), (409, 'staff_filing_off'))
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_only_a_fax_in_the_pool_can_be_filed(self):
        # Waiting for the physician, or sent back by him: it stays his.
        self._prepared()
        self._post('send-back', {'note': 'Which chart?'})
        self.client.logout()
        self._login(self.team_nurse)
        response = self._file()
        self.assertEqual((response.status_code, response.json()['error']), (409, 'not_in_pool'))
        self.assertEqual(self._review().state, 'returned')

    def test_a_chart_the_caller_cannot_open_is_refused(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self._file().status_code, 404)
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_switched_off_refuses(self):
        self._login(self.team_nurse)
        with override_settings(FAX_REVIEW_ENABLED=False):
            self.assertEqual(self._file().status_code, 503)
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_a_filed_fax_moved_to_office_comes_back_and_is_filed_again(self):
        self._login(self.team_nurse)
        self.assertEqual(self._file().status_code, 200)
        self.assertEqual(self.client.post(f'/api/office/document/{self.doc.id}/move-in', data='{}',
                                          content_type='application/json').status_code, 200)
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)
        # In Office it is refused until it goes back to the pool.
        self.assertEqual(self._file().json()['error'], 'in_office')
        self.assertEqual(self.client.post(f'/api/office/document/{self.doc.id}/to-unassigned', data='{}',
                                          content_type='application/json').status_code, 200)
        self.assertEqual(self._file().status_code, 200)
        self.assertEqual(self._review().state, 'filed')

    def test_the_sheet_is_told_whether_staff_may_file(self):
        self._login(self.team_nurse)
        body = self.client.get(f'/api/fax/review/{self.doc.id}').json()
        self.assertTrue(body['staff_may_file'])
        self.assertIsNone(body['review'])


class FaxReviewLaterTests(_FaxReviewBase):
    """POST /api/fax/review/<id>/later — retired 2026-11-18: build 86's "Do it
    later" button now moves the pool fax to the Office list, note and all."""

    def _later(self, **body):
        return self._post('later', body)

    def test_a_parked_fax_goes_to_office_with_its_note(self):
        from emr.models import OfficeDocument
        self._login(self.team_nurse)
        response = self._later(note='Waiting on the office to say which patient')
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id), (None, self.attending.id))
        office = OfficeDocument.objects.get(document=self.doc)
        self.assertEqual((office.source, office.moved_by_id, office.note),
                         ('later', self.team_nurse.id, 'Waiting on the office to say which patient'))
        pool = self.client.get('/api/team/unassigned-documents/list').json()
        self.assertNotIn(self.doc.id, [row['id'] for row in pool['documents']])
        lists = self.client.get('/api/fax/reviews').json()
        self.assertEqual((lists['later'], lists['set_aside'], lists['queue']), ([], [], []))

    def test_parking_lets_go_of_the_callers_own_hold(self):
        self.doc.claimed_by, self.doc.claimed_at = self.team_nurse, timezone.now()
        self.doc.save()
        self._login(self.team_nurse)
        self.assertEqual(self._later().status_code, 200)
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.claimed_by_id)

    def test_a_fax_someone_else_is_working_is_refused(self):
        from emr.models import OfficeDocument
        self.doc.claimed_by, self.doc.claimed_at = self.attending, timezone.now()
        self.doc.save()
        self._login(self.team_nurse)
        self.assertEqual(self._later().status_code, 409)
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())

    def test_only_a_fax_in_the_pool_can_be_parked(self):
        self._prepared()
        self.client.logout()
        self._login(self.team_nurse)
        response = self._later()
        self.assertEqual((response.status_code, response.json()['error']), (409, 'not_in_pool'))
        self.assertEqual(self._review().state, 'ready')

    def test_parking_twice_keeps_one_office_row(self):
        from emr.models import OfficeDocument
        self._login(self.team_nurse)
        self._later(note='first')
        self.assertEqual(self._later(note='second').status_code, 200)
        self.assertEqual(list(OfficeDocument.objects.filter(document=self.doc).values_list('note', flat=True)),
                         ['second'])

    def test_parking_touches_no_chart(self):
        self._login(self.team_nurse)
        self._later()
        self.assertIsNone(self._stamp())

    def test_switched_off_refuses(self):
        from emr.models import OfficeDocument
        self._login(self.team_nurse)
        with override_settings(FAX_REVIEW_ENABLED=False):
            self.assertEqual(self._later().status_code, 503)
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())


class DocumentEditTests(_FaxReviewBase):
    """POST /api/patient/<pid>/document/<id>/edit — a chart document's PDF
    edited in the app (text, the editor's own signature), with every earlier
    version kept (2026-11-17)."""

    def setUp(self):
        super().setUp()
        from django.core.files.base import ContentFile
        self.chart_doc = Document.objects.create(
            document=ContentFile(b'%PDF-1.4 as it arrived', name='order.pdf'),
            document_name='Home health order', author=self.attending, patient=self.patient)

    def _edit(self, doc=None, patient=None, client_uuid='edit-1', signed=False, text_count=1,
              pages='[1]', content=b'%PDF-1.4 edited', base_file=None, signature_of=None, removed_pages=None,
              rotated_pages=None):
        from django.core.files.uploadedfile import SimpleUploadedFile
        doc = doc or self.chart_doc
        patient = patient or self.patient
        data = {
            'file': SimpleUploadedFile('edited.pdf', content, content_type='application/pdf'),
            'client_uuid': client_uuid, 'signed': 'true' if signed else 'false',
            'text_count': str(text_count), 'pages': pages}
        if base_file is not None:
            data['base_file'] = base_file
        if signature_of is not None:
            data['signature_of'] = str(signature_of)
        if removed_pages is not None:
            data['removed_pages'] = removed_pages
        if rotated_pages is not None:
            data['rotated_pages'] = rotated_pages
        return self.client.post(f'/api/patient/{patient.id}/document/{doc.id}/edit', data=data)

    def _restore(self, edit_id, client_uuid='restore-1', base_file=None, patient=None):
        body = {'edit_id': edit_id, 'client_uuid': client_uuid}
        if base_file is not None:
            body['base_file'] = base_file
        return self.client.post(
            f'/api/patient/{(patient or self.patient).id}/document/{self.chart_doc.id}/restore',
            data=json.dumps(body), content_type='application/json')

    def test_an_edit_replaces_the_file_and_keeps_the_one_before(self):
        from django.core.files.storage import default_storage
        from emr.models import DocumentEdit
        before = self.chart_doc.document.name
        self._login(self.team_nurse)
        response = self._edit()
        self.assertEqual(response.status_code, 200)
        self.chart_doc.refresh_from_db()
        self.assertNotEqual(self.chart_doc.document.name, before)
        self.assertEqual(response.json()['file_path'], self.chart_doc.document.name)
        self.assertEqual(self.chart_doc.file_size, len(b'%PDF-1.4 edited'))
        edit = DocumentEdit.objects.get(document=self.chart_doc)
        self.assertEqual((edit.previous_file, edit.new_file, edit.edited_by_id, edit.signed, edit.text_count),
                         (before, self.chart_doc.document.name, self.team_nurse.id, False, 1))
        self.assertTrue(default_storage.exists(before))
        with default_storage.open(before, 'rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 as it arrived')
        self.assertIn('Edited document: Home health order',
                      list(ProblemActivity.objects.values_list('activity', flat=True)))

    def test_a_signed_edit_is_recorded_as_signed(self):
        from emr.models import DocumentEdit
        self._login(self.attending)
        self.assertEqual(self._edit(signed=True, text_count=0).status_code, 200)
        edit = DocumentEdit.objects.get(document=self.chart_doc)
        self.assertEqual((edit.signed, edit.edited_by_id), (True, self.attending.id))
        activities = list(ProblemActivity.objects.values_list('activity', flat=True))
        self.assertIn('Signed document: Home health order', activities)
        self.assertNotIn('Edited document: Home health order', activities)

    def test_a_retry_writes_nothing_twice(self):
        from emr.models import DocumentEdit
        self._login(self.team_nurse)
        first = self._edit().json()
        self.chart_doc.refresh_from_db()
        name = self.chart_doc.document.name
        again = self._edit(content=b'%PDF-1.4 a second copy').json()
        self.assertTrue(again['already'])
        self.assertEqual(again['edit']['id'], first['edit']['id'])
        self.chart_doc.refresh_from_db()
        self.assertEqual(self.chart_doc.document.name, name)
        self.assertEqual(DocumentEdit.objects.filter(document=self.chart_doc).count(), 1)

    def test_an_edit_made_on_an_old_copy_is_refused(self):
        self._login(self.team_nurse)
        original = self.chart_doc.document.name
        self.assertEqual(self._edit(client_uuid='edit-1', base_file=original).status_code, 200)
        self.chart_doc.refresh_from_db()
        current = self.chart_doc.document.name
        # Another Mac still holds the file as it arrived.
        response = self._edit(client_uuid='edit-2', base_file=original, content=b'%PDF-1.4 old copy')
        self.assertEqual((response.status_code, response.json()['error']), (409, 'file_changed'))
        self.assertEqual(response.json()['file_path'], current)
        self.chart_doc.refresh_from_db()
        self.assertEqual(self.chart_doc.document.name, current)
        self.assertEqual(self.chart_doc.edits.count(), 1)
        # Made on the current file, it is saved.
        self.assertEqual(self._edit(client_uuid='edit-3', base_file=current).status_code, 200)

    def test_a_retry_is_answered_even_though_its_base_file_is_now_old(self):
        self._login(self.team_nurse)
        original = self.chart_doc.document.name
        first = self._edit(client_uuid='edit-1', base_file=original).json()
        again = self._edit(client_uuid='edit-1', base_file=original)
        self.assertEqual(again.status_code, 200)
        self.assertEqual((again.json()['already'], again.json()['edit']['id']), (True, first['edit']['id']))

    def test_staff_place_the_physicians_signature_and_the_record_says_who(self):
        from emr.models import DocumentEdit
        self._login(self.team_nurse)
        response = self._edit(signed=True, text_count=0, signature_of=self.attending.id)
        self.assertEqual(response.status_code, 200)
        edit = DocumentEdit.objects.get(document=self.chart_doc)
        self.assertEqual((edit.signed, edit.signature_of_id, edit.edited_by_id),
                         (True, self.attending.id, self.team_nurse.id))
        physician = self.attending.get_full_name() or self.attending.username
        self.assertIn(f"Signed document: Home health order with {physician}'s signature",
                      list(ProblemActivity.objects.values_list('activity', flat=True)))
        listed = self.client.get(f'/api/patient/{self.patient.id}/document/{self.chart_doc.id}/edits').json()['edits']
        self.assertEqual((listed[0]['signature_of_name'], listed[0]['edited_by_name']), (physician, 'Amy Stone'))

    def test_a_signature_of_someone_the_editor_does_not_work_for_is_refused(self):
        self._login(self.team_nurse)
        for who in (self.stranger_doc, self.patient):
            response = self._edit(signed=True, text_count=0, signature_of=who.id, client_uuid=f'sig-{who.id}')
            self.assertEqual((response.status_code, response.json()['error']), (400, 'signature_not_allowed'))
        # A physician the nurse works for, who can't open this chart.
        PhysicianTeam.objects.create(physician=self.stranger_doc, member=self.team_nurse)
        response = self._edit(signed=True, text_count=0, signature_of=self.stranger_doc.id, client_uuid='sig-x')
        self.assertEqual((response.status_code, response.json()['error']), (400, 'signature_not_allowed'))
        self.chart_doc.refresh_from_db()
        self.assertFalse(self.chart_doc.edits.exists())

    def test_pages_removed_on_the_chart_are_recorded_and_the_text_read_again(self):
        from django.core.files.storage import default_storage
        from emr.models import DocumentEdit
        self.chart_doc.extracted_text = 'page one page two page three'
        self.chart_doc.save()
        before = self.chart_doc.document.name
        self._login(self.team_nurse)
        response = self._edit(text_count=0, pages='[]', removed_pages='[3, 2]', content=b'%PDF-1.4 kept')
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['edit']['kind'], response.json()['edit']['removed_pages']), ('pages', [2, 3]))
        self.chart_doc.refresh_from_db()
        self.assertIsNone(self.chart_doc.extracted_text)
        edit = DocumentEdit.objects.get(document=self.chart_doc)
        self.assertEqual((edit.kind, edit.previous_file), ('pages', before))
        self.assertTrue(default_storage.exists(before))
        self.assertIn('Removed pages 2, 3 of Home health order',
                      list(ProblemActivity.objects.values_list('activity', flat=True)))

    def test_rotating_pages_is_its_own_change_and_clears_the_text(self):
        from django.core.files.storage import default_storage
        from emr.models import DocumentEdit
        self.chart_doc.extracted_text = 'sideways garbage'
        self.chart_doc.save()
        before = self.chart_doc.document.name
        self._login(self.team_nurse)
        response = self._edit(text_count=0, pages='[]', rotated_pages='[3, 1]', content=b'%PDF-1.4 upright')
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['edit']['kind'], response.json()['edit']['pages']), ('rotate', [1, 3]))
        self.chart_doc.refresh_from_db()
        self.assertIsNone(self.chart_doc.extracted_text)
        edit = DocumentEdit.objects.get(document=self.chart_doc)
        self.assertEqual((edit.kind, edit.previous_file), ('rotate', before))
        self.assertTrue(default_storage.exists(before))
        self.assertIn('Rotated pages 1, 3 of Home health order',
                      list(ProblemActivity.objects.values_list('activity', flat=True)))

    def test_rotating_and_removing_in_one_change_says_both(self):
        self._login(self.team_nurse)
        response = self._edit(text_count=0, pages='[]', removed_pages='[2]', rotated_pages='[1]')
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['edit']['kind'], response.json()['edit']['pages'],
                          response.json()['edit']['removed_pages']), ('pages', [1], [2]))
        self.assertIn('Removed page 2 and rotated page 1 of Home health order',
                      list(ProblemActivity.objects.values_list('activity', flat=True)))

    def test_an_edit_with_no_rotation_and_nothing_added_is_still_refused(self):
        self._login(self.team_nurse)
        response = self._edit(text_count=0, pages='[]', rotated_pages='[]')
        self.assertEqual((response.status_code, response.json()['error']), (400, 'nothing_added'))

    def test_a_restore_brings_back_an_earlier_version_and_keeps_the_one_it_replaces(self):
        from emr.models import DocumentEdit
        self._login(self.team_nurse)
        original = self.chart_doc.document.name
        first = self._edit(client_uuid='edit-1', content=b'%PDF-1.4 with text').json()['edit']
        self.chart_doc.refresh_from_db()
        with_text = self.chart_doc.document.name
        second = self._edit(client_uuid='edit-2', text_count=0, pages='[]', removed_pages='[1]',
                            content=b'%PDF-1.4 a page out').json()['edit']
        self.chart_doc.refresh_from_db()
        a_page_out = self.chart_doc.document.name
        self.chart_doc.extracted_text = 'read since'
        self.chart_doc.save()

        # Another Mac still holds the file before the page came out.
        stale = self._restore(second['id'], base_file=with_text)
        self.assertEqual((stale.status_code, stale.json()['error']), (409, 'file_changed'))

        response = self._restore(second['id'], base_file=a_page_out)
        self.assertEqual(response.status_code, 200)
        self.chart_doc.refresh_from_db()
        self.assertEqual(self.chart_doc.document.name, with_text)
        self.assertEqual(response.json()['file_path'], with_text)
        self.assertIsNone(self.chart_doc.extracted_text, 'the pages changed, so the text is read again')
        restore = DocumentEdit.objects.get(kind='restore')
        self.assertEqual((restore.previous_file, restore.new_file, restore.restored_edit_id, restore.edited_by_id),
                         (a_page_out, with_text, second['id'], self.team_nurse.id))
        self.assertIn('Restored an earlier version of document: Home health order',
                      list(ProblemActivity.objects.values_list('activity', flat=True)))
        # A retry answers the first restore; restoring what is already there is refused.
        again = self._restore(second['id'], base_file=a_page_out)
        self.assertTrue(again.json()['already'])
        same = self._restore(second['id'], client_uuid='restore-2')
        self.assertEqual((same.status_code, same.json()['error']), (409, 'already_current'))
        # Back to the file as it was filed; the page-out version is still kept.
        self.assertEqual(self._restore(first['id'], client_uuid='restore-3').status_code, 200)
        self.chart_doc.refresh_from_db()
        self.assertEqual(self.chart_doc.document.name, original)
        url = f'/api/patient/{self.patient.id}/document/{self.chart_doc.id}/before-edits'
        self.assertEqual(b''.join(self.client.get(url).streaming_content), b'%PDF-1.4 as it arrived')

    def test_a_restore_works_on_a_storage_whose_exists_always_says_no(self):
        """Same production storage behaviour: every restore was refused as
        file_missing."""
        from django.core.files.storage import FileSystemStorage
        self._login(self.team_nurse)
        first = self._edit(client_uuid='edit-1', content=b'%PDF-1.4 with text').json()['edit']
        with mock.patch.object(FileSystemStorage, 'exists', lambda storage, name: False):
            response = self._restore(first['id'], client_uuid='restore-gcs')
        self.assertEqual(response.status_code, 200, response.content)
        self.chart_doc.refresh_from_db()
        with self.chart_doc.document.open('rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 as it arrived', 'back to the file as it was filed')

    def test_a_restore_is_staff_only_and_only_of_this_documents_changes(self):
        self._login(self.team_nurse)
        edit = self._edit().json()['edit']
        response = self._restore(9999999, client_uuid='restore-x')
        self.assertEqual((response.status_code, response.json()['error']), (404, 'edit_not_found'))
        self.client.logout()
        self._login(self.patient)
        response = self._restore(edit['id'], client_uuid='restore-y')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_an_edit_that_adds_nothing_or_is_not_a_pdf_is_refused(self):
        self._login(self.team_nurse)
        response = self._edit(text_count=0)
        self.assertEqual((response.status_code, response.json()['error']), (400, 'nothing_added'))
        response = self._edit(client_uuid='edit-2', content=b'GIF89a not a pdf')
        self.assertEqual((response.status_code, response.json()['error']), (400, 'not_a_pdf'))

    def test_a_patient_and_a_stranger_get_a_json_not_found(self):
        for who in (self.patient, self.stranger_nurse):
            self._login(who)
            response = self._edit()
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response['Content-Type'], 'application/json')
            self.client.logout()
        self.chart_doc.refresh_from_db()
        self.assertFalse(self.chart_doc.edits.exists())

    def test_a_document_on_another_chart_is_not_found(self):
        PatientController.objects.create(patient=self.other_patient, physician=self.attending)
        self._login(self.team_nurse)
        self.assertEqual(self._edit(patient=self.other_patient).status_code, 404)

    def test_switched_off_refuses(self):
        self._login(self.team_nurse)
        with override_settings(DOCUMENT_EDIT_ENABLED=False):
            response = self._edit()
        self.assertEqual((response.status_code, response.json()['error']), (503, 'document_edit_disabled'))

    def test_the_history_says_who_edited_and_whether_they_signed(self):
        self._login(self.team_nurse)
        self._edit(client_uuid='edit-1', text_count=2, pages='[1, 2]')
        self.client.logout()
        self._login(self.attending)
        self._edit(client_uuid='edit-2', signed=True, text_count=0, pages='[2]')
        edits = self.client.get(f'/api/patient/{self.patient.id}/document/{self.chart_doc.id}/edits').json()['edits']
        self.assertEqual([(e['edited_by_name'], e['signed'], e['text_count'], e['pages']) for e in edits],
                         [('Amy Stone', False, 2, [1, 2]), (self.attending.get_full_name() or self.attending.username,
                                                             True, 0, [2])])

    def test_the_version_before_the_first_edit_is_served(self):
        self._login(self.team_nurse)
        url = f'/api/patient/{self.patient.id}/document/{self.chart_doc.id}/before-edits'
        response = self.client.get(url)
        self.assertEqual((response.status_code, response.json()['error']), (404, 'not_edited'))
        self._edit(client_uuid='edit-1')
        self._edit(client_uuid='edit-2', content=b'%PDF-1.4 edited twice')
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4 as it arrived')

    def test_pages_cannot_be_removed_once_a_fax_was_edited(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._prepared()  # filed to the chart, waiting for the physician
        response = self._edit(doc=self.doc, signed=True, text_count=0)
        self.assertEqual(response.status_code, 200)
        review = self.client.get(f'/api/fax/review/{self.doc.id}').json()['review']
        self.assertTrue(review['edited'])
        self.doc.refresh_from_db()
        self.assertEqual(review['file_path'], self.doc.document.name)
        response = self.client.post(f'/api/fax/review/{self.doc.id}/pages', data={
            'removed_pages': '[1]', 'original_page_count': '2',
            'file': SimpleUploadedFile('k.pdf', b'%PDF-1.4 kept', content_type='application/pdf')})
        self.assertEqual((response.status_code, response.json()['error']), (409, 'document_edited'))

    def test_an_edit_stamps_the_chart(self):
        self._login(self.team_nurse)
        before = self._stamp()
        self._edit()
        after = self._stamp()
        self.assertIsNotNone(after)
        self.assertTrue(before is None or after > before)


class FaxReviewListTests(_FaxReviewBase):
    """GET /api/fax/reviews and the chart's document reviews."""

    def test_the_queue_shows_what_was_prepared_flagged_first(self):
        from django.core.files.base import ContentFile
        plain = Document.objects.create(document=ContentFile(b'%PDF-1.4', name='b.pdf'),
                                        document_name='Letter', author=self.attending, team=self.attending)
        self._login(self.team_nurse)
        self._post('ready', {'patient_id': self.patient.id, 'label': 'Correspondence'}, doc=plain)
        self._ready()
        self.client.logout()
        self._login(self.attending)
        body = self.client.get('/api/fax/reviews').json()
        self.assertTrue(body['enabled'] and body['is_approver'])
        self.assertEqual([r['document_id'] for r in body['queue']], [self.doc.id, plain.id])
        row = body['queue'][0]
        self.assertEqual((row['patient']['name'], row['prepared_by_name'], row['note'], row['labels']),
                         ('Nora Vance', 'Amy Stone', 'K is 5.9', ['Laboratory']))
        self.assertEqual(row['order_todo']['title'], 'CMP')
        self.assertIn(self.order.id, [o['id'] for o in row['open_orders']])
        self.assertEqual({p['name'] for p in row['problems']}, {'Hypertension', 'Diabetes'})

    def test_another_teams_queue_is_not_shown(self):
        self._prepared()
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertEqual(self.client.get('/api/fax/reviews').json()['queue'], [])
        self.client.logout()
        self._login(self.stranger_doc)
        self.assertEqual(self.client.get('/api/fax/reviews').json()['queue'], [])

    def test_the_chart_says_not_yet_reviewed_then_reviewed(self):
        self._prepared()
        url = f'/api/patient/{self.patient.id}/document-reviews'
        self.assertEqual(self.client.get(url).json()['reviews'][0]['state'], 'ready')
        self._post('approve', {'next_step': 'nothing_to_tell'})
        row = self.client.get(url).json()['reviews'][0]
        self.assertEqual((row['state'], row['document_id']), ('approved', self.doc.id))
        self.assertIsNotNone(row['approved_at'])
        self.client.logout()
        self._login(self.stranger_doc)
        self.assertEqual(self.client.get(url).status_code, 404)


class FaxReviewApproveTests(_FaxReviewBase):
    """POST /api/fax/review/<id>/approve — one click, and the follow-through
    is made of ordinary todos."""

    def _todo(self, todo_id):
        return ToDo.objects.get(id=todo_id)

    def test_only_the_physician_whose_pool_it_is_approves(self):
        self._prepared()
        for user in (self.team_nurse, self.admin_user):
            self.client.logout()
            self._login(user)
            response = self._post('approve', {'next_step': 'nothing_to_tell'})
            self.assertEqual(response.status_code, 403, user.username)
            self.assertEqual(response.json()['error'], 'not_approver')
        self.client.logout()
        self._login(self.stranger_doc)
        self.assertEqual(self._post('approve', {'next_step': 'nothing_to_tell'}).status_code, 404)
        self.assertEqual(self._review().state, 'ready')

    def test_nothing_to_tell_links_the_order_and_makes_no_todo(self):
        self._prepared()
        before = ToDo.objects.count()
        body = self._post('approve', {'next_step': 'nothing_to_tell'}).json()
        self.assertEqual((body['todo_ids'], ToDo.objects.count()), ([], before))
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=self.order).exists())
        self.order.refresh_from_db()
        self.assertFalse(self.order.accomplished)
        review = self._review()
        self.assertEqual((review.state, review.approved_by_id, review.next_step),
                         ('approved', self.attending.id, 'nothing_to_tell'))
        self.assertTrue(TodoActivity.objects.filter(todo=self.order, activity='Linked document: CMP').exists())

    def test_staff_call_makes_a_todo_tagged_to_the_preparer(self):
        self.problem.authenticated = False
        self.problem.save()
        self._prepared()
        body = self._post('approve', {'next_step': 'staff_call', 'message': 'Stop the K supplement',
                                      'mark_order_done': True}).json()
        todo = self._todo(body['todo_ids'][0])
        # The message is the todo's comment, never its title (2026-12-05).
        self.assertEqual((todo.todo, todo.problem_id, todo.patient_id, todo.user_id),
                         ('Call Nora Vance about CMP', self.problem.id, self.patient.id,
                          self.attending.id))
        self.assertEqual(list(ToDoComment.objects.filter(todo=todo).values_list('comment', 'user_id')),
                         [('Stop the K supplement', self.attending.id)])
        tag = TaggedToDoOrder.objects.get(todo=todo)
        self.assertEqual((tag.user_id, tag.status), (self.team_nurse.id, 0))
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=todo).exists())
        activities = list(TodoActivity.objects.filter(todo=todo).values_list('activity', flat=True))
        self.assertIn('Added todo: Call Nora Vance about CMP', activities)
        self.assertIn('Added comment', activities)
        self.assertIn('Tagged Amy Stone', activities)
        self.assertTrue(ProblemActivity.objects.filter(
            problem=self.problem, activity='Added todo: Call Nora Vance about CMP').exists())
        # The order is checked off, with the rows a check-off writes.
        self.order.refresh_from_db()
        self.assertTrue(self.order.accomplished and self.order.accomplished_at is not None)
        self.assertTrue(TodoActivity.objects.filter(
            todo=self.order, activity='Updated status to accomplished').exists())
        self.assertTrue(self._review().order_marked_done)
        # A physician's todo write attests the problem.
        self.problem.refresh_from_db()
        self.assertTrue(self.problem.authenticated)

    def test_a_call_with_a_follow_up_order_is_one_todo_named_after_the_order(self):
        self._prepared()
        before = ToDo.objects.count()
        body = self._post('approve', {'next_step': 'staff_call', 'message': 'creatinine a little high',
                                      'follow_up_title': 'CMP', 'follow_up_days': 30}).json()
        self.assertEqual((len(body['todo_ids']), ToDo.objects.count()), (1, before + 1))
        todo = self._todo(body['todo_ids'][0])
        self.assertEqual(todo.todo, 'CMP')
        self.assertAlmostEqual((todo.due_date - timezone.now()).days, 29, delta=1)
        self.assertEqual(list(ToDoComment.objects.filter(todo=todo).values_list('comment', flat=True)),
                         ['Call Nora Vance: creatinine a little high'])
        self.assertEqual([l.name for l in todo.labels.all()], ['Laboratory'])
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=todo).exists())
        self.assertEqual(TaggedToDoOrder.objects.get(todo=todo).user_id, self.team_nurse.id)

    def test_i_will_call_with_a_follow_up_tags_the_physician_and_the_preparer(self):
        self._prepared()
        body = self._post('approve', {'next_step': 'physician_call', 'follow_up_title': 'BMP',
                                      'follow_up_days': 7}).json()
        todo = self._todo(body['todo_ids'][0])
        self.assertEqual(todo.todo, 'BMP')
        self.assertEqual(set(TaggedToDoOrder.objects.filter(todo=todo).values_list('user_id', flat=True)),
                         {self.attending.id, self.team_nurse.id})
        self.assertEqual(ToDoComment.objects.get(todo=todo).comment, 'Call Nora Vance about CMP')

    def test_the_new_todo_goes_to_the_staff_member_chosen_with_its_comment(self):
        self._prepared()
        before = ToDo.objects.count()
        body = self._post('approve', {
            'next_step': 'staff_call', 'problem_id': self.other_problem.id,
            'message': 'ignored', 'follow_up_title': 'ignored', 'follow_up_days': 3,
            'todo': {'title': 'CMP', 'comment': 'Call Nora: recheck in a month, well hydrated.',
                     'for_user_id': self.stranger_nurse.id, 'days': 30}}).json()
        self.assertEqual((len(body['todo_ids']), ToDo.objects.count()), (1, before + 1))
        todo = self._todo(body['todo_ids'][0])
        self.assertEqual((todo.todo, todo.problem_id, todo.user_id),
                         ('CMP', self.other_problem.id, self.attending.id))
        self.assertAlmostEqual((todo.due_date - timezone.now()).days, 29, delta=1)
        self.assertEqual(ToDoComment.objects.get(todo=todo).comment,
                         'Call Nora: recheck in a month, well hydrated.')
        tag = TaggedToDoOrder.objects.get(todo=todo)
        self.assertEqual((tag.user_id, tag.status), (self.stranger_nurse.id, 0))
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=todo).exists())
        self.assertEqual(self._review().state, 'approved')

    def test_the_new_todo_needs_no_comment_and_no_due_date(self):
        self._prepared()
        body = self._post('approve', {'next_step': 'staff_call',
                                      'todo': {'title': 'Schedule a visit', 'for_user_id': self.team_nurse.id}}).json()
        todo = self._todo(body['todo_ids'][0])
        self.assertEqual((todo.todo, todo.due_date), ('Schedule a visit', None))
        self.assertFalse(ToDoComment.objects.filter(todo=todo).exists())
        self.assertEqual(list(todo.labels.all()), [])

    def test_the_new_todo_is_refused_whole_without_a_title_or_a_staff_member(self):
        self._prepared()
        before = ToDo.objects.count()
        cases = [
            ({'title': '  ', 'for_user_id': self.team_nurse.id}, 400, 'todo_title_required'),
            ({'title': 'CMP', 'for_user_id': self.patient.id}, 404, 'todo_user_not_found'),
            ({'title': 'CMP'}, 404, 'todo_user_not_found'),
            ({'title': 'CMP', 'for_user_id': self.team_nurse.id, 'days': 0}, 400, 'todo_days_invalid'),
        ]
        for todo, status, error in cases:
            response = self._post('approve', {'next_step': 'staff_call', 'todo': todo})
            self.assertEqual((response.status_code, response.json()['error']), (status, error), todo)
        self.assertEqual((ToDo.objects.count(), self._review().state), (before, 'ready'))

    def test_i_will_call_is_tagged_to_the_physician(self):
        self._prepared()
        body = self._post('approve', {'next_step': 'physician_call'}).json()
        todo = self._todo(body['todo_ids'][0])
        self.assertEqual(todo.todo, 'Call Nora Vance about CMP')
        self.assertEqual(TaggedToDoOrder.objects.get(todo=todo).user_id, self.attending.id)

    def test_tell_the_patient_is_a_todo_for_the_preparer_under_the_faxs_problem(self):
        self._prepared()
        body = self._post('approve', {'next_step': 'tell_patient'}).json()
        self.assertEqual(self._todo(body['todo_ids'][0]).todo, 'Tell Nora Vance the CMP is fine')
        from django.core.files.base import ContentFile
        second = Document.objects.create(document=ContentFile(b'%PDF-1.4', name='c.pdf'),
                                         document_name='Lipid', author=self.attending, team=self.attending)
        self.client.logout()
        self._login(self.team_nurse)
        self._post('ready', {'patient_id': self.patient.id, 'problem_ids': [self.other_problem.id]}, doc=second)
        self.client.logout()
        self._login(self.attending)
        body = self._post('approve', {'next_step': 'tell_patient'}, doc=second).json()
        told = self._todo(body['todo_ids'][0])
        self.assertEqual((told.todo, told.problem_id),
                         ('Tell Nora Vance the Lipid is fine', self.other_problem.id))
        self.assertEqual(TaggedToDoOrder.objects.get(todo=told).user_id, self.team_nurse.id)

    def test_there_is_no_letter_step(self):
        # Owner decision 2026-11-17: Return means nothing to tell, results
        # included; a patient is told through "tell the patient" (key 3).
        self._prepared()
        todos = ToDo.objects.count()
        response = self._post('approve', {'next_step': 'normal_letter'})
        self.assertEqual((response.status_code, response.json()['error']), (400, 'next_step_required'))
        self.assertEqual(ToDo.objects.count(), todos)
        self.assertEqual(self._review().state, 'ready')

    def test_a_follow_up_order_is_a_dated_todo_for_the_preparer(self):
        self._prepared()
        body = self._post('approve', {'next_step': 'nothing_to_tell', 'follow_up_title': 'BMP',
                                      'follow_up_days': 7, 'problem_id': self.other_problem.id}).json()
        todo = self._todo(body['todo_ids'][0])
        self.assertEqual((todo.todo, todo.problem_id), ('BMP', self.other_problem.id))
        self.assertAlmostEqual((todo.due_date - timezone.now()).days, 6, delta=1)
        self.assertEqual([l.name for l in todo.labels.all()], ['Laboratory'])
        self.assertEqual(TaggedToDoOrder.objects.get(todo=todo).user_id, self.team_nurse.id)

    def test_a_follow_up_needs_a_due_date(self):
        self._prepared()
        response = self._post('approve', {'next_step': 'nothing_to_tell', 'follow_up_title': 'BMP'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._review().state, 'ready')

    def test_a_todo_with_no_problem_to_go_under_is_refused_whole(self):
        from django.core.files.base import ContentFile
        bare = Document.objects.create(document=ContentFile(b'%PDF-1.4', name='d.pdf'),
                                       document_name='Note', author=self.attending, team=self.attending)
        self._login(self.team_nurse)
        self._post('ready', {'patient_id': self.patient.id}, doc=bare)
        self.client.logout()
        self._login(self.attending)
        before = ToDo.objects.count()
        response = self._post('approve', {'next_step': 'staff_call'}, doc=bare)
        self.assertEqual((response.status_code, response.json()['error']), (400, 'problem_required'))
        self.assertEqual(ToDo.objects.count(), before)
        from emr.models import DocumentReview
        self.assertEqual(DocumentReview.objects.get(document=bare).state, 'ready')

    def test_approving_twice_makes_one_set_of_todos(self):
        self._prepared()
        first = self._post('approve', {'next_step': 'staff_call'}).json()
        count = ToDo.objects.count()
        second = self._post('approve', {'next_step': 'staff_call'}).json()
        self.assertEqual(len(first['todo_ids']), 1)
        self.assertEqual((second['already'], second['todo_ids'], ToDo.objects.count()), (True, [], count))

    def test_what_the_physician_changed_is_recorded(self):
        self._prepared()
        self._post('approve', {'next_step': 'nothing_to_tell', 'edits': {
            'document_name': 'CMP 11/16', 'label': 'Laboratory',
            'problem_ids': [self.problem.id, self.other_problem.id], 'order_todo_id': None}})
        review = self._review()
        fields = [c['field'] for c in json.loads(review.changes)]
        self.assertEqual(fields, ['document_name', 'problems', 'order'])
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document_name, 'CMP 11/16')
        self.assertFalse(DocumentTodo.objects.filter(document=self.doc).exists())
        week = self.client.get('/api/fax/reviews').json()['week']
        self.assertEqual(week, {'approved': 1, 'changed': 1})

    def test_an_unchanged_edit_records_nothing(self):
        self._prepared()
        self._post('approve', {'next_step': 'nothing_to_tell', 'edits': {
            'document_name': 'CMP', 'label': 'laboratory', 'problem_ids': [self.problem.id],
            'order_todo_id': self.order.id}})
        self.assertEqual(self._review().changes, '[]')

    def test_send_back_returns_it_to_staff_with_the_note(self):
        self._prepared()
        self.assertEqual(self._post('send-back', {'note': 'Wrong patient: this is Doris'}).status_code, 200)
        review = self._review()
        self.assertEqual((review.state, review.returned_note, review.returned_by_id),
                         ('returned', 'Wrong patient: this is Doris', self.attending.id))
        self.assertEqual(self._post('approve', {'next_step': 'nothing_to_tell'}).status_code, 409)
        self.client.logout()
        self._login(self.team_nurse)
        body = self.client.get('/api/fax/reviews').json()
        self.assertEqual([r['document_id'] for r in body['returned']], [self.doc.id])
        self.assertEqual(self._post('send-back', {}).status_code, 403)


class FaxReviewSetAsideTests(_FaxReviewBase):
    """Set aside and restore — retired 2026-11-18. Build 86 still calls them:
    set aside moves the document to the Office list, restore sends an Office
    document back to the pool."""

    def test_a_pool_fax_set_aside_goes_to_office_and_restore_brings_it_back(self):
        from emr.models import OfficeDocument
        self._login(self.team_nurse)
        self.assertEqual(self._post('set-aside').status_code, 200)
        self.assertEqual(self.client.get('/api/team/unassigned-documents/list').json()['documents'], [])
        self.assertEqual(OfficeDocument.objects.get(document=self.doc).source, 'pool')
        self.assertEqual(self.client.get('/api/fax/reviews').json()['set_aside'], [])
        self.assertEqual(self._post('restore').status_code, 200)
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())
        pool = self.client.get('/api/team/unassigned-documents/list').json()['documents']
        self.assertEqual([d['id'] for d in pool], [self.doc.id])

    def test_a_waiting_fax_set_aside_leaves_the_chart_for_office(self):
        from emr.models import OfficeDocument
        self._prepared()
        self.assertEqual(self._post('set-aside').status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id), (None, self.attending.id))
        self.assertFalse(DocumentProblem.objects.filter(document=self.doc).exists())
        self.assertTrue(ProblemActivity.objects.filter(
            problem=self.problem, activity='Removed document: CMP').exists())
        self.assertEqual(self.client.get(f'/api/patient/{self.patient.id}/document-reviews').json()['reviews'], [])
        self.assertEqual(OfficeDocument.objects.get(document=self.doc).source, 'queue')
        self.assertEqual(self._review().state, 'new')

    def test_an_approved_fax_cannot_be_set_aside(self):
        from emr.models import OfficeDocument
        self._prepared()
        self._post('approve', {'next_step': 'nothing_to_tell'})
        self.assertEqual(self._post('set-aside').status_code, 409)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.patient_id, self.patient.id)
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())

    def test_restore_of_a_document_never_in_office_does_nothing(self):
        self._login(self.team_nurse)
        self._ready()
        self.assertEqual(self._post('restore').json().get('already'), True)
        self.assertEqual(self._review().state, 'ready')


class ChartDocumentDeleteFilesTests(_FaxReviewBase):
    """DELETE /api/patient/<pid>/document/<id> (2026-11-18, the Delete
    button on "Faxes for you"): every stored copy goes with the row, the fax
    as received and earlier edit versions included. Before, only the current
    file was removed."""

    def _stored(self, name):
        from django.core.files.storage import default_storage
        return default_storage.exists(name)  # local storage: a real check

    def test_a_fax_in_the_queue_is_deleted_with_its_original(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from emr.models import DocumentReview
        self._prepared()
        self.client.post(f'/api/fax/review/{self.doc.id}/pages', data={
            'removed_pages': json.dumps([1]), 'original_page_count': '3',
            'file': SimpleUploadedFile('kept.pdf', b'%PDF-1.4 kept pages', content_type='application/pdf')})
        review = self._review()
        self.doc.refresh_from_db()
        kept, original = self.doc.document.name, review.original_file
        self.assertTrue(self._stored(kept) and self._stored(original))
        self.client.logout()
        self._login(self.attending)
        response = self.client.delete(f'/api/patient/{self.patient.id}/document/{self.doc.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._list_queue(), [], 'it leaves the queue at once')
        self.assertTrue(self._stored(kept) and self._stored(original), 'kept while it can be undone')
        # Held for Undo Delete (2026-12-05), then purged for good.
        from emr import document_trash
        from emr.models import DeletedDocument
        self.assertTrue(Document.objects.filter(id=self.doc.id, patient__isnull=True, team__isnull=True).exists())
        with self.captureOnCommitCallbacks(execute=True):
            document_trash.purge(DeletedDocument.objects.get(document_id=self.doc.id))
        self.assertFalse(Document.objects.filter(id=self.doc.id).exists())
        self.assertFalse(DocumentReview.objects.filter(document_id=self.doc.id).exists())
        self.assertFalse(self._stored(kept), 'the current file is deleted')
        self.assertFalse(self._stored(original), 'the fax as received is deleted too')
        self.assertTrue(ProblemActivity.objects.filter(activity__startswith='Removed document:').exists())
        self.assertEqual(self._list_queue(), [], 'it leaves the queue')

    def _list_queue(self):
        return self.client.get('/api/fax/reviews').json().get('queue', [])


class FaxReviewPagesTests(_FaxReviewBase):
    """POST /api/fax/review/<id>/pages — the kept pages replace the file; the
    fax as received is kept and can be served and restored."""

    def _pages(self, removed, data=b'%PDF-1.4 kept pages', count=3, reasons=None):
        from django.core.files.uploadedfile import SimpleUploadedFile
        body = {'removed_pages': json.dumps(removed), 'original_page_count': str(count)}
        if reasons:
            body['reasons'] = json.dumps(reasons)
        if data is not None:
            body['file'] = SimpleUploadedFile('kept.pdf', data, content_type='application/pdf')
        return self.client.post(f'/api/fax/review/{self.doc.id}/pages', data=body)

    def _file(self):
        self.doc.refresh_from_db()
        with self.doc.document.open('rb') as handle:
            return handle.read()

    def test_removing_a_page_keeps_the_fax_as_received(self):
        self._login(self.team_nurse)
        response = self._pages([1], reasons={'1': 'Cover sheet'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._file(), b'%PDF-1.4 kept pages')
        entry = response.json()['removed_pages'][0]
        self.assertEqual((entry['page'], entry['by_name'], entry['reason']), (1, 'Amy Stone', 'Cover sheet'))
        original = self.client.get(f'/api/fax/review/{self.doc.id}/original')
        self.assertEqual(b''.join(original.streaming_content), b'%PDF-1.4 as received')
        self.assertEqual(self.doc.file_size, len(b'%PDF-1.4 kept pages'))

    def test_the_original_is_served_by_a_storage_whose_exists_always_says_no(self):
        """Production 2026-11-18: django-storages' GoogleCloudStorage.exists()
        answers False whenever file_overwrite is on (the default), so every
        original was refused with no_original right after a removal."""
        from django.core.files.storage import FileSystemStorage
        self._login(self.team_nurse)
        with mock.patch.object(FileSystemStorage, 'exists', lambda storage, name: False):
            self.assertEqual(self._pages([1]).status_code, 200)
            original = self.client.get(f'/api/fax/review/{self.doc.id}/original')
            self.assertEqual(original.status_code, 200)
            self.assertEqual(b''.join(original.streaming_content), b'%PDF-1.4 as received')

    def test_a_second_removal_keeps_the_first_entry_and_the_same_original(self):
        self._login(self.team_nurse)
        self._pages([1])
        first = self._review().removed_pages
        self.client.logout()
        self._login(self.attending)
        self._pages([1, 3], data=b'%PDF-1.4 one page left')
        entries = json.loads(self._review().removed_pages)
        self.assertEqual(entries[0], json.loads(first)[0])
        self.assertEqual((entries[1]['page'], entries[1]['by']), (3, self.attending.id))
        original = self.client.get(f'/api/fax/review/{self.doc.id}/original')
        self.assertEqual(b''.join(original.streaming_content), b'%PDF-1.4 as received')

    def test_putting_every_page_back_restores_the_file_as_received(self):
        self._login(self.team_nurse)
        self._pages([2])
        self.assertEqual(self._pages([], data=None).status_code, 200)
        self.assertEqual(self._file(), b'%PDF-1.4 as received')
        review = self._review()
        self.assertEqual((review.removed_pages, review.original_file), ('[]', ''))
        self.assertEqual(self.client.get(f'/api/fax/review/{self.doc.id}/original').status_code, 404)

    def test_the_last_page_and_a_non_pdf_are_refused(self):
        self._login(self.team_nurse)
        self.assertEqual(self._pages([1, 2, 3]).status_code, 400)
        self.assertEqual(self._pages([1], data=b'not a pdf').status_code, 400)
        self.assertEqual(self._pages([1], data=None).status_code, 400)
        self.assertEqual(self._file(), b'%PDF-1.4 as received')

    def test_pages_removed_by_the_physician_count_as_a_change(self):
        self._prepared()
        self._pages([1])
        self._post('approve', {'next_step': 'nothing_to_tell'})
        self.assertEqual([c['field'] for c in json.loads(self._review().changes)], ['pages'])
        self.assertEqual(self._pages([1, 2]).status_code, 409)

    def test_the_text_is_cleared_so_the_kept_pages_are_read_again(self):
        self.doc.extracted_text, self.doc.extracted_text_at = 'cover\fresult', timezone.now()
        self.doc.save()
        self._login(self.team_nurse)
        self._pages([1])
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.extracted_text)

    def test_another_team_cannot_touch_or_read_it(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self._pages([1]).status_code, 404)
        self.assertEqual(self.client.get(f'/api/fax/review/{self.doc.id}/original').status_code, 404)


class FaxReviewStampTests(_FaxReviewBase):
    """Each review write that changes a chart moves that chart's stamp (the
    routes carry the document, not the patient, in their URL)."""

    def _moves(self, action):
        before = self._stamp()
        action()
        after = self._stamp()
        self.assertIsNotNone(after)
        self.assertTrue(before is None or after > before)

    def test_ready_send_back_approve_set_aside_and_pages_each_stamp_the_chart(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._login(self.team_nurse)
        self._moves(lambda: self._ready())
        self.client.logout()
        self._login(self.attending)
        self._moves(lambda: self._post('send-back', {'note': 'check'}))
        self._moves(lambda: self.client.post(f'/api/fax/review/{self.doc.id}/pages', data={
            'removed_pages': '[1]', 'original_page_count': '2',
            'file': SimpleUploadedFile('k.pdf', b'%PDF-1.4 kept', content_type='application/pdf')}))
        self.client.logout()
        self._login(self.team_nurse)
        self._moves(lambda: self._ready())
        self.client.logout()
        self._login(self.attending)
        self._moves(lambda: self._post('approve', {'next_step': 'nothing_to_tell'}))

    def test_setting_a_waiting_fax_aside_stamps_the_chart_it_leaves(self):
        self._prepared()
        self._moves(lambda: self._post('set-aside'))

    def test_filing_without_review_stamps_the_chart(self):
        self._login(self.team_nurse)
        self._moves(lambda: self._post('file', {'patient_id': self.patient.id, 'label': 'Correspondence'}))


class FaxReviewFollowUpTests(_FaxReviewBase):
    """One document's review, who may read a chart's reviews, how much the
    lists carry, and which labels a review changes."""

    def test_one_documents_review_says_which_pages_are_out(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._login(self.team_nurse)
        url = f'/api/fax/review/{self.doc.id}'
        self.assertEqual(self.client.get(url).json()['review'], None)
        self.client.post(f'/api/fax/review/{self.doc.id}/pages', data={
            'removed_pages': '[1]', 'original_page_count': '3',
            'file': SimpleUploadedFile('k.pdf', b'%PDF-1.4 kept', content_type='application/pdf')})
        review = self.client.get(url).json()['review']
        self.assertEqual((review['state'], [p['page'] for p in review['removed_pages']], review['has_original']),
                         ('new', [1], True))
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self._login(self.patient)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_a_patient_cannot_read_their_charts_review_marks(self):
        self._prepared()
        self.client.logout()
        self._login(self.patient)
        response = self.client.get(f'/api/patient/{self.patient.id}/document-reviews')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_staff_get_the_queue_without_the_charts_orders(self):
        self._prepared()
        self.client.logout()
        self._login(self.team_nurse)
        row = self.client.get('/api/fax/reviews').json()['queue'][0]
        self.assertNotIn('open_orders', row)
        self.client.logout()
        self._login(self.attending)
        row = self.client.get('/api/fax/reviews').json()['queue'][0]
        self.assertIn('open_orders', row)

    def test_changing_the_type_label_keeps_screening(self):
        screening = Label.objects.create(name='screening', is_all=True)
        Label.objects.create(name='Imaging', is_all=True)
        self._prepared()
        self.doc.labels.add(screening)
        self._post('approve', {'next_step': 'nothing_to_tell', 'edits': {'label': 'Imaging'}})
        self.assertEqual(sorted(l.name for l in self.doc.labels.all()), ['Imaging', 'screening'])
        self.assertEqual([c['field'] for c in json.loads(self._review().changes)], ['label'])


# ---------------------------------------------------------------------------
# Check-in iPads (2026-11-17) — apps/mobile_api/check_in.py
# ---------------------------------------------------------------------------

from apps.mobile_api import views as api_views  # noqa: E402

def _jpeg(width=40, height=30, color=(200, 120, 90), orientation=None):
    from PIL import Image
    image = Image.new('RGB', (width, height), color)
    out = io.BytesIO()
    if orientation:
        exif = Image.Exif()
        exif[0x0112] = orientation
        image.save(out, format='JPEG', exif=exif)
    else:
        image.save(out, format='JPEG')
    return out.getvalue()


class _CheckInBase(_RBACTestBase):
    """A paired iPad, a patient with a date of birth, phone and email, and
    the team nurse who sends the forms."""

    DOB = datetime.date(1961, 4, 9)

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.patient.first_name, self.patient.last_name = 'Nora', 'Vance'
        self.patient.email = 'nora@example.com'
        self.patient.save()
        profile = self.patient.profile
        profile.date_of_birth = timezone.make_aware(
            datetime.datetime(1961, 4, 9), timezone.get_default_timezone())
        profile.phone_number = '2315550100'
        profile.save()
        self.kiosk = Client()
        self.device_id, self.token = self._pair('Front desk iPad')

    # -- helpers ---------------------------------------------------------
    def _login(self, user, password='top_secret'):
        self.client.logout()
        self.assertTrue(self.client.login(username=user.username, password=password))

    def _post(self, url, body=None, client=None, **extra):
        return (client or self.client).post(url, data=json.dumps(body or {}),
                                            content_type='application/json', **extra)

    def _pair(self, name):
        self._login(self.team_nurse)
        made = self._post('/api/checkin/devices', {'name': name}).json()
        paired = self._post('/api/checkin/kiosk/pair', {'code': made['pairing_code']}, client=Client())
        self.assertEqual(paired.status_code, 200, paired.content)
        return made['device']['id'], paired.json()['token']

    def _auth(self, token=None):
        return {'HTTP_AUTHORIZATION': 'Bearer %s' % (token or self.token)}

    def _kiosk_get(self, path, token=None):
        return self.kiosk.get(path, **self._auth(token))

    def _kiosk_post(self, path, body=None, token=None):
        return self._post(path, body, client=self.kiosk, **self._auth(token))

    def _send(self, form_key='checkin', device_id=None, sender=None, patient=None):
        self._login(sender or self.team_nurse)
        response = self._post('/api/patient/%d/checkin' % (patient or self.patient).id, {
            'device_id': device_id or self.device_id, 'form_key': form_key,
            'client_uuid': str(__import__('uuid').uuid4())})
        return response

    def _sent_session_id(self, **kwargs):
        response = self._send(**kwargs)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['session']['id']

    def _verify(self, session_id, dob='1961-04-09', token=None):
        return self._kiosk_post('/api/checkin/kiosk/session/%d/verify' % session_id,
                                {'date_of_birth': dob}, token=token)

    def _photo(self, session_id, data=None, token=None):
        return self.kiosk.post('/api/checkin/kiosk/session/%d/photo' % session_id,
                               data={'file': SimpleUploadedFile('p.jpg', data or _jpeg(), content_type='image/jpeg')},
                               **self._auth(token))

    GOOD = {'reason': 'Cough for a week', 'phone': '(231) 555-0199', 'email': 'Nora.V@Example.com',
            'meds_changed': True, 'meds_changes': 'Stopped lisinopril', 'new_allergies': False,
            'allergies_detail': 'should be dropped', 'other': '', 'hospital_er': False}

    def _submit(self, session_id, answers=None, client_uuid='sub-1', token=None):
        return self._kiosk_post('/api/checkin/kiosk/session/%d/submit' % session_id,
                                {'client_uuid': client_uuid, 'answers': self.GOOD if answers is None else answers},
                                token=token)

    def _submitted(self, photo=True):
        sid = self._sent_session_id()
        self.assertEqual(self._verify(sid).status_code, 200)
        if photo:
            self.assertEqual(self._photo(sid).status_code, 200)
        response = self._submit(sid)
        self.assertEqual(response.status_code, 200, response.content)
        return sid

    def _stamp(self, patient=None):
        row = PatientMutationStamp.objects.filter(patient=patient or self.patient).first()
        return row.last_mutation_at if row else None


class CheckInDeviceTests(_CheckInBase):
    """Pairing, and what a device token can and cannot open."""

    def test_only_staff_see_or_add_devices(self):
        for user in (self.patient, self.no_profile):
            self.client.logout()
            self.client.login(username=user.username, password='x' if user is self.patient else 'top_secret')
            self.assertEqual(self.client.get('/api/checkin/devices').status_code, 404)
            self.assertEqual(self._post('/api/checkin/devices', {'name': 'x'}).status_code, 404)

    def test_list_names_the_paired_ipad_and_the_forms(self):
        self._login(self.team_nurse)
        data = self.client.get('/api/checkin/devices').json()
        self.assertTrue(data['enabled'])
        self.assertEqual([(d['name'], d['state']) for d in data['devices']], [('Front desk iPad', 'paired')])
        self.assertEqual([f['key'] for f in data['forms']], ['checkin', 'annual', 'awv', 'physical', 'phq9', 'gad7', 'photo'])

    def test_a_code_works_once_and_a_wrong_or_late_code_does_not(self):
        self._login(self.team_nurse)
        made = self._post('/api/checkin/devices', {'name': 'Room 2'}).json()
        code = made['pairing_code']
        self.assertEqual(len(code), 8)
        self.assertEqual(self._post('/api/checkin/kiosk/pair', {'code': 'ABCDEFGH'}, client=Client()).status_code, 400)
        self.assertEqual(self._post('/api/checkin/kiosk/pair', {'code': code.lower()}, client=Client()).status_code, 200)
        self.assertEqual(self._post('/api/checkin/kiosk/pair', {'code': code}, client=Client()).status_code, 400)
        late = self._post('/api/checkin/devices', {'name': 'Room 3'}).json()
        CheckInDevice.objects.filter(pk=late['device']['id']).update(
            pairing_expires_at=timezone.now() - datetime.timedelta(seconds=1))
        self.assertEqual(self._post('/api/checkin/kiosk/pair', {'code': late['pairing_code']}, client=Client()).status_code, 400)

    def test_only_hashes_are_stored(self):
        device = CheckInDevice.objects.get(pk=self.device_id)
        self.assertNotIn(self.token, device.token_hash)
        self.assertEqual(len(device.token_hash), 64)

    def test_a_device_token_opens_nothing_outside_the_kiosk_routes(self):
        for path in ('/api/patients/', '/api/patient/%d/full' % self.patient.id,
                     '/api/checkin/sessions', '/api/checkin/devices',
                     '/api/media/portrait/%d' % self.patient.id):
            response = self.kiosk.get(path, **self._auth())
            self.assertIn(response.status_code, (302, 401, 403, 404), path)
            self.assertNotIn(b'Vance', response.content, path)

    def test_a_staff_session_is_not_a_device(self):
        self._login(self.team_nurse)
        self.assertEqual(self.client.get('/api/checkin/kiosk/current').status_code, 401)
        self.assertEqual(self.kiosk.get('/api/checkin/kiosk/current').status_code, 401)
        self.assertEqual(self.kiosk.get('/api/checkin/kiosk/current', HTTP_AUTHORIZATION='Bearer nope').status_code, 401)

    def test_removing_an_ipad_kills_its_token_and_cancels_its_form(self):
        sid = self._sent_session_id()
        self._login(self.team_nurse)
        self.assertEqual(self._post('/api/checkin/device/%d/remove' % self.device_id).status_code, 200)
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').status_code, 401)
        self.assertEqual(CheckInSession.objects.get(pk=sid).status, 'cancelled')

    def test_a_new_pairing_code_retires_the_old_token(self):
        self._login(self.team_nurse)
        code = self._post('/api/checkin/device/%d/pairing-code' % self.device_id).json()['pairing_code']
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').status_code, 401)
        token = self._post('/api/checkin/kiosk/pair', {'code': code}, client=Client()).json()['token']
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current', token=token).status_code, 200)


class CheckInSendTests(_CheckInBase):
    """Sending a form to an iPad."""

    def test_the_app_can_send_without_a_csrf_token(self):
        """The app sends no CSRF token and the server's CSRF check is on, so
        the send route must be exempt. Django's test client skips the check;
        this one makes it, as production does. On 2026-12-09 a helper was
        added between the route and its `@csrf_exempt`: every send answered
        403, which the app reads as "You are signed out"."""
        app = Client(enforce_csrf_checks=True)
        self.assertTrue(app.login(username=self.team_nurse.username, password='top_secret'))
        response = app.post('/api/patient/%d/checkin' % self.patient.id,
                            data=json.dumps({'device_id': self.device_id, 'form_key': 'checkin',
                                             'client_uuid': 'app-send-without-csrf'}),
                            content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)

    def test_staff_without_the_chart_and_patients_get_404(self):
        self.assertEqual(self._send(sender=self.stranger_nurse).status_code, 404)
        self.client.logout()
        self.client.login(username='pt_a', password='x')
        response = self._post('/api/patient/%d/checkin' % self.patient.id,
                              {'device_id': self.device_id, 'form_key': 'checkin', 'client_uuid': 'u'})
        self.assertEqual(response.status_code, 404)

    def test_unknown_form_and_unpaired_ipad_are_refused(self):
        self.assertEqual(self._send(form_key='nope').json()['error'], 'unknown_form')
        self._login(self.team_nurse)
        unpaired = self._post('/api/checkin/devices', {'name': 'New'}).json()['device']['id']
        response = self._send(device_id=unpaired)
        self.assertEqual((response.status_code, response.json()['error']), (409, 'device_not_paired'))

    def test_a_new_form_replaces_the_one_open_on_that_ipad(self):
        first = self._sent_session_id()
        second = self._sent_session_id(form_key='photo')
        self.assertEqual(CheckInSession.objects.get(pk=first).status, 'cancelled')
        current = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(current['id'], second)

    def test_a_retried_send_creates_nothing_twice(self):
        self._login(self.team_nurse)
        body = {'device_id': self.device_id, 'form_key': 'checkin', 'client_uuid': 'same'}
        one = self._post('/api/patient/%d/checkin' % self.patient.id, body).json()
        two = self._post('/api/patient/%d/checkin' % self.patient.id, body).json()
        self.assertEqual(one['session']['id'], two['session']['id'])
        self.assertTrue(two['already'])
        self.assertEqual(CheckInSession.objects.count(), 1)

    def test_staff_can_take_it_back(self):
        sid = self._sent_session_id()
        self.assertEqual(self._post('/api/checkin/session/%d/cancel' % sid).json()['session']['status'], 'cancelled')
        self.assertIsNone(self._kiosk_get('/api/checkin/kiosk/current').json()['session'])
        self._login(self.stranger_nurse)
        self.assertEqual(self._post('/api/checkin/session/%d/cancel' % sid).status_code, 404)


class CheckInVerifyTests(_CheckInBase):
    """Nothing about the patient reaches the iPad before they prove who they are."""

    def test_before_the_date_of_birth_the_ipad_knows_only_that_a_form_waits(self):
        self._sent_session_id()
        response = self._kiosk_get('/api/checkin/kiosk/current')
        session = response.json()['session']
        self.assertEqual(session['verify'], 'date_of_birth')
        for key in ('first_name', 'form', 'prefill'):
            self.assertNotIn(key, session)
        for text in (b'Nora', b'Vance', b'nora@example.com', b'555', b'1961'):
            self.assertNotIn(text, response.content)

    def test_the_right_date_opens_the_form_with_phone_and_email_prefilled(self):
        sid = self._sent_session_id()
        session = self._verify(sid).json()['session']
        self.assertEqual(session['first_name'], 'Nora')
        self.assertEqual(session['form']['key'], 'checkin')
        self.assertEqual(session['prefill'], {'phone': '231-555-0100', 'email': 'nora@example.com'})
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').json()['session']['status'], 'verified')

    def test_a_utc_midnight_legacy_date_of_birth_still_matches(self):
        profile = self.patient.profile
        profile.date_of_birth = datetime.datetime(1961, 4, 9, tzinfo=datetime.timezone.utc)
        profile.save()
        self.assertEqual(self._verify(self._sent_session_id()).status_code, 200)

    def test_three_wrong_dates_lock_the_form(self):
        sid = self._sent_session_id()
        self.assertEqual(self._verify(sid, '1961-04-11').json(), {'success': False, 'error': 'no_match', 'attempts_left': 2})
        self._verify(sid, 'not a date')
        locked = self._verify(sid, '1960-01-01')
        self.assertEqual((locked.status_code, locked.json()['error']), (409, 'locked'))
        self.assertEqual(self._verify(sid).status_code, 409)
        self.assertIsNone(self._kiosk_get('/api/checkin/kiosk/current').json()['session'])

    def test_todays_date_costs_no_try(self):
        """Owner 2026-12-01: patients took the screen to be asking for
        today's date. It is answered as a miss but never locks the form."""
        sid = self._sent_session_id()
        today = timezone.localdate().isoformat()
        for _ in range(4):
            self.assertEqual(self._verify(sid, today).json(),
                             {'success': False, 'error': 'no_match', 'attempts_left': 3})
        self.assertEqual(CheckInSession.objects.get(pk=sid).verify_attempts, 0)
        self.assertEqual(self._verify(sid, '1961-04-11').json()['attempts_left'], 2)
        self.assertEqual(self._verify(sid).status_code, 200)

    def test_a_miss_logs_which_part_missed_but_never_the_dates(self):
        sid = self._sent_session_id()
        with self.assertLogs('smallbrain.checkin', level='INFO') as logged:
            self._verify(sid, '1961-04-11')
            self._verify(sid, '1962-04-09')
        rows = [json.loads(line.split(':', 2)[2]) for line in logged.output]
        # (One day off is let in since 2026-12-10: `CheckInBirthDateOneDayOffTests`.)
        self.assertEqual([(r['wrong'], r['one_day_off']) for r in rows], [(['day'], False), (['year'], False)])
        for line in logged.output:
            for text in ('1961', '1962', '04-09', '04-11'):
                self.assertNotIn(text, line)
        with self.assertLogs('smallbrain.checkin', level='INFO') as logged:
            self._verify(sid, timezone.localdate().isoformat())
        row = json.loads(logged.output[0].split(':', 2)[2])
        self.assertEqual((row['today'], row['counted'], row['attempts']), (True, False, 2))

    def test_a_chart_with_no_date_of_birth_asks_for_the_last_name(self):
        profile = self.patient.profile
        profile.date_of_birth = None
        profile.save()
        sid = self._sent_session_id()
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').json()['session']['verify'], 'last_name')
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/verify' % sid, {'last_name': 'vanc'}).status_code, 400)
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/verify' % sid, {'last_name': ' VANCE '}).status_code, 200)

    def test_another_ipad_cannot_touch_this_form(self):
        sid = self._sent_session_id()
        _, other = self._pair('Other iPad')
        self.assertEqual(self._verify(sid, token=other).status_code, 404)

    def test_an_unstarted_form_expires(self):
        sid = self._sent_session_id()
        CheckInSession.objects.filter(pk=sid).update(created_at=timezone.now() - datetime.timedelta(minutes=31))
        self.assertIsNone(self._kiosk_get('/api/checkin/kiosk/current').json()['session'])
        self.assertEqual(CheckInSession.objects.get(pk=sid).status, 'expired')


class CheckInPhotoTests(_CheckInBase):

    def test_the_photo_is_re_encoded_upright_without_metadata(self):
        from PIL import Image
        sid = self._sent_session_id()
        self._verify(sid)
        # Orientation 6 = the camera was turned; the stored photo is upright.
        self.assertEqual(self._photo(sid, _jpeg(40, 30, orientation=6)).status_code, 200)
        session = CheckInSession.objects.get(pk=sid)
        self.assertTrue(session.photo.name.startswith('check_in_photos/'))
        self.assertNotIn('Vance', session.photo.name)
        with session.photo.open('rb') as handle:
            stored = Image.open(io.BytesIO(handle.read()))
            self.assertEqual(stored.size, (30, 40))
            self.assertNotIn(0x0112, stored.getexif())

    def test_not_an_image_and_not_yet_verified_are_refused(self):
        sid = self._sent_session_id()
        self.assertEqual(self._photo(sid).status_code, 409)
        self._verify(sid)
        self.assertEqual(self._photo(sid, b'not a jpeg').json()['error'], 'not_an_image')

    def test_retaking_replaces_the_photo(self):
        sid = self._sent_session_id()
        self._verify(sid)
        self._photo(sid)
        first = CheckInSession.objects.get(pk=sid).photo.name
        self._photo(sid, _jpeg(color=(10, 10, 10)))
        self.assertNotEqual(CheckInSession.objects.get(pk=sid).photo.name, first)


class CheckInSubmitTests(_CheckInBase):

    def test_answers_are_checked_against_the_form(self):
        sid = self._sent_session_id()
        self._verify(sid)
        self.assertEqual(self._submit(sid, {'phone': '555'}).json()['error'], 'bad_value')
        self.assertEqual(self._submit(sid, {'meds_changed': False, 'new_allergies': False}).json(),
                         {'success': False, 'error': 'required', 'field': 'reason'})
        self.assertEqual(self._submit(sid, dict(self.GOOD, ssn='1')).json()['field'], 'ssn')
        self.assertEqual(self._submit(sid, dict(self.GOOD, meds_changed='yes')).json()['error'], 'bad_value')
        self.assertEqual(self._submit(sid, dict(self.GOOD, email='not-an-email')).json()['field'], 'email')

    def test_submitting_files_the_form_to_the_chart_with_its_text(self):
        sid = self._submitted()
        session = CheckInSession.objects.get(pk=sid)
        self.assertEqual(session.status, 'submitted')
        answers = json.loads(session.answers)
        self.assertEqual(answers['phone'], '231-555-0199')
        self.assertEqual(answers['email'], 'nora.v@example.com')
        self.assertNotIn('allergies_detail', answers)  # hidden: no new allergies
        self.assertNotIn('other', answers)
        doc = session.document
        self.assertEqual(doc.patient_id, self.patient.id)
        self.assertEqual(doc.author_id, self.team_nurse.id)
        self.assertTrue(doc.document_name.startswith('Check-in form '))
        self.assertIn('Cough for a week', doc.extracted_text)
        self.assertIn('Stopped lisinopril', doc.extracted_text)
        with doc.document.open('rb') as handle:
            pdf = handle.read()
        self.assertTrue(pdf.startswith(b'%PDF-1.4'))
        self.assertIn(b'(Cough for a week) Tj', pdf)
        self.assertIn(b'/DCTDecode', pdf)  # the photo is on the page
        self.assertTrue(ProblemActivity.objects.filter(activity__startswith='Added document: Check-in form').exists())
        # The photo and the new phone are NOT on the chart yet.
        profile = UserProfile.objects.get(user=self.patient)
        self.assertEqual(profile.phone_number, '2315550100')
        self.assertIsNone(api_views.portrait_version(profile))

    def test_a_retried_submit_files_nothing_twice(self):
        sid = self._submitted(photo=False)
        again = self._submit(sid)
        self.assertEqual(again.json(), {'success': True, 'already': True})
        self.assertEqual(Document.objects.filter(patient=self.patient).count(), 1)
        self.assertEqual(self._submit(sid, client_uuid='other').status_code, 409)

    def test_the_photo_form_needs_a_photo_and_files_no_document(self):
        sid = self._sent_session_id(form_key='photo')
        self._verify(sid)
        self.assertEqual(self._submit(sid, {}).json()['error'], 'photo_required')
        self._photo(sid)
        self.assertEqual(self._submit(sid, {}).status_code, 200)
        self.assertIsNone(CheckInSession.objects.get(pk=sid).document)
        self.assertFalse(Document.objects.filter(patient=self.patient).exists())

    def test_walking_away_abandons_and_files_nothing(self):
        sid = self._sent_session_id()
        self._verify(sid)
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid).json()['status'], 'abandoned')
        self.assertEqual(self._submit(sid).status_code, 409)
        self.assertFalse(Document.objects.filter(patient=self.patient).exists())


class CheckInReviewTests(_CheckInBase):

    def test_the_list_shows_open_forms_and_check_ins_to_review_for_charts_the_caller_can_open(self):
        open_sid = self._sent_session_id(device_id=self._pair('Second')[0])
        review_sid = self._submitted()
        self._login(self.team_nurse)
        data = self.client.get('/api/checkin/sessions').json()
        self.assertEqual([s['id'] for s in data['open']], [open_sid])
        review = data['to_review'][0]
        self.assertEqual(review['id'], review_sid)
        self.assertTrue(review['has_photo'])
        self.assertIn({'question': 'What brings you in today?', 'answer': 'Cough for a week'}, review['answers'])
        self.assertEqual(review['proposed'], [
            {'field': 'phone', 'current': '2315550100', 'new': '231-555-0199'},
            {'field': 'email', 'current': 'nora@example.com', 'new': 'nora.v@example.com'}])
        self._login(self.stranger_nurse)
        data = self.client.get('/api/checkin/sessions').json()
        self.assertEqual((data['open'], data['to_review']), ([], []))
        self.assertEqual(self.client.get('/api/checkin/session/%d/photo' % review_sid).status_code, 404)

    def test_applying_puts_the_photo_and_contact_details_on_the_chart_once(self):
        sid = self._submitted()
        self._login(self.team_nurse)
        self.assertEqual(self.client.get('/api/checkin/session/%d/photo' % sid).status_code, 200)
        response = self._post('/api/checkin/session/%d/apply' % sid, {'photo': True, 'phone': True, 'email': False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['session']['applied'], ['photo', 'phone'])
        profile = UserProfile.objects.get(user=self.patient)
        self.assertEqual(profile.phone_number, '231-555-0199')
        self.assertEqual(User.objects.get(pk=self.patient.id).email, 'nora@example.com')
        version = api_views.portrait_version(profile)
        self.assertIsNotNone(version)
        self.assertEqual(response.json()['portrait_version'], version)
        self.assertIn('portrait-', profile.portrait_image.name)
        self.assertEqual(self._post('/api/checkin/session/%d/apply' % sid, {'photo': True}).json()['error'], 'already_reviewed')
        # The chart photo is served to people who can open the chart, and its
        # version reaches the patient list.
        self.assertEqual(self.client.get('/api/media/portrait/%d' % self.patient.id).status_code, 200)
        patients = self.client.get('/api/patients/').json()['patients']
        self.assertEqual([p['portrait_version'] for p in patients if p['id'] == self.patient.id], [version])
        self._login(self.stranger_nurse)
        self.assertEqual(self.client.get('/api/media/portrait/%d' % self.patient.id).status_code, 404)

    def test_two_photos_never_share_a_storage_name(self):
        first = self._submitted()
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/apply' % first, {'photo': True})
        name_one = UserProfile.objects.get(user=self.patient).portrait_image.name
        second = self._sent_session_id()
        self._verify(second)
        self._photo(second, _jpeg(color=(1, 2, 3)))
        self._submit(second, client_uuid='sub-2')
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/apply' % second, {'photo': True})
        self.assertNotEqual(UserProfile.objects.get(user=self.patient).portrait_image.name, name_one)

    def test_applying_a_second_photo_keeps_the_first(self):
        first = self._submitted()
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/apply' % first, {'photo': True})
        name_one = UserProfile.objects.get(user=self.patient).portrait_image.name
        self.assertFalse(PortraitHistory.objects.exists())
        second = self._sent_session_id()
        self._verify(second)
        self._photo(second, _jpeg(color=(1, 2, 3)))
        self._submit(second, client_uuid='sub-2')
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/apply' % second, {'photo': True})
        row = PortraitHistory.objects.get()
        self.assertEqual((row.user, row.original_name, row.replaced_by, row.source),
                         (self.patient, name_one, self.team_nurse, 'check_in'))
        with row.image.open('rb') as kept:
            with CheckInSession.objects.get(pk=first).photo.open('rb') as taken:
                self.assertEqual(kept.read(), taken.read())

    def test_reviewing_without_applying_changes_nothing_but_the_status(self):
        sid = self._submitted()
        self._login(self.team_nurse)
        response = self._post('/api/checkin/session/%d/apply' % sid, {})
        self.assertEqual(response.json()['session']['status'], 'reviewed')
        self.assertIsNone(api_views.portrait_version(UserProfile.objects.get(user=self.patient)))
        recent = self.client.get('/api/checkin/sessions').json()['recent']
        self.assertEqual([s['id'] for s in recent], [sid])

    def test_a_stranger_cannot_apply(self):
        sid = self._submitted()
        self._login(self.stranger_doc)
        self.assertEqual(self._post('/api/checkin/session/%d/apply' % sid, {'photo': True}).status_code, 404)


class CheckInAnnualFormTests(_CheckInBase):
    """The yearly PCMH form: the partnership box, the social-needs screen and
    the follow-up flags (BCBSM PCMH 1.x, 2.20, 2.21, 4.x, 10.5, 11.7)."""

    ANSWERS = {'partnership': True, 'language': 'Spanish', 'interpreter': True,
               'forms_help': 'Very sure', 'support': False, 'housing': 'I have a steady place to live',
               'food_worry': True, 'transportation': False,
               'want_help': ['Transportation', 'Food'], 'advance_directive': 'Yes',
               'advance_directive_copy': False, 'health_goal': 'Walk more'}

    def _open(self):
        sid = self._sent_session_id(form_key='annual')
        self._verify(sid)
        return sid

    def test_the_partnership_box_must_be_ticked(self):
        sid = self._open()
        self.assertEqual(self._submit(sid, {'partnership': False}).json(),
                         {'success': False, 'error': 'required', 'field': 'partnership'})
        self.assertEqual(self._submit(sid, {'partnership': 'yes'}).json()['error'], 'bad_value')
        self.assertEqual(self._submit(sid, {'partnership': True, 'language': 'Klingon'}).json()['field'], 'language')
        self.assertEqual(self._submit(sid, {'partnership': True}).status_code, 200)

    def test_needs_are_flagged_for_the_care_team_and_lead_the_document(self):
        sid = self._open()
        self.assertEqual(self._submit(sid, self.ANSWERS).status_code, 200, )
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions').json()['to_review'][0]
        self.assertEqual(review['flags'], [
            'Wants an interpreter', 'No one to help when sick', 'Food',
            'Asked for help with: Food, Transportation',
            'Has an advance directive we may not have a copy of'])
        doc = CheckInSession.objects.get(pk=sid).document
        self.assertTrue(doc.document_name.startswith('Yearly update form '))
        text = doc.extracted_text
        self.assertLess(text.index('For the care team to follow up'), text.index('How sure are you'))
        self.assertIn('I have read how we work together.\nYes', text)

    def test_the_mac_learns_when_each_form_was_last_done(self):
        self._login(self.team_nurse)
        self.assertEqual(self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['last_completed'], {})
        sid = self._open()
        self._submit(sid, {'partnership': True})
        self._login(self.team_nurse)
        last = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['last_completed']
        self.assertEqual(list(last), ['annual'])
        self.assertNotIn('last_completed', self.client.get('/api/checkin/sessions').json())


class CheckInScreeningTests(_CheckInBase):
    """PHQ-9 and GAD-7: scored on the server, a self-harm answer marked
    urgent, nothing scored when an item is missing."""

    def _answers(self, prefix, count, value, **extra):
        answers = {'%s_%d' % (prefix, i): value for i in range(1, count + 1)}
        answers.update(extra)
        return answers

    def _review(self, form_key, answers):
        sid = self._sent_session_id(form_key=form_key)
        self._verify(sid)
        response = self._submit(sid, answers)
        self.assertEqual(response.status_code, 200, response.content)
        self._login(self.team_nurse)
        return sid, self.client.get('/api/checkin/sessions').json()['to_review'][0]

    def test_every_item_is_required_and_answers_are_the_standard_wording(self):
        sid = self._sent_session_id(form_key='phq9')
        self._verify(sid)
        answers = self._answers('phq9', 9, 'Several days')
        del answers['phq9_5']
        self.assertEqual(self._submit(sid, answers).json()['field'], 'phq9_5')
        self.assertEqual(self._submit(sid, dict(answers, phq9_5='Sometimes')).json()['error'], 'bad_value')

    def test_phq9_is_scored_and_banded(self):
        answers = self._answers('phq9', 9, 'More than half the days', phq9_9='Not at all',
                                phq9_difficulty='Very difficult')
        sid, review = self._review('phq9', answers)
        self.assertEqual([{k: x[k] for k in ('name', 'total', 'band')} for x in review['scores']],
                         [{'name': 'PHQ-2', 'total': 4, 'band': 'positive'},
                                            {'name': 'PHQ-9', 'total': 16, 'band': 'moderately severe'}])
        self.assertEqual(review['urgent'], [])
        self.assertIn('PHQ-9 depression score 16 (moderately severe)', review['flags'])
        self.assertIn('PHQ-2 positive 4 (positive)', review['flags'])
        text = CheckInSession.objects.get(pk=sid).document.extracted_text
        self.assertIn('PHQ-9: 16 (moderately severe)', text)

    def test_any_yes_to_item_nine_is_urgent_and_heads_the_document(self):
        answers = self._answers('phq9', 9, 'Not at all', phq9_9='Several days')
        sid, review = self._review('phq9', answers)
        self.assertEqual(len(review['urgent']), 1)
        self.assertIn('speak with the patient before they leave', review['urgent'][0])
        text = CheckInSession.objects.get(pk=sid).document.extracted_text
        self.assertLess(text.index('URGENT'), text.index('Scores'))

    def test_gad7_is_scored(self):
        _, review = self._review('gad7', self._answers('gad7', 7, 'Nearly every day'))
        self.assertEqual([{k: x[k] for k in ('name', 'total', 'band')} for x in review['scores']],
                         [{'name': 'GAD-7', 'total': 21, 'band': 'severe'}])
        self.assertIn('GAD-7 anxiety score 21 (severe)', review['flags'])


class CheckInStampTests(_CheckInBase):
    """Submitting (a document reaches the chart) and applying (the profile
    changes) move the chart's stamp; the session routes carry no patient id."""

    def test_submit_and_apply_stamp_the_chart(self):
        sid = self._sent_session_id()
        self._verify(sid)
        self._photo(sid)
        before = self._stamp()
        self._submit(sid)
        after_submit = self._stamp()
        self.assertIsNotNone(after_submit)
        self.assertTrue(before is None or after_submit > before)
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/apply' % sid, {'photo': True})
        self.assertGreater(self._stamp(), after_submit)

    def test_sending_and_verifying_do_not(self):
        sid = self._sent_session_id()
        self._verify(sid)
        self.assertIsNone(self._stamp())


class CheckInUnfinishedTests(_CheckInBase):
    """POST /api/checkin/session/<id>/file-unfinished (2026-12-04): staff
    file what the patient answered on a form that stopped, as an unfinished
    form. Only a document; a partly answered questionnaire has no score."""

    PARTIAL = {'phq9_1': 'Several days', 'phq9_2': 'Not at all', 'phq9_3': 'Several days',
               'phq9_4': 'Not at all', 'phq9_9': 'Several days'}

    def _stopped_phq9(self, answers=None):
        sid = self._sent_session_id(form_key='phq9')
        self.assertEqual(self._verify(sid).status_code, 200)
        draft = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid,
                                 {'answers': self.PARTIAL if answers is None else answers})
        self.assertEqual(draft.status_code, 200, draft.content)
        self._login(self.team_nurse)
        self.assertEqual(self._post('/api/checkin/session/%d/cancel' % sid).status_code, 200)
        return sid

    def _file(self, sid):
        return self._post('/api/checkin/session/%d/file-unfinished' % sid)

    def test_a_taken_back_phq9_files_its_answers_without_a_total(self):
        sid = self._stopped_phq9()
        before = self._stamp()
        response = self._file(sid)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()['already'])
        session = CheckInSession.objects.get(pk=sid)
        self.assertEqual(session.status, 'cancelled')
        doc = session.document
        self.assertEqual(doc.patient, self.patient)
        self.assertIn('(unfinished: 5 of 10 questions)', doc.document_name)
        text = doc.extracted_text
        self.assertIn('NOT FINISHED: taken back by staff', text)
        self.assertIn('Filed as unfinished by', text)
        self.assertIn('PHQ-2: 1', text)          # its two questions were answered
        self.assertNotIn('PHQ-9:', text)         # a partly answered questionnaire has no total
        self.assertIn('URGENT', text)
        self.assertFalse(session.results.exists())
        self.assertNotEqual(self._stamp(), before)
        self.assertFalse(response.json()['session']['unfinished_fileable'])
        # A second press files nothing more.
        again = self._file(sid)
        self.assertTrue(again.json()['already'])
        self.assertEqual(Document.objects.filter(patient=self.patient).count(), 1)

    def test_only_a_stopped_form_with_answers(self):
        sid = self._sent_session_id(form_key='phq9')
        self._login(self.team_nurse)
        open_one = self._file(sid)
        self.assertEqual((open_one.status_code, open_one.json()['error']), (409, 'not_stopped'))
        self._post('/api/checkin/session/%d/cancel' % sid)
        empty = self._file(sid)
        self.assertEqual((empty.status_code, empty.json()['error']), (409, 'nothing_answered'))
        self.assertFalse(Document.objects.filter(patient=self.patient).exists())

    def test_a_stopped_form_says_how_much_it_holds(self):
        sid = self._stopped_phq9()
        rows = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()
        found = [r for key in ('recent', 'open', 'to_review') for r in rows.get(key, []) if r['id'] == sid]
        self.assertEqual(len(found), 1, rows)
        self.assertEqual(found[0]['answered_count'], 5)
        self.assertTrue(found[0]['unfinished_fileable'])

    def test_another_chart_is_refused(self):
        sid = self._stopped_phq9()
        self._login(self.stranger_doc)
        self.assertEqual(self._file(sid).status_code, 404)
        self.assertIsNone(CheckInSession.objects.get(pk=sid).document)


class CheckInSwitchTests(_CheckInBase):

    def test_switched_off_everything_answers_503_and_the_lists_say_so(self):
        sid = self._sent_session_id()
        with override_settings(CHECK_IN_ENABLED=False):
            self._login(self.team_nurse)
            self.assertFalse(self.client.get('/api/checkin/devices').json()['enabled'])
            self.assertFalse(self.client.get('/api/checkin/sessions').json()['enabled'])
            self.assertEqual(self._send().status_code, 503)
            self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').status_code, 503)
            self.assertEqual(self._verify(sid).status_code, 503)


class CheckInFormQuestionsTests(_CheckInBase):
    """GET /api/checkin/form-questions: every check-in form's questions in
    words, for the Mac's Help window (2026-12-05, `emr.check_in_form_help`)."""

    URL = '/api/checkin/form-questions'

    def _forms(self, user=None):
        self._login(user or self.team_nurse)
        response = self.client.get(self.URL)
        self.assertEqual(response.status_code, 200, response.content)
        return {f['key']: f for f in response.json()['forms']}

    def test_only_staff_may_read_it(self):
        for user in (self.patient, self.no_profile):
            self.client.logout()
            self.client.login(username=user.username, password='x' if user is self.patient else 'top_secret')
            self.assertEqual(self.client.get(self.URL).status_code, 404)
        self._login(self.team_nurse)
        self.assertEqual(self._post(self.URL, {}).status_code, 405)

    def test_switched_off_it_says_so(self):
        with override_settings(CHECK_IN_ENABLED=False):
            self._login(self.team_nurse)
            data = self.client.get(self.URL).json()
        self.assertEqual((data['enabled'], data['forms']), (False, []))

    def test_every_form_and_every_question_is_listed_in_order(self):
        listed = self._forms()
        self.assertEqual(list(listed), [k for k in form_defs.FORM_ORDER if k in form_defs.FORMS])
        for key, definition in form_defs.FORMS.items():
            questions = [q for s in listed[key]['sections'] for q in s['questions']]
            self.assertEqual([q['key'] for q in questions], [f['key'] for f in form_defs.fields(definition)], key)
            self.assertEqual([q['number'] for q in questions], list(range(1, len(questions) + 1)), key)
            self.assertEqual(listed[key]['question_count'], len(questions))
            self.assertEqual([s['title'] for s in listed[key]['sections']],
                             [form_defs.personalize(definition, form_words.help_facts(definition))['pages'][i]['title']
                              for i in range(len(definition['pages']))], key)
            for question in questions:
                self.assertTrue(question['label'].strip(), (key, question['key']))
                self.assertTrue(question['answer'].strip(), (key, question['key']))

    def test_switched_off_forms_are_listed_as_not_offered(self):
        with override_settings(REGISTRATION_FORMS_ENABLED=False):
            listed = self._forms()
        self.assertTrue(listed['checkin']['offered'])
        self.assertFalse(listed['registration']['offered'])
        with override_settings(REGISTRATION_FORMS_ENABLED=True, TEEN_PRIVATE_FORM_ENABLED=False):
            listed = self._forms()
        self.assertTrue(listed['registration']['offered'])
        self.assertFalse(listed['teen_private']['offered'])

    def test_no_patient_data_and_no_placeholder_is_left(self):
        text = json.dumps(self._forms())
        for name in ('Nora', 'Vance', '2315550100', 'nora@example.com'):
            self.assertNotIn(name, text)
        self.assertIsNone(re.search(r'\{[a-z_0-9]+\}', text), re.search(r'.{40}\{[a-z_0-9]+\}.{20}', text))
        self.assertIn('[first name]', text)

    def test_the_practice_details_are_filled_in(self):
        with override_settings(PRACTICE_INFO={'practice_name': 'Lakeshore Family Medicine'}):
            listed = self._forms()
        self.assertEqual(listed['registration']['intro'],
                         'Welcome to Lakeshore Family Medicine. These forms take about five minutes.')
        # An empty detail is a stand-in, never a blank.
        self.assertIn('[office phone]', json.dumps(listed['registration']))

    def test_how_each_question_is_described(self):
        listed = self._forms()
        by_key = {q['key']: q for f in listed.values() for s in f['sections'] for q in s['questions']
                  if f['key'] in ('checkin', 'awv', 'coverage')}
        self.assertEqual(by_key['meds_changes']['condition'],
                         '“Have any of your medicines changed since your last visit?” is answered Yes')
        self.assertEqual(by_key['meds_changed']['answer'], 'Yes or No')
        self.assertTrue(by_key['reason']['required'])
        self.assertEqual(by_key['phone']['notes'],
                         ["The chart's phone number is filled in for the patient to confirm or change."])
        item9 = by_key['phq9_9']
        self.assertEqual(item9['condition'], 'the PHQ-2 total is 3 or more')
        self.assertIn('Someone must act before the patient leaves', item9['urgent'])
        self.assertIn('the answer is “Several days”', item9['urgent'])
        self.assertEqual(by_key['drug_use']['answer'], 'A number from 0 to 365 (times)')
        self.assertEqual(by_key['drug_use']['flags'][0][-len('the answer is 1 or more.'):], 'the answer is 1 or more.')
        self.assertEqual(by_key['pack_years']['condition'].split(' and ')[0], 'the patient is 50 to 80')
        # A rule that mixes "and" with "or" is bracketed.
        card = next(s for s in listed['coverage']['sections'] if s['title'] == 'Your insurance card')
        self.assertIn('or (insurance is on file and “Any changes to your insurance since your last visit?” '
                      'is answered No and ', card['condition'])
        # A question on a topic shown only for diabetes doesn't repeat it.
        eyes = next(s for s in listed['awv']['sections'] if s['title'] == 'Your eyes')
        self.assertIn('diabetes', eyes['condition'])
        self.assertNotIn('diabetes', eyes['questions'][1]['condition'])
        self.assertIn('Mini-Cog', next(s for s in listed['awv']['sections'] if s['title'] == 'Memory')['condition'])
        self.assertEqual(listed['awv']['who'], 'Patients on Medicare')
        self.assertEqual(listed['physical']['who'], 'Patients 18 and over who aren’t on Medicare')
        self.assertIn('after the “Your medicines” topic', listed['awv']['photo']['detail'])
        self.assertTrue(listed['photo']['photo']['required'])
        phq = {s['name']: s['detail'] for s in listed['awv']['scores']}
        self.assertIn('flagged at 10 or more', phq['PHQ-9'])
        consent = next(q for s in listed['registration']['sections'] for q in s['questions']
                       if q['key'] == 'care_consent')
        self.assertTrue(consent['full_text'])
        self.assertIn("I'd like to talk to staff first", consent['answer'])


class CheckInFormHelpCoverageTests(TestCase):
    """Every form can be put into words (`emr.check_in_form_help`). A form
    that starts using a new field type, rule, `ctx.*` key, placeholder,
    prefill kind, format or attribute fails here until the Help has words
    for it, so the Help window never quietly drops or mangles a question."""

    def test_every_form_is_fully_described(self):
        problems = [p for key in form_defs.FORM_ORDER if key in form_defs.FORMS
                    for p in form_words.undescribed(form_defs.FORMS[key])]
        self.assertEqual(problems, [], 'Give these words in apps/emr/check_in_form_help.py '
                                       '(or list them as not shown there, with a reason): %s' % problems)

    def test_every_field_type_and_practice_detail_has_words(self):
        self.assertEqual(set(form_words.ANSWER_WORDS), set(form_defs.FIELD_TYPES))
        self.assertEqual(set(form_words.PRACTICE_STAND_INS), set(emr_registration.PRACTICE_DEFAULTS))

    def test_the_check_catches_what_has_no_words(self):
        form = copy_module.deepcopy(form_defs.FORMS['checkin'])
        form['brand_new_setting'] = True
        page = form['pages'][0]
        page['fields'].append({'key': 'x1', 'type': 'slider', 'required': False, 'label': 'Hi {nickname}',
                               'show_if': {'key': 'ctx.weather', 'equals': True}, 'prefill': 'shoe_size',
                               'tooltip': 'new'})
        page['fields'].append({'key': 'x2', 'type': 'text', 'required': False, 'label': 'x',
                               'show_if': {'key': 'x1', 'matches': 'a.*'}, 'format': 'postcode'})
        problems = ' | '.join(form_words.undescribed(form))
        for expected in ("form attribute 'brand_new_setting'", "field type 'slider'", "placeholder {nickname}",
                         "context 'weather'", "prefill 'shoe_size'", "field attribute 'tooltip'",
                         "format 'postcode'", "'matches'"):
            self.assertIn(expected, problems)


class CheckInFormEngineTests(TestCase):
    """The form definitions and the rules the iPad and the server share
    (2026-11-26): which questions show, how answers are cleaned and scored,
    and the coded results a form yields."""

    def _forms(self):
        from emr import check_in_forms
        return check_in_forms

    def test_every_form_is_well_formed(self):
        forms = self._forms()
        for key in forms.FORM_ORDER:
            self.assertEqual(forms.validate_form(forms.form(key)), [], key)

    def test_the_language_questions_come_first(self):
        """Owner 2026-11-28: the language question earlier in the
        questionnaire — first in the yearly update, right after "Who is
        answering" in the wellness form, with its interpreter question."""
        forms = self._forms()
        annual = [f['key'] for f in forms.fields(forms.form('annual'))]
        self.assertEqual(annual[:3], ['language', 'language_other', 'interpreter'])
        awv = [f['key'] for f in forms.fields(forms.form('awv'))]
        self.assertEqual(awv[:5], ['respondent', 'respondent_name', 'language', 'language_other', 'interpreter'])
        self.assertTrue(forms.form('awv')['pages'][2]['intro'].startswith(forms._PARTNERSHIP[:40]))

    def test_what_matters_comes_early_in_both_wellness_forms(self):
        """Owner 2026-12-01: on the Medicare form the values questions sat
        at the end, and the first patients left them blank. They now come
        right after how we work together, as on the Yearly physical."""
        forms = self._forms()
        for key in ('awv', 'physical'):
            pages = forms.form(key)['pages']
            titles = [p['title'] for p in pages]
            at = titles.index('What matters to you')
            self.assertEqual(titles[at - 1], 'How we work together', key)
            self.assertEqual([f['key'] for f in pages[at]['fields']], ['what_matters', 'matters_most'], key)
            planning = [f['key'] for f in pages[titles.index('Planning ahead')]['fields']]
            self.assertNotIn('what_matters', planning, key)
            self.assertIn('health_goal', planning, key)
        self.assertEqual([p['title'] for p in forms.form('awv')['pages']][:5],
                         ['Who is answering', 'Your language', 'How we work together', 'What matters to you',
                          'Your health'])

    def test_a_rule_naming_a_later_question_is_refused(self):
        forms = self._forms()
        bad = {'pages': [{'title': 'x', 'fields': [
            {'key': 'a', 'type': 'yesno', 'label': 'A', 'show_if': {'key': 'b', 'equals': True}},
            {'key': 'b', 'type': 'yesno', 'label': 'B'}]}]}
        self.assertTrue(forms.validate_form(bad))

    def test_every_annual_question_is_carried_unchanged(self):
        """The AWV counts as the PCMH yearly update (owner, 2026-11-25), so
        every yearly-update question is in it, same key and wording."""
        forms = self._forms()
        display_only = {'show_if', 'patient_only', 'flag_if_hidden', 'flag_if_hidden_label', 'code'}
        awv = {f['key']: f for f in forms.fields(forms.form('awv'))}
        for field in forms.fields(forms.form('annual')):
            self.assertIn(field['key'], awv)
            carried = {k: v for k, v in awv[field['key']].items() if k not in display_only}
            original = {k: v for k, v in field.items() if k not in display_only}
            self.assertEqual(carried, original, field['key'])

    def test_rules(self):
        forms = self._forms()
        holds = forms.rule_holds
        self.assertTrue(holds({'key': 'a', 'not_equals': 'x'}, {'a': 'y'}))
        self.assertFalse(holds({'key': 'a', 'not_equals': 'x'}, {}))
        self.assertTrue(holds({'key': 'a', 'any_of': ['p', 'q']}, {'a': ['z', 'q']}))
        self.assertTrue(holds({'key': 'n', 'at_least': 1}, {'n': 2}))
        self.assertFalse(holds({'key': 'n', 'at_least': 1}, {'n': True}))
        self.assertTrue(holds({'key': 'ctx.minicog', 'equals': True}, {}, {'minicog': True}))
        self.assertTrue(holds({'all': [{'key': 'a', 'equals': 1}, {'not': {'key': 'b', 'equals': 2}}]}, {'a': 1, 'b': 3}))

    def test_the_rest_of_the_phq9_shows_only_after_a_positive_phq2(self):
        forms = self._forms()
        awv = forms.form('awv')
        shown, _ = forms.visible(awv, {'phq9_1': 'Several days', 'phq9_2': 'Several days'})
        self.assertNotIn('phq9_3', shown)
        shown, _ = forms.visible(awv, {'phq9_1': 'More than half the days', 'phq9_2': 'Several days'})
        self.assertIn('phq9_9', shown)

    def test_someone_else_answering_skips_the_patient_only_questions(self):
        forms = self._forms()
        awv = forms.form('awv')
        ctx = {'minicog': True}
        shown, _ = forms.visible(awv, {'respondent': 'A family member'}, ctx)
        self.assertNotIn('safety', shown)
        self.assertNotIn('minicog_clock', shown)
        self.assertIn('informant_memory', shown)
        shown, _ = forms.visible(awv, {'respondent': 'Me, the patient'}, ctx)
        self.assertIn('safety', shown)
        self.assertIn('minicog_clock', shown)
        self.assertNotIn('informant_memory', shown)

    def test_a_helper_present_hides_the_safety_questions_and_asks_the_nurse(self):
        forms = self._forms()
        awv = forms.form('awv')
        answers = {'respondent': 'Me, the patient', 'home_helper': True}
        shown, _ = forms.visible(awv, answers)
        self.assertNotIn('safety', shown)
        self.assertNotIn('elder_harm', shown)
        self.assertIn('Ask about safety at home privately (someone was helping answer)', forms.flags(awv, answers))

    def test_the_memory_topic_is_off_unless_switched_on(self):
        forms = self._forms()
        shown, _ = forms.visible(forms.form('awv'), {'respondent': 'Me, the patient'}, {'minicog': False})
        self.assertNotIn('minicog_recall', shown)

    def test_audit_c_counts_never_as_zero_and_uses_the_threshold_for_sex(self):
        forms = self._forms()
        awv = forms.form('awv')
        never = {k: v for k, v in forms.scores(awv, {'auditc_1': 'Never'})[0].items()}
        self.assertEqual((never['key'], never['total'], never['flagged']), ('auditc', 0, False))
        three = {'auditc_1': '2-3 times a week', 'auditc_2': '1 or 2', 'auditc_3': 'Never'}
        women = [x for x in forms.scores(awv, three, {'sex': 'female'}) if x['key'] == 'auditc'][0]
        men = [x for x in forms.scores(awv, three, {'sex': 'male'}) if x['key'] == 'auditc'][0]
        self.assertTrue(women['flagged'])
        self.assertFalse(men['flagged'])

    def test_results_carry_the_depression_screen_as_cms2_counts_it(self):
        forms = self._forms()
        awv = forms.form('awv')
        rows = {r['key']: r for r in forms.results(awv, {'phq9_1': 'Not at all', 'phq9_2': 'Several days'})}
        self.assertEqual((rows['phq2']['code'], rows['phq2']['value']), ('55758-7', '1'))
        screen = rows['depression_screen']
        self.assertEqual((screen['code'], screen['value'], screen['value_code']),
                         ('73832-8', 'negative', '428171000124102'))
        positive = {r['key']: r for r in forms.results(forms.form('phq9'), {
            'phq9_%d' % i: 'More than half the days' for i in range(1, 10)})}
        self.assertEqual((positive['phq9']['value'], positive['depression_screen']['value_code']),
                         ('18', '428181000124104'))

    def test_new_answer_types_are_checked(self):
        forms = self._forms()
        awv = forms.form('awv')
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(awv, {'exercise_days': 8}, partial=True)
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(awv, {'exercise_days': 2.5}, partial=True)
        with self.assertRaises(forms.AnswerError):
            matters = [f for f in forms.fields(awv) if f['key'] == 'matters_most'][0]
            forms.clean_answers(awv, {'matters_most': matters['options'][:4]}, partial=True)
        prefill = {'meds': [{'id': '7', 'name': 'Atorvastatin', 'dose': '20 mg'}]}
        ctx = {'has_meds_list': True}
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(awv, {'med_review': {'items': [{'id': '8', 'status': 'taking'}]}}, ctx, prefill,
                                partial=True)
        kept = forms.clean_answers(awv, {'med_review': {'items': [{'id': '7', 'status': 'stopped', 'note': 'ached'}],
                                                        'added': [{'name': 'Fish oil'}]}}, ctx, prefill, partial=True)
        field = [f for f in forms.fields(awv) if f['key'] == 'med_review'][0]
        self.assertEqual(forms.answer_text(field, kept['med_review'], prefill),
                         'Atorvastatin 20 mg — Stopped (ached)\nNot on our list: Fish oil')

    def test_recalled_words_allow_plurals_and_one_slip(self):
        forms = self._forms()
        words = forms.MINICOG_WORD_LISTS[1]
        self.assertEqual(forms.recalled_words('Bananas, a sunrse and... a table', words), ['banana', 'sunrise'])
        self.assertEqual(forms.recalled_words('', words), [])


class _HandOffBase(_CheckInBase):

    def setUp(self):
        super().setUp()
        # 93: the wellness forms put the photo midway (2026-11-30).
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=93)

    def _send_many(self, keys, client_uuid='hand-off-1', **extra):
        self._login(extra.pop('sender', self.team_nurse))
        body = {'device_id': self.device_id, 'form_keys': keys, 'client_uuid': client_uuid}
        body.update(extra)
        return self._post('/api/patient/%d/checkin' % self.patient.id, body)

    def _sent_ids(self, keys, **extra):
        response = self._send_many(keys, **extra)
        self.assertEqual(response.status_code, 200, response.content)
        return [x['id'] for x in response.json()['sessions']]


class CheckInHandOffTests(_HandOffBase):
    """Several forms handed over at once (owner, 2026-11-25)."""

    def test_forms_open_in_the_servers_order_after_one_date_of_birth(self):
        ids = self._sent_ids(['gad7', 'checkin'])
        self.assertEqual(list(CheckInSession.objects.filter(pk__in=ids).order_by('id')
                              .values_list('form_key', flat=True)), ['checkin', 'gad7'])
        current = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(current['id'], ids[0])
        opened = self._verify(ids[0]).json()['session']
        self.assertEqual(opened['batch'], {'index': 1, 'count': 2, 'next_title': 'Anxiety screening (GAD-7)',
                                           'next_minutes': None})
        self.assertEqual(self._submit(ids[0]).status_code, 200)
        second = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual((second['id'], second['status']), (ids[1], 'verified'))
        self.assertEqual(second['form']['key'], 'gad7')
        self.assertEqual(second['batch']['index'], 2)

    def test_a_queued_form_cannot_be_verified_and_does_not_expire_while_it_waits(self):
        ids = self._sent_ids(['checkin', 'gad7'])
        self.assertEqual(self._verify(ids[1]).status_code, 409)
        self._verify(ids[0])
        CheckInSession.objects.filter(pk__in=ids).update(created_at=timezone.now() - datetime.timedelta(minutes=45))
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').json()['session']['id'], ids[0])
        self.assertEqual(CheckInSession.objects.get(pk=ids[1]).status, 'waiting')
        self._submit(ids[0])
        self.assertEqual(CheckInSession.objects.get(pk=ids[1]).status, 'verified')

    def test_locking_abandoning_or_taking_back_ends_the_rest(self):
        ids = self._sent_ids(['checkin', 'gad7'])
        for _ in range(3):
            self._verify(ids[0], '1900-01-01')
        self.assertEqual(CheckInSession.objects.get(pk=ids[1]).status, 'locked')
        ids = self._sent_ids(['checkin', 'gad7'], client_uuid='hand-off-2')
        self._verify(ids[0])
        self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % ids[0])
        self.assertEqual(CheckInSession.objects.get(pk=ids[1]).status, 'abandoned')
        ids = self._sent_ids(['checkin', 'gad7'], client_uuid='hand-off-3')
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/cancel' % ids[0])
        self.assertEqual(CheckInSession.objects.get(pk=ids[1]).status, 'cancelled')

    def test_a_stopped_hand_off_keeps_what_was_filed(self):
        ids = self._sent_ids(['checkin', 'gad7'])
        self._verify(ids[0])
        self._submit(ids[0])
        self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % ids[1])
        first = CheckInSession.objects.get(pk=ids[0])
        self.assertEqual(first.status, 'submitted')
        self.assertIsNotNone(first.document_id)
        self.assertEqual(CheckInSession.objects.get(pk=ids[1]).status, 'abandoned')

    def test_a_retried_send_makes_nothing_new(self):
        one = self._sent_ids(['checkin', 'gad7'])
        two = self._sent_ids(['checkin', 'gad7'])
        self.assertEqual(one, two)
        self.assertEqual(CheckInSession.objects.count(), 2)

    def test_refused_combinations(self):
        cases = [
            (['checkin', 'checkin'], 'repeated_form'),
            (['checkin', 'nope'], 'unknown_form'),
            # Eight a hand-off since registration (2026-12-03).
            (['checkin', 'annual', 'phq9', 'gad7', 'photo', 'coverage', 'registration', 'sharing',
              'records_from_others'], 'too_many_forms'),
            (['awv', 'phq9'], 'form_included'),
        ]
        for n, (keys, error) in enumerate(cases):
            response = self._send_many(keys, client_uuid='refused-%d' % n)
            self.assertEqual((response.status_code, response.json()['error']), (400, error), keys)
        self.assertEqual(CheckInSession.objects.count(), 0)

    def test_an_old_ipad_is_refused_several_forms_and_the_wellness_form(self):
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=88)
        response = self._send_many(['checkin', 'gad7'])
        self.assertEqual((response.status_code, response.json()['error'], response.json()['min_app_build']),
                         (409, 'update_ipad', 92))
        response = self._send_many(['awv'], client_uuid='awv-only')
        self.assertEqual(response.json()['error'], 'update_ipad')
        # One plain form still goes to an old iPad.
        self.assertEqual(self._send().status_code, 200)

    def test_the_ipad_reports_its_build_in_its_user_agent(self):
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=None)
        self.kiosk.get('/api/checkin/kiosk/current', HTTP_USER_AGENT='SBRCheckIn/93 CFNetwork/1.0 Darwin/27.0',
                       **self._auth())
        self.assertEqual(CheckInDevice.objects.get(pk=self.device_id).app_build, 93)
        self._login(self.team_nurse)
        listed = self.client.get('/api/checkin/devices').json()
        self.assertEqual(listed['devices'][0]['app_build'], 93)
        self.assertEqual(listed['multi_form_min_app_build'], 92)


class CheckInResumeTests(_HandOffBase):
    """Send Again picks up where the patient stopped (owner 2026-12-02: a
    patient started the Yearly physical in the waiting room, was roomed, the
    iPad gave up, and sending it again started her at question 1)."""

    SAVED = {'reason': 'Cough for a week', 'meds_changed': True, 'meds_changes': 'Stopped lisinopril'}
    MEDS = [{'id': 'oe-1', 'name': 'Atorvastatin', 'dose': '20 mg', 'directions': 'nightly'}]

    def _draft(self, sid, answers):
        response = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': answers})
        self.assertEqual(response.status_code, 200, response.content)

    def _stopped(self, how, keys=('checkin',), answers=None, client_uuid='first', **extra):
        sid = self._sent_ids(list(keys), client_uuid=client_uuid, **extra)[0]
        self.assertEqual(self._verify(sid).status_code, 200)
        self._draft(sid, self.SAVED if answers is None else answers)
        if how == 'abandon':
            self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid)
        elif how == 'cancel':
            self._login(self.team_nurse)
            self._post('/api/checkin/session/%d/cancel' % sid)
        return sid

    def _opened(self, sid):
        self.assertEqual(self._verify(sid).status_code, 200)
        return self._kiosk_get('/api/checkin/kiosk/current').json()['session']

    def test_send_again_after_walking_away_picks_up_the_answers(self):
        first = self._stopped('abandon')
        response = self._send_many(['checkin'], client_uuid='again')
        self.assertEqual(response.status_code, 200, response.content)
        again = response.json()['session']
        self.assertEqual(again['resumed_answers'], 3)
        # Nothing about the patient before the date of birth matches.
        waiting = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertNotIn('draft', waiting)
        self.assertEqual(self._opened(again['id'])['draft'], self.SAVED)
        self.assertEqual(CheckInSession.objects.get(pk=first).status, 'abandoned')
        self.assertEqual(self._submit(again['id']).status_code, 200)

    def test_a_form_taken_back_or_still_open_is_picked_up_too(self):
        self._stopped('cancel')
        again = self._sent_ids(['checkin'], client_uuid='again-1')[0]
        self.assertEqual(self._opened(again)['draft'], self.SAVED)
        # Still open on this iPad when it is sent again: the newer answers.
        self._draft(again, dict(self.SAVED, other='Knee pain too'))
        third = self._sent_ids(['checkin'], client_uuid='again-2')[0]
        self.assertEqual(CheckInSession.objects.get(pk=again).status, 'cancelled')
        self.assertEqual(self._opened(third)['draft'], dict(self.SAVED, other='Knee pain too'))

    def test_a_form_that_ran_out_of_time_is_picked_up(self):
        sid = self._stopped('keep open')
        CheckInSession.objects.filter(pk=sid).update(status='expired', closed_at=timezone.now())
        again = self._sent_ids(['checkin'], client_uuid='again')[0]
        self.assertEqual(self._opened(again)['draft'], self.SAVED)

    def test_only_the_same_form_sent_today_at_the_same_version(self):
        first = self._stopped('abandon')
        other = self._sent_ids(['gad7'], client_uuid='other-form')[0]
        self.assertEqual(self._opened(other)['draft'], {})
        CheckInSession.objects.filter(pk=first).update(created_at=timezone.now() - datetime.timedelta(days=1))
        yesterday = self._sent_ids(['checkin'], client_uuid='yesterday')[0]
        self.assertEqual(self._opened(yesterday)['draft'], {})
        CheckInSession.objects.filter(pk=yesterday).update(status='cancelled', answers='{}')
        CheckInSession.objects.filter(pk=first).update(created_at=timezone.now(), form_version=0)
        old_version = self._sent_ids(['checkin'], client_uuid='old-version')[0]
        self.assertEqual(self._opened(old_version)['draft'], {})

    def test_a_form_filed_after_the_break_ends_it(self):
        self._stopped('abandon')
        again = self._sent_ids(['checkin'], client_uuid='again')[0]
        self._verify(again)
        self.assertEqual(self._submit(again).status_code, 200)
        third = self._send_many(['checkin'], client_uuid='third').json()['session']
        self.assertEqual(third['resumed_answers'], 0)
        self.assertEqual(self._opened(third['id'])['draft'], {})

    def test_another_patients_answers_are_never_used(self):
        from emr import check_in_forms
        other = User.objects.create_user(username='resume-other', password='x')
        CheckInSession.objects.create(
            patient=other, device_id=self.device_id, form_key='checkin',
            form_version=check_in_forms.form('checkin')['version'], status='abandoned',
            answers=json.dumps(self.SAVED), client_uuid='other-patient', batch='other-patient')
        again = self._sent_ids(['checkin'], client_uuid='mine')[0]
        self.assertEqual(self._opened(again)['draft'], {})

    def test_answers_that_no_longer_fit_are_left_out_one_by_one(self):
        saved = {'respondent': 'Me, the patient', 'general_health': 'Fair',
                 'med_review': {'items': [{'id': 'oe-1', 'status': 'taking', 'note': ''}], 'added': []}}
        self._stopped('abandon', keys=('awv',), answers=saved, meds=self.MEDS, medicare=True)
        other_list = [{'id': 'oe-7', 'name': 'Metformin', 'dose': '500 mg', 'directions': 'twice daily'}]
        again = self._sent_ids(['awv'], client_uuid='again', meds=other_list, medicare=True)[0]
        self.assertEqual(self._opened(again)['draft'], {'respondent': 'Me, the patient', 'general_health': 'Fair'})

    def test_the_memory_test_is_never_carried_over(self):
        from apps.mobile_api import check_in
        from emr import check_in_forms
        kept = check_in._resumable(check_in_forms.form('awv'), {
            'respondent': 'Me, the patient', 'memory_change': True, 'minicog_register': 'banana sunrise chair',
            'minicog_recall': 'banana', 'minicog_clock': 'drawing-ref'}, {'context': {'minicog': True}})
        self.assertEqual(kept, {'respondent': 'Me, the patient', 'memory_change': True})

    def test_the_log_counts_answers_and_never_quotes_them(self):
        first = self._stopped('abandon')
        with self.assertLogs('smallbrain.checkin', level='INFO') as logs:
            again = self._sent_ids(['checkin'], client_uuid='again')[0]
        resumed = [json.loads(line.split(':', 2)[2]) for line in logs.output if 'checkin_resumed' in line]
        self.assertEqual(resumed, [{'severity': 'INFO', 'message': 'checkin_resumed', 'event': 'checkin_resumed',
                                    'serviceContext': {'service': 'smallbrain-api'}, 'session_id': again,
                                    'from_session': first, 'answers': 3}])
        self.assertNotIn('Cough', '\n'.join(logs.output))


class CheckInLateSaveTests(_HandOffBase):
    """A form closed partway keeps its answers (2026-12-04, SBR1
    PLAN_CHECKIN_REPLACED_FORM_2026-12.md): sending another patient's forms
    to a busy iPad closed the open form, the iPad's saves after that were
    refused, and most forms had saved nothing before. iPad side:
    `SBRCheckInTests/SavingAnswersTests`; Mac side: `CheckInReplacedFormTests`."""

    def setUp(self):
        super().setUp()
        _give_chart(self.attending, self.other_patient)

    def _draft(self, sid, answers):
        return self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': answers})

    def _open_form(self, answers=None):
        sid = self._sent_ids(['checkin'], client_uuid='first')[0]
        self.assertEqual(self._verify(sid).status_code, 200)
        if answers is not None:
            self.assertEqual(self._draft(sid, answers).status_code, 200)
        return sid

    def test_a_draft_keeps_what_passes(self):
        sid = self._open_form()
        response = self._draft(sid, {'reason': 'Cough', 'phone': '231-55'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['dropped'], ['phone'])
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=sid).answers), {'reason': 'Cough'})
        self.assertEqual(self._draft(sid, ['not answers']).status_code, 400)
        self.assertEqual(self._draft(sid, {'nope': 1}).status_code, 400)      # a mismatch, not half typed
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=sid).answers), {'reason': 'Cough'})

    def test_another_patients_send_closes_the_form_but_the_ipads_last_save_still_counts(self):
        sid = self._open_form({'reason': 'Cough'})
        other = self._sent_session_id(patient=self.other_patient)
        first = CheckInSession.objects.get(pk=sid)
        self.assertEqual(first.status, 'cancelled')
        self.assertEqual(json.loads(first.kiosk_data)['closed_by'], 'replaced')
        response = self._draft(sid, {'reason': 'Cough', 'other': 'Knee pain too'})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['closed'])
        first.refresh_from_db()
        self.assertEqual(first.status, 'cancelled')
        self.assertEqual(json.loads(first.answers), {'reason': 'Cough', 'other': 'Knee pain too'})
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=other).answers or '{}'), {})
        # The Mac sees why it closed and what it holds.
        self._login(self.team_nurse)
        recent = self.client.get('/api/checkin/sessions').json()['recent']
        row = next(x for x in recent if x['id'] == sid)
        self.assertEqual(row['closed_reason'], 'replaced')
        self.assertEqual(row['answered_count'], 2)
        self.assertTrue(row['unfinished_fileable'])

    def test_a_late_save_needs_a_form_opened_on_this_ipad_closed_moments_ago_and_not_filed(self):
        from apps.mobile_api import check_in
        sid = self._open_form({'reason': 'Cough'})
        self._sent_session_id(patient=self.other_patient)
        CheckInSession.objects.filter(pk=sid).update(
            closed_at=timezone.now() - datetime.timedelta(seconds=check_in.LATE_SAVE_SECONDS + 5))
        self.assertEqual(self._draft(sid, {'reason': 'Late'}).status_code, 409)
        CheckInSession.objects.filter(pk=sid).update(closed_at=timezone.now())
        self.assertEqual(self._draft(sid, {}).json()['saved'], 0)          # never emptied
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=sid).answers), {'reason': 'Cough'})
        self._login(self.team_nurse)
        self.assertEqual(self._post('/api/checkin/session/%d/file-unfinished' % sid).status_code, 200)
        self.assertEqual(self._draft(sid, {'reason': 'After filing'}).status_code, 409)
        # A form the patient never opened takes nothing.
        waiting = self._sent_ids(['checkin'], client_uuid='never-opened')[0]
        self._sent_session_id(patient=self.other_patient)
        self.assertEqual(self._draft(waiting, {'reason': 'x'}).status_code, 409)
        # Nor does another iPad.
        _, other_token = self._pair('Back office iPad')
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid,
                                          {'answers': {'reason': 'x'}}, token=other_token).status_code, 404)

    def test_taken_back_says_so_and_still_takes_the_last_save(self):
        sid = self._open_form({'reason': 'Cough'})
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/cancel' % sid)
        row = CheckInSession.objects.get(pk=sid)
        self.assertEqual(json.loads(row.kiosk_data)['closed_by'], 'taken_back')
        self.assertEqual(self._draft(sid, {'reason': 'Cough', 'other': 'More'}).status_code, 200)
        self.assertEqual(len(json.loads(CheckInSession.objects.get(pk=sid).answers)), 2)

    def test_walking_away_carries_the_answers(self):
        sid = self._open_form({'reason': 'Cough'})
        response = self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid,
                                    {'answers': {'reason': 'Cough', 'other': 'Dizzy', 'phone': '1'}})
        self.assertEqual(response.status_code, 200, response.content)
        row = CheckInSession.objects.get(pk=sid)
        self.assertEqual(row.status, 'abandoned')
        self.assertEqual(json.loads(row.answers), {'reason': 'Cough', 'other': 'Dizzy'})
        # An older iPad sends nothing: the saved answers stay.
        sid2 = self._sent_ids(['checkin'], client_uuid='second')[0]
        self.assertEqual(self._verify(sid2).status_code, 200)
        self.assertEqual(self._draft(sid2, {'reason': 'Second'}).status_code, 200)
        self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid2)
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=sid2).answers), {'reason': 'Second'})

    def test_send_again_reads_the_stopped_form_when_the_patient_starts(self):
        sid = self._open_form({'reason': 'Cough'})
        again = self._sent_ids(['checkin'], client_uuid='again')[0]       # the same patient, sent again
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=sid).kiosk_data)['closed_by'], 'resent')
        self.assertEqual(self._draft(sid, {'reason': 'Cough', 'other': 'Knee pain too'}).status_code, 200)
        self.assertEqual(self._verify(again).status_code, 200)
        opened = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(opened['draft'], {'reason': 'Cough', 'other': 'Knee pain too'})

    def test_the_unfinished_document_says_why_without_naming_anyone(self):
        sid = self._open_form({'reason': 'Cough'})
        self._sent_session_id(patient=self.other_patient)
        self._login(self.team_nurse)
        response = self._post('/api/checkin/session/%d/file-unfinished' % sid)
        self.assertEqual(response.status_code, 200, response.content)
        text = Document.objects.get(pk=response.json()['session']['document_id']).extracted_text
        self.assertIn('NOT FINISHED: closed when new forms were sent to the iPad', text)
        self.assertNotIn(self.other_patient.username, text)


class CheckInCarryTests(_HandOffBase):
    """Answers carried from earlier forms (2026-12-11, SBR1
    PLAN_CHECKIN_IPAD_FLOW_2026-12.md section 2): a question marked `carry`
    starts with the patient's newest filed answer, up to about 15 months old,
    for them to confirm; records outrank past answers; the filed form marks
    an answer kept as it was."""

    def _filed(self, form_key, answers, days_ago):
        when = timezone.now() - datetime.timedelta(days=days_ago)
        session = CheckInSession.objects.create(
            patient=self.patient, form_key=form_key, status='submitted', answers=json.dumps(answers),
            client_uuid='past-%s-%d' % (form_key, days_ago), submitted_at=when)
        CheckInSession.objects.filter(pk=session.pk).update(created_at=when)
        return session

    @staticmethod
    def _day(session):
        return timezone.localdate(session.submitted_at).isoformat()

    def _carried(self, form_key):
        from emr import check_in_forms as forms
        from apps.mobile_api import check_in
        session = CheckInSession(patient=self.patient, form_key=form_key)
        return check_in._carried(session, forms.form(form_key), timezone.now())

    def test_a_carried_answer_starts_the_form(self):
        past = self._filed('annual', {'partnership': True, 'language': 'Spanish', 'interpreter': True,
                                      'race': ['White'], 'gender_identity': 'Woman', 'support': False}, 90)
        session = self._verify(self._sent_session_id(form_key='annual')).json()['session']
        # Text and choice answers go out as ordinary filled-in answers, which
        # every iPad build already shows.
        self.assertEqual(session['prefill'].get('language'), 'Spanish')
        # Never what a helper holding the iPad shouldn't see (2026-12-11 review).
        self.assertNotIn('gender_identity', session['prefill'])
        self.assertNotIn('gender_identity', session['carried'])
        self.assertNotIn('race', session['prefill'])
        self.assertNotIn('interpreter', session['prefill'])
        # Every one, typed and dated, for the iPad that says "Last time you said".
        self.assertEqual(session['carried']['interpreter'],
                         {'value': True, 'on': self._day(past), 'from': 'answer'})
        self.assertEqual(session['carried']['race']['value'], ['White'])
        # Only questions marked to carry: never how the patient is now.
        self.assertNotIn('support', session['carried'])
        self.assertNotIn('partnership', session['carried'])

    def test_the_newest_form_that_asked_decides(self):
        self._filed('annual', {'partnership': True, 'language': 'Spanish', 'ethnicity': 'No'}, 200)
        newest = self._filed('annual', {'partnership': True, 'language': 'English'}, 30)   # ethnicity skipped
        self._filed('annual', {'partnership': True, 'caregiver': True}, 500)                # too old
        self._filed('phq9', {'language': 'Arabic'}, 5)                                      # never asks it
        carried = self._carried('annual')
        self.assertEqual(carried['language'], {'value': 'English', 'on': self._day(newest), 'from': 'answer'})
        self.assertNotIn('ethnicity', carried)
        self.assertNotIn('caregiver', carried)

    def test_the_filed_form_marks_an_answer_kept_as_it_was(self):
        past = self._filed('annual', {'partnership': True, 'language': 'Spanish', 'interpreter': True}, 90)
        when = timezone.localdate(past.submitted_at)
        sid = self._sent_session_id(form_key='annual')
        self._verify(sid)
        self.assertEqual(self._submit(sid, {'partnership': True, 'language': 'Spanish',
                                            'interpreter': False}).status_code, 200)
        text = CheckInSession.objects.get(pk=sid).document.extracted_text
        self.assertIn('Spanish (same as %d/%d)' % (when.month, when.year), text)
        self.assertNotIn('No (same as', text)
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions').json()['to_review'][0]
        answers = dict((a['question'], a['answer']) for a in review['answers'])
        self.assertEqual(answers['What language do you prefer for your health care?'],
                         'Spanish (same as %d/%d)' % (when.month, when.year))

    def test_carry_only_where_it_can_mean_the_same_as_last_time(self):
        from emr import check_in_forms as forms

        def form_with(field):
            return {'key': 'x', 'version': 1, 'title': 'X', 'pages': [{'title': 'A', 'fields': [field]}]}

        ok = {'key': 'q', 'carry': True, 'type': 'choice', 'label': 'Q', 'options': ['A', 'B']}
        self.assertEqual(forms.validate_form(form_with(ok)), [])
        for bad in (dict(ok, type='drawing'), dict(ok, scores=[0, 1]), dict(ok, prefill='reg'),
                    dict(ok, options_from='facts')):
            self.assertTrue(forms.validate_form(form_with(bad)), bad)
        self.assertEqual(forms.carried_value(ok, 'A'), 'A')
        self.assertIsNone(forms.carried_value(ok, 'C'))                     # no longer an option
        self.assertIsNone(forms.carried_value(dict(ok, carry=False), 'A'))
        text = {'key': 't', 'carry': True, 'type': 'text', 'label': 'T'}
        self.assertIsNone(forms.carried_value(text, 'n/a'))
        self.assertEqual(forms.carried_value(text, ' Dr. Lee '), 'Dr. Lee')
        carried = {'q': {'value': 'A', 'on': '2025-12-03', 'from': 'answer'}}
        self.assertEqual(forms.carried_mark(carried, 'q', 'A'), ' (same as 12/2025)')
        self.assertEqual(forms.carried_mark(carried, 'q', 'B'), '')
        # Every carried question on the real forms is a plain one, never scored.
        for key, definition in forms.FORMS.items():
            for field in forms.fields(definition):
                if field.get('carry'):
                    self.assertNotIn('scores', field, (key, field['key']))

    def test_what_a_helper_must_not_see_is_never_carried(self):
        from emr import check_in_forms as forms
        for key, definition in forms.FORMS.items():
            for field in forms.fields(definition):
                if field['key'] in forms.CARRY_NEVER:
                    self.assertFalse(field.get('carry'), (key, field['key']))
        bad = {'key': 'x', 'version': 1, 'title': 'X', 'intro': '', 'photo': None, 'done': '',
               'pages': [{'title': 'P', 'fields': [{'key': 'sexual_orientation', 'type': 'choice', 'carry': True,
                                                     'required': False, 'label': 'Q', 'options': ['A', 'B']}]}]}
        self.assertTrue(any('never carried' in p for p in forms.validate_form(bad)))

    def test_a_later_no_outranks_an_older_address_on_file(self):
        from emr.models import PatientAddress
        PatientAddress.objects.create(patient=self.patient, kind='mailing', line1='PO Box 12',
                                      city='Ludington', state='MI', zip_code='49431')
        PatientAddress.objects.filter(patient=self.patient).update(
            updated_at=timezone.now() - datetime.timedelta(days=200))
        said_no = self._filed('checkin', {'mail_elsewhere': False}, 30)
        self.assertEqual(self._carried('checkin')['mail_elsewhere'],
                         {'value': False, 'on': self._day(said_no), 'from': 'answer'})

    def test_records_outrank_past_answers(self):
        from emr.models import ContactPreference, PatientAddress, SharingContact
        checkin = self._filed('checkin', {'mail_elsewhere': True, 'mail_order': False}, 60)
        self._filed('registration', {'voicemail': 'Yes', 'texts': False, 'email_ok': True}, 60)
        got = self._carried('checkin')
        # A past "yes, somewhere else" with no mailing address on file now.
        self.assertNotIn('mail_elsewhere', got)
        self.assertEqual(got['mail_order'], {'value': False, 'on': self._day(checkin), 'from': 'answer'})
        PatientAddress.objects.create(patient=self.patient, kind='mailing', line1='PO Box 12',
                                      city='Ludington', state='MI', zip_code='49431')
        self.assertEqual(self._carried('checkin')['mail_elsewhere']['from'], 'record')
        self.assertEqual(self._carried('registration')['voicemail']['value'], 'Yes')
        # A staff member changed the permissions since: the record wins.
        ContactPreference.objects.create(patient=self.patient, detailed_voicemail=False, texts=True,
                                         email_ok=True, source='staff', confirmed_at=timezone.now())
        reg = self._carried('registration')
        self.assertEqual((reg['voicemail']['value'], reg['texts']['value'], reg['voicemail']['from']),
                         ('Only ask me to call back', True, 'record'))
        # The people we may talk with: from the record only, never a past answer.
        self._filed('sharing', {'person1_name': 'Old Friend', 'person1_voicemail': True}, 40)
        self.assertNotIn('person1_voicemail', self._carried('sharing'))
        SharingContact.objects.create(patient=self.patient, name='Ann Vance', relationship='Daughter',
                                      voicemail=False, pickup=True)
        sharing = self._carried('sharing')
        self.assertEqual((sharing['person1_voicemail']['value'], sharing['person1_pickup']['value'],
                          sharing['add_person2']['value']), (False, True, False))

    def test_send_again_opens_on_the_question_the_patient_was_on(self):
        from emr import check_in_forms as forms
        key = forms.form('checkin')['pages'][1]['fields'][0]['key']
        sid = self._sent_ids(['checkin'], client_uuid='resume-1')[0]
        self.assertEqual(self._verify(sid).status_code, 200)
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid,
                                          {'answers': {'reason': 'Cough for a week'}}).status_code, 200)
        self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=2&of=4' % (sid, key))
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid).status_code, 200)
        again = self._sent_ids(['checkin'], client_uuid='resume-2')[0]
        session = self._verify(again).json()['session']
        self.assertEqual(session['draft'].get('reason'), 'Cough for a week')
        self.assertEqual(session['resume_key'], key)

    def test_help_says_which_questions_start_with_the_last_answer(self):
        from emr import check_in_form_help as help_words
        from emr import check_in_forms as forms
        described = help_words.describe(forms.form('annual'))
        notes = {q['key']: q['notes'] for section in described['sections'] for q in section['questions']}
        self.assertIn(help_words.CARRY_WORDS, notes['language'])
        self.assertNotIn(help_words.CARRY_WORDS, notes['partnership'])


class CheckInPauseTests(_HandOffBase):
    """Pause (2026-12-11, SBR1 PLAN_CHECKIN_IPAD_FLOW_2026-12.md 4b): a
    hand-off set aside keeps its answers and place, frees its iPad, opens
    again on either iPad after the date of birth, and ends at midnight."""

    def _started(self, keys=('checkin', 'gad7'), client_uuid='pause-1'):
        from emr import check_in_forms
        ids = self._sent_ids(list(keys), client_uuid=client_uuid)
        self.assertEqual(self._verify(ids[0]).status_code, 200)
        second = check_in_forms.FORMS['checkin']['pages'][1]['fields'][0]['key']
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % ids[0],
                                          {'answers': {'reason': 'Cough for a week'}}).status_code, 200)
        self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=2&of=4' % (ids[0], second))
        return ids, second

    def _lists(self):
        self._login(self.team_nurse)
        return self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()

    def _status(self, sid):
        return CheckInSession.objects.get(pk=sid).status

    def test_staff_pause_frees_the_ipad_and_keeps_answers_and_place(self):
        ids, second = self._started()
        self._login(self.team_nurse)
        # The Mac pauses the form it shows: the last of the hand-off.
        response = self._post('/api/checkin/session/%d/pause' % ids[1])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([self._status(i) for i in ids], ['paused', 'paused'])
        self.assertIsNone(self._kiosk_get('/api/checkin/kiosk/current').json()['session'])
        lists = self._lists()
        self.assertEqual(lists['open'], [])
        paused = {row['id']: row for row in lists['paused']}
        self.assertEqual(set(paused), set(ids))
        self.assertEqual(paused[ids[0]]['answered_count'], 1)
        self.assertEqual(paused[ids[0]]['paused']['by'], 'staff')
        self.assertEqual(paused[ids[0]]['place']['n'], 2)
        self.assertNotIn('heard_ago', paused[ids[0]]['place'])
        # The iPad is free: another patient's forms leave the paused ones be.
        CheckInSession.objects.create(device_id=self.device_id, patient=self.other_patient, form_key='checkin',
                                      client_uuid='other-patient', status='waiting')
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').json()['session']['status'], 'waiting')
        self.assertEqual([self._status(i) for i in ids], ['paused', 'paused'])
        # A second press changes nothing.
        self.assertEqual(self._post('/api/checkin/session/%d/pause' % ids[0]).status_code, 200)

    def test_the_ipad_hears_its_form_was_paused(self):
        ids, second = self._started(keys=('checkin',))
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        answer = self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=2&of=4'
                                 % (ids[0], second)).json()
        self.assertEqual((answer['session'], answer.get('paused')), (None, True))
        # Another iPad can't ask about it.
        gold, gold_token = self._pair('Gold iPad')
        answer = self._kiosk_get('/api/checkin/kiosk/current?session=%d' % ids[0], token=gold_token).json()
        self.assertNotIn('paused', answer)

    def test_resume_opens_on_the_question_they_were_on_after_the_birth_date(self):
        ids, second = self._started()
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        response = self._post('/api/checkin/session/%d/resume' % ids[0], {'device_id': self.device_id})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([self._status(i) for i in ids], ['waiting', 'waiting'])
        current = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual((current['id'], current['status'], current['attempts_left']), (ids[0], 'waiting', 3))
        self.assertNotIn('form', current)
        # The iPad's poll from the date-of-birth screen replaces the place.
        self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=verify&idle=4' % ids[0])
        opened = self._verify(ids[0]).json()['session']
        self.assertEqual(opened['draft'], {'reason': 'Cough for a week'})
        self.assertEqual(opened['resume_key'], second)
        self.assertEqual(opened['batch']['count'], 2)
        self.assertEqual(self._submit(ids[0]).status_code, 200)
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').json()['session']['id'], ids[1])

    def test_a_place_from_before_the_birth_date_never_moves_where_a_resumed_form_opens(self):
        from emr import check_in_forms
        ids, second = self._started(keys=('checkin',))
        third = check_in_forms.FORMS['checkin']['pages'][2]['fields'][0]['key']
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        self._post('/api/checkin/session/%d/resume' % ids[0], {'device_id': self.device_id})
        # Resume clears the place: the Mac shows no question from before the
        # pause as where the patient is now.
        waiting = [row for row in self._lists()['open'] if row['id'] == ids[0]]
        self.assertEqual(len(waiting), 1)
        self.assertNotIn('place', waiting[0])
        # The iPad missed the pause and the resume: its next poll still comes
        # from inside the form, further on. It is told to hand back, and the
        # patient enters their date of birth straight away.
        answer = self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=3&of=4'
                                 % (ids[0], third)).json()
        self.assertEqual((answer['session'], answer.get('paused')), (None, True))
        opened = self._verify(ids[0]).json()['session']
        self.assertEqual(opened['resume_key'], second)
        # Once the form is open again, the iPad's own place counts (an iPad
        # started again mid-form).
        self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=3&of=4' % (ids[0], third))
        self.assertEqual(self._kiosk_get('/api/checkin/kiosk/current').json()['session']['resume_key'], third)

    def test_the_paused_list_keeps_the_newest_hand_offs(self):
        paused_at = json.dumps({'paused': {'at': timezone.now().isoformat(), 'by': 'staff'}})
        rows = [CheckInSession.objects.create(device_id=self.device_id, patient=self.patient, form_key='checkin',
                                              client_uuid='paused-%d' % n, status='paused', kiosk_data=paused_at)
                for n in range(55)]
        ids = [row['id'] for row in self._lists()['paused']]
        self.assertEqual(len(ids), 50)
        self.assertIn(rows[-1].id, ids)
        self.assertNotIn(rows[0].id, ids)

    def test_a_resumed_form_has_its_own_time_and_keeps_its_own_answers(self):
        # An earlier stopped Check-in the same day must not replace the
        # resumed form's own answers.
        earlier = self._sent_ids(['checkin'], client_uuid='earlier')[0]
        self._verify(earlier)
        self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % earlier, {'answers': {'reason': 'Old reason'}})
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/cancel' % earlier)
        ids, _ = self._started(keys=('checkin',), client_uuid='later')
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        sent = timezone.now() - datetime.timedelta(minutes=45)
        CheckInSession.objects.filter(pk=ids[0]).update(created_at=sent)
        self._post('/api/checkin/session/%d/resume' % ids[0], {'device_id': self.device_id})
        current = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(current['id'], ids[0])
        self.assertEqual(self._verify(ids[0]).json()['session']['draft'], {'reason': 'Cough for a week'})

    def test_resume_on_the_other_ipad_moves_the_whole_hand_off(self):
        ids, _ = self._started()
        self.assertEqual(self._submit(ids[0]).status_code, 200)
        gold, gold_token = self._pair('Gold iPad')
        CheckInDevice.objects.filter(pk=gold).update(app_build=93)
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[1])
        self.assertEqual(self._status(ids[0]), 'submitted')
        response = self._post('/api/checkin/session/%d/resume' % ids[1], {'device_id': gold})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(self._kiosk_get('/api/checkin/kiosk/current').json()['session'])
        current = self._kiosk_get('/api/checkin/kiosk/current', token=gold_token).json()['session']
        self.assertEqual(current['id'], ids[1])
        opened = self._verify(ids[1], token=gold_token).json()['session']
        self.assertEqual(opened['batch']['index'], 2)

    def test_resume_closes_what_another_patient_had_open_there(self):
        ids, _ = self._started(keys=('checkin',))
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        other = CheckInSession.objects.create(device_id=self.device_id, patient=self.other_patient,
                                              form_key='checkin', client_uuid='other', status='waiting')
        self._post('/api/checkin/session/%d/resume' % ids[0], {'device_id': self.device_id})
        other.refresh_from_db()
        self.assertEqual(other.status, 'cancelled')
        self.assertEqual(json.loads(other.kiosk_data)['closed_by'], 'replaced')

    def test_resume_refuses_an_ipad_too_old_for_the_forms(self):
        ids, _ = self._started()
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        old, _ = self._pair('Old iPad')
        response = self._post('/api/checkin/session/%d/resume' % ids[0], {'device_id': old})
        self.assertEqual((response.status_code, response.json()['error']), (409, 'update_ipad'))
        self.assertEqual(self._status(ids[0]), 'paused')

    def test_the_ipads_pause_button_and_its_resume(self):
        ids, _ = self._started()
        response = self._kiosk_post('/api/checkin/kiosk/session/%d/pause' % ids[0],
                                    {'answers': {'reason': 'Cough for two weeks'}})
        self.assertEqual(response.status_code, 200, response.content)
        session = CheckInSession.objects.get(pk=ids[0])
        self.assertEqual(json.loads(session.answers), {'reason': 'Cough for two weeks'})
        self.assertEqual(json.loads(session.kiosk_data)['paused']['by'], 'ipad')
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/resume' % ids[0]).status_code, 200)
        self.assertEqual([self._status(i) for i in ids], ['waiting', 'waiting'])
        # Walked away: only staff resume it.
        self._verify(ids[0])
        self._kiosk_post('/api/checkin/kiosk/session/%d/pause' % ids[0], {'reason': 'walked_away'})
        refused = self._kiosk_post('/api/checkin/kiosk/session/%d/resume' % ids[0])
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'not_paused_here'))
        self.assertEqual(self._lists()['paused'][0]['paused']['by'], 'walked_away')

    def test_the_ipads_resume_waits_for_a_free_ipad(self):
        ids, _ = self._started(keys=('checkin',))
        self._kiosk_post('/api/checkin/kiosk/session/%d/pause' % ids[0])
        CheckInSession.objects.create(device_id=self.device_id, patient=self.other_patient, form_key='checkin',
                                      client_uuid='other', status='waiting')
        refused = self._kiosk_post('/api/checkin/kiosk/session/%d/resume' % ids[0])
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'busy'))

    def test_an_ipad_that_missed_a_quick_pause_and_resume_hands_back_and_keeps_its_answers(self):
        ids, second = self._started(keys=('checkin',))
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        self._post('/api/checkin/session/%d/resume' % ids[0], {'device_id': self.device_id})
        # The iPad never saw either: it still shows the form.
        answer = self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=2&of=4'
                                 % (ids[0], second)).json()
        self.assertEqual((answer['session'], answer.get('paused')), (None, True))
        saved = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % ids[0],
                                 {'answers': {'reason': 'Cough for a week', 'phone': '(231) 555-0199'}})
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=ids[0]).answers)['phone'], '231-555-0199')
        # Back on its welcome screen it picks the form up at the birth date.
        current = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual((current['id'], current['status']), (ids[0], 'waiting'))

    def test_the_ipad_cannot_pause_a_form_before_the_birth_date(self):
        sid = self._sent_ids(['checkin'], client_uuid='not-yet')[0]
        refused = self._kiosk_post('/api/checkin/kiosk/session/%d/pause' % sid)
        self.assertEqual((refused.status_code, refused.json()['error']), (409, 'not_open'))
        self.assertEqual(self._status(sid), 'waiting')

    def test_the_ipads_last_save_after_a_staff_pause_is_kept(self):
        ids, _ = self._started(keys=('checkin',))
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        response = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % ids[0],
                                    {'answers': {'reason': 'Cough and fever'}})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['closed'])
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=ids[0]).answers), {'reason': 'Cough and fever'})
        self.assertEqual(self._status(ids[0]), 'paused')

    def test_a_paused_hand_off_ends_at_midnight(self):
        ids, _ = self._started()
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        for session in CheckInSession.objects.filter(pk__in=ids):
            kiosk = json.loads(session.kiosk_data)
            kiosk['paused']['at'] = (timezone.now() - datetime.timedelta(days=1)).isoformat()
            session.kiosk_data = json.dumps(kiosk)
            session.save(update_fields=['kiosk_data'])
        lists = self._lists()
        self.assertEqual(lists['paused'], [])
        self.assertEqual([self._status(i) for i in ids], ['expired', 'expired'])
        recent = {row['id']: row for row in lists['recent']}
        self.assertEqual(recent[ids[0]]['closed_reason'], 'paused')
        self.assertTrue(recent[ids[0]]['unfinished_fileable'])
        self._post('/api/checkin/session/%d/file-unfinished' % ids[0])
        from emr.models import Document
        document = Document.objects.get(pk=CheckInSession.objects.get(pk=ids[0]).document_id)
        self.assertIn('paused and not finished the same day', document.extracted_text)

    def test_sending_again_ends_the_paused_hand_off_and_carries_its_answers(self):
        ids, _ = self._started()
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        again = self._sent_ids(['checkin'], client_uuid='again')
        self.assertEqual([self._status(i) for i in ids], ['cancelled', 'cancelled'])
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=ids[0]).kiosk_data)['closed_by'], 'resent')
        self.assertEqual(json.loads(CheckInSession.objects.get(pk=again[0]).answers),
                         {'reason': 'Cough for a week'})

    def test_take_back_takes_back_the_whole_hand_off(self):
        # Before 2026-12-11 Take Back of the form the Mac shows (the last of
        # a hand-off) left the earlier ones open on the iPad.
        ids = self._sent_ids(['checkin', 'gad7'], client_uuid='take-back')
        self._verify(ids[0])
        self._login(self.team_nurse)
        self.assertEqual(self._post('/api/checkin/session/%d/cancel' % ids[1]).status_code, 200)
        self.assertEqual([self._status(i) for i in ids], ['cancelled', 'cancelled'])
        self.assertIsNone(self._kiosk_get('/api/checkin/kiosk/current').json()['session'])
        # A paused hand-off is taken back whole too.
        ids, _ = self._started(client_uuid='take-back-paused')
        self._login(self.team_nurse)
        self._post('/api/checkin/session/%d/pause' % ids[0])
        self._post('/api/checkin/session/%d/cancel' % ids[1])
        self.assertEqual([self._status(i) for i in ids], ['cancelled', 'cancelled'])


class CheckInEventTests(_HandOffBase):
    """The iPad's event list (2026-12-11, form metrics step 2): what happened
    on screen rides on the saves and the submit, never an answer."""

    def _kept(self, sid):
        return json.loads(CheckInSession.objects.get(pk=sid).kiosk_data).get('events')

    def test_events_ride_on_saves_and_never_hold_an_answer(self):
        from emr import check_in_forms
        sid = self._sent_ids(['checkin'])[0]
        self.assertEqual(self._verify(sid).status_code, 200)
        key = check_in_forms.FORMS['checkin']['pages'][0]['fields'][0]['key']
        events = [{'t': 3, 'e': 'shown', 'k': key}, {'t': 9, 'e': 'problem', 'k': key},
                  {'t': 12, 'e': 'typed', 'k': key}, {'t': 15, 'e': 'back', 'k': 'Cough for a week'},
                  {'t': -1, 'e': 'back'}, {'t': True, 'e': 'back'}, 'nonsense']
        response = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid,
                                    {'answers': {'reason': 'Cough for a week'}, 'events': events})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self._kept(sid), [{'t': 3, 'e': 'shown', 'k': key}, {'t': 9, 'e': 'problem', 'k': key},
                                           {'t': 15, 'e': 'back'}])
        self.assertNotIn('Cough', json.dumps(self._kept(sid)))
        # A save from an older iPad, with none, leaves them as they are.
        self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': {'reason': 'Cough'}})
        self.assertEqual(len(self._kept(sid)), 3)
        response = self._kiosk_post('/api/checkin/kiosk/session/%d/submit' % sid,
                                    {'client_uuid': 'sub-events', 'answers': self.GOOD,
                                     'events': [{'t': 40, 'e': 'edit', 'k': key}]})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self._kept(sid)[-1], {'t': 40, 'e': 'edit', 'k': key})

        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('report_check_in_times', '--since', '2020-01-01', stdout=out)
        form = next(json.loads(line) for line in out.getvalue().splitlines()
                    if '"kind": "form"' in line and '"form": "checkin"' in line)
        self.assertEqual(form['events'], {'shown': 1, 'problem': 1, 'back': 1, 'edit': 1})
        self.assertEqual(form['forms_with_event']['problem'], 1)

    def test_the_pharmacy_lists_show_the_nearest_first(self):
        from emr import check_in_forms
        fields = {f['key']: f for f in check_in_forms.fields(check_in_forms.form('checkin'))}
        self.assertEqual(fields['pharmacy_pick']['short_list'], 6)
        self.assertEqual(fields['mail_order_pick']['short_list'], 6)


class CheckInTimesReportTests(_HandOffBase):
    """`report_check_in_times` (2026-12-11, form metrics): how long the forms
    take, how they end and where patients stop. Totals only."""

    def _report(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('report_check_in_times', '--since', '2020-01-01', *args, stdout=out)
        return out.getvalue(), [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]

    def test_times_endings_and_where_patients_stopped(self):
        from emr import check_in_forms
        from emr.models import CheckInPlaceStep
        pages = check_in_forms.FORMS['checkin']['pages']
        first, second = pages[0]['fields'][0]['key'], pages[1]['fields'][0]['key']
        start = timezone.now() - datetime.timedelta(hours=3)

        # 1. Filed: the birth date two minutes after it was sent, sent in
        # seven minutes later, reviewed an hour after that.
        filed = self._sent_ids(['checkin'], client_uuid='report-1')[0]
        self.assertEqual(self._verify(filed).status_code, 200)
        self.assertEqual(self._submit(filed).status_code, 200)
        CheckInSession.objects.filter(pk=filed).update(
            created_at=start, verified_at=start + datetime.timedelta(minutes=2),
            submitted_at=start + datetime.timedelta(minutes=9), status='reviewed',
            reviewed_at=start + datetime.timedelta(minutes=69))

        # 2. Walked away on the second page, after going back twice and one
        # "Are you still there?".
        walked = self._sent_ids(['checkin'], client_uuid='report-2')[0]
        self.assertEqual(self._verify(walked).status_code, 200)
        self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=page&key=%s&n=2&of=4' % (walked, second))
        CheckInPlaceStep.objects.filter(session_id=walked).delete()
        at = start + datetime.timedelta(hours=1)
        for offset, key, number, state in [(0, first, 1, 'moving'), (30, second, 2, 'moving'),
                                           (50, first, 1, 'moving'), (60, second, 2, 'moving'),
                                           (70, first, 1, 'moving'), (100, second, 2, 'moving'),
                                           (130, second, 2, 'asking'), (140, '', None, 'moving')]:
            CheckInPlaceStep.objects.create(session_id=walked, form_key='checkin',
                                            screen='page' if key else 'review', key=key, number=number,
                                            count=4 if number else None, state=state,
                                            at=at + datetime.timedelta(seconds=offset))
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % walked).status_code, 200)

        # 3. Locked: three wrong birth dates.
        locked = self._sent_ids(['checkin'], client_uuid='report-3')[0]
        for _ in range(3):
            self._verify(locked, dob='1970-01-01')
        self.assertEqual(CheckInSession.objects.get(pk=locked).status, 'locked')

        text, lines = self._report()
        form = next(line for line in lines if line['kind'] == 'form' and line['form'] == 'checkin')
        self.assertEqual((form['sent'], form['started']), (3, 2))
        self.assertEqual(form['endings'], {'filed': 1, 'walked_away': 1, 'birth_date_locked': 1})
        self.assertEqual(form['minutes_to_send_in'], {'n': 1, 'median': 7.0, 'p90': 7.0})
        self.assertEqual((form['minutes_waiting']['n'], form['minutes_waiting']['p90']), (2, 2.0))
        self.assertEqual(form['hours_until_reviewed'], {'n': 1, 'median': 1.0, 'p90': 1.0})
        self.assertEqual((form['birth_date_misses'], form['forms_with_birth_date_misses']), (3, 1))
        topic = pages[1].get('title') or 'page'
        self.assertEqual(form['stopped_at'], {topic: 1})
        self.assertEqual((form['moves_back'], form['forms_with_a_move_back']), (2, 1))

        questions = [line for line in lines if line['kind'] == 'question']
        self.assertEqual([(q['question'], q['seconds']['median'], q['asked_are_you_still_there'])
                          for q in questions], [(first, 30, 0), (second, 20, 1)])
        summary = lines[-1]
        self.assertEqual((summary['kind'], summary['forms_sent'], summary['place_steps']), ('summary', 3, 8))

        # Nobody is named, and nothing points at a patient or a form.
        for word in (self.patient.first_name, self.patient.last_name):
            self.assertNotIn(word, text)
        for line in lines:
            self.assertFalse({'patient_id', 'session_id', 'patient', 'name'} & set(line))

    def test_one_form_only(self):
        self._sent_ids(['checkin'])
        _, lines = self._report('--form', 'awv')
        self.assertEqual([line['kind'] for line in lines], ['summary'])
        self.assertEqual(lines[0]['forms_sent'], 0)


class CheckInPlaceTests(_HandOffBase):
    """Where the patient is in the form (owner 2026-12-03, "build 1 by
    question"): the iPad adds its place to the poll it already makes, and the
    Mac shows "Question 23 of 60 · Your medicines" and that nobody has
    touched the iPad for two minutes."""

    ALLOWED = {'screen', 'at', 'idle', 'n', 'of', 'key', 'topic', 'asking', 'closes_in'}

    def _poll(self, sid, token=None, **place):
        params = dict({'session': sid}, **place)
        query = '&'.join('%s=%s' % (k, v) for k, v in params.items())
        response = self._kiosk_get('/api/checkin/kiosk/current?' + query, token=token)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _stored(self, sid):
        return json.loads(CheckInSession.objects.get(pk=sid).place or '{}')

    def _listed(self):
        self._login(self.team_nurse)
        return self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()

    def _opened(self):
        sid = self._sent_ids(['checkin'])[0]
        self.assertEqual(self._verify(sid).status_code, 200)
        return sid

    def test_the_poll_keeps_where_the_patient_is_and_the_mac_sees_it(self):
        from emr import check_in_forms
        sid = self._opened()
        page = check_in_forms.FORMS['checkin']['pages'][1]
        answer = self._poll(sid, screen='page', key=page['fields'][0]['key'], n=2, of=4, idle=12)
        # The poll answers exactly as before.
        self.assertEqual(answer['session']['id'], sid)
        place = self._listed()['open'][0]['place']
        title = page.get('title')
        expected = {'screen': 'page', 'heard_ago': 0, 'idle_for': 12, 'n': 2, 'of': 4}
        if title:
            expected['topic'] = title
        self.assertEqual(place, expected)

    def test_a_question_names_its_topic_from_the_form(self):
        from emr import check_in_forms
        from apps.mobile_api import check_in
        page = check_in_forms.FORMS['physical']['pages'][2]
        now = timezone.now()
        place = check_in.clean_place('physical', {'screen': 'question', 'key': page['fields'][0]['key'],
                                                  'n': '23', 'of': '60', 'idle': '4'}, now)
        self.assertEqual(place, {'screen': 'question', 'at': now.isoformat(), 'idle': 4, 'n': 23, 'of': 60,
                                 'key': page['fields'][0]['key'], 'topic': page['title']})
        # A key the form doesn't have names no topic and isn't kept.
        unknown = check_in.clean_place('physical', {'screen': 'question', 'key': 'nope'}, now)
        self.assertNotIn('topic', unknown)
        self.assertNotIn('key', unknown)

    def test_times_are_seconds_ago_on_the_servers_clock(self):
        from apps.mobile_api import check_in
        sid = self._opened()
        self._poll(sid, screen='question', n=5, of=40, idle=170, asking=0)
        self._poll(sid, screen='question', n=5, of=40, idle=185, asking=1, closes_in=25)
        session = CheckInSession.objects.get(pk=sid)
        later = timezone.now() + datetime.timedelta(seconds=10)
        place = check_in.place_json(session, later)
        self.assertEqual((place['heard_ago'], place['idle_for'], place['asking'], place['closes_in']),
                         (10, 195, True, 15))
        much_later = later + datetime.timedelta(minutes=5)
        self.assertEqual(check_in.place_json(session, much_later)['closes_in'], 0)

    def test_what_doesnt_parse_is_ignored_and_the_poll_still_answers(self):
        sid = self._opened()
        self._poll(sid, screen='question', n=2, of=4)
        self._poll(sid, screen='typing', n=3, of=4)
        self.assertEqual(self._stored(sid)['n'], 2)
        self._poll(sid, screen='page', n=9, of=4, idle=-3, closes_in=20)
        stored = self._stored(sid)
        self.assertEqual(stored['screen'], 'page')
        for key in ('n', 'of', 'idle', 'asking', 'closes_in'):
            self.assertNotIn(key, stored)
        # No query string at all (an older iPad): the answer is the same.
        plain = self._kiosk_get('/api/checkin/kiosk/current').json()
        self.assertEqual(plain['session']['id'], sid)
        self.assertEqual(self._poll('not-a-number', screen='page')['session']['id'], sid)

    def test_an_answer_never_travels_in_the_place(self):
        sid = self._opened()
        self._poll(sid, screen='page', n=1, of=4, reason='Cough%20for%20a%20week', phone='2315550199')
        self.assertTrue(set(self._stored(sid)) <= self.ALLOWED)
        self.assertNotIn('Cough', CheckInSession.objects.get(pk=sid).place)

    def test_only_the_form_this_ipad_has_open(self):
        sid = self._opened()
        _, other_token = self._pair('Back hall iPad')
        self._poll(sid, token=other_token, screen='page', n=1, of=4)
        self.assertEqual(self._stored(sid), {})
        self.assertEqual(self._submit(sid).status_code, 200)
        self._poll(sid, screen='page', n=4, of=4)
        self.assertEqual(self._stored(sid), {})

    def test_the_place_goes_away_when_the_form_closes(self):
        sid = self._opened()
        self._poll(sid, screen='review', idle=3)
        self.assertEqual(self._listed()['open'][0]['place']['screen'], 'review')
        self.assertEqual(self._submit(sid).status_code, 200)
        listed = self._listed()
        self.assertEqual(listed['open'], [])
        self.assertNotIn('place', listed['to_review'][0])

    def test_the_poll_never_touches_the_draft_or_the_time_limit(self):
        sid = self._opened()
        saved = {'reason': 'Cough for a week'}
        self.assertEqual(self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid,
                                          {'answers': saved}).status_code, 200)
        before = CheckInSession.objects.get(pk=sid)
        self._poll(sid, screen='page', n=2, of=4, idle=1)
        after = CheckInSession.objects.get(pk=sid)
        self.assertEqual(json.loads(after.answers), saved)
        self.assertEqual(after.kiosk_data, before.kiosk_data)

    # Every change of place is kept (2026-12-11, form metrics step 1).

    def _steps(self, sid):
        from emr.models import CheckInPlaceStep
        return [(s.screen, s.key, s.number, s.count, s.state)
                for s in CheckInPlaceStep.objects.filter(session_id=sid).order_by('id')]

    def test_each_change_of_place_is_kept_as_a_step(self):
        from emr import check_in_forms
        sid = self._opened()
        pages = check_in_forms.FORMS['checkin']['pages']
        first, second = pages[0]['fields'][0]['key'], pages[1]['fields'][0]['key']
        self._poll(sid, screen='page', key=first, n=1, of=4, idle=0)
        self._poll(sid, screen='page', key=first, n=1, of=4, idle=8)     # the same place, seconds later
        self._poll(sid, screen='page', key=first, n=1, of=4, idle=65)    # untouched a minute: quiet
        self._poll(sid, screen='page', key=first, n=1, of=4, idle=2)     # touched again
        self._poll(sid, screen='page', key=second, n=2, of=4, idle=0)
        self._poll(sid, screen='page', key=second, n=2, of=4, idle=185, asking=1, closes_in=25)
        self.assertEqual(self._steps(sid), [
            ('page', first, 1, 4, 'moving'),
            ('page', first, 1, 4, 'quiet'),
            ('page', first, 1, 4, 'moving'),
            ('page', second, 2, 4, 'moving'),
            ('page', second, 2, 4, 'asking'),
        ])
        # The latest place keeps the key, for picking up after a break.
        self.assertEqual(self._stored(sid)['key'], second)

    def test_a_step_never_holds_an_answer_or_a_key_the_form_lacks(self):
        from emr.models import CheckInPlaceStep
        sid = self._opened()
        self._poll(sid, screen='page', key='Cough%20for%20a%20week', n=1, of=4, reason='Cough%20for%20a%20week')
        step = CheckInPlaceStep.objects.get(session_id=sid)
        self.assertEqual((step.key, step.form_key), ('', 'checkin'))
        self.assertNotIn('key', self._stored(sid))

    def test_no_step_for_a_closed_form_or_another_ipad(self):
        sid = self._opened()
        _, other_token = self._pair('Back hall iPad')
        self._poll(sid, token=other_token, screen='page', n=1, of=4)
        self.assertEqual(self._steps(sid), [])
        self.assertEqual(self._submit(sid).status_code, 200)
        self._poll(sid, screen='page', n=4, of=4)
        self.assertEqual(self._steps(sid), [])

    def test_a_step_that_cant_be_kept_never_fails_the_poll(self):
        from unittest import mock
        from emr.models import CheckInPlaceStep
        sid = self._opened()
        with mock.patch.object(CheckInPlaceStep.objects, 'create', side_effect=RuntimeError('db')), \
                self.assertLogs('smallbrain.checkin', level='ERROR'):
            answer = self._poll(sid, screen='page', n=1, of=4)
        self.assertEqual(answer['session']['id'], sid)
        self.assertEqual(self._stored(sid)['screen'], 'page')

    def test_waiting_for_the_date_of_birth_is_a_place_too(self):
        sid = self._sent_ids(['checkin'])[0]
        self._poll(sid, screen='verify', idle=20)
        place = self._listed()['open'][0]['place']
        self.assertEqual((place['screen'], place['idle_for']), ('verify', 20))


class CheckInAwvTests(_HandOffBase):
    """The Medicare wellness questionnaire end to end."""

    MEDS = [{'id': 'oe-1', 'name': 'Atorvastatin', 'dose': '20 mg', 'directions': 'nightly'},
            {'id': 'oe-2', 'name': 'Lisinopril', 'dose': '10 mg', 'directions': 'daily'}]

    def _awv(self, **extra):
        extra.setdefault('meds', self.MEDS)
        extra.setdefault('medicare', True)
        return self._sent_ids(['awv'], client_uuid=extra.pop('client_uuid', 'awv-1'), **extra)[0]

    ANSWERS = {
        'respondent': 'Me, the patient', 'partnership': True, 'general_health': 'Good',
        'med_review': {'items': [{'id': 'oe-1', 'status': 'stopped', 'note': 'muscle aches'},
                                 {'id': 'oe-2', 'status': 'taking'}]},
        'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
        'steadi_1': 'Yes', 'steadi_3': 'Yes', 'steadi_5': 'Yes',
        'tobacco': 'I used to, but I quit', 'auditc_1': 'Never',
        'what_matters': 'Gardening with my grandchildren',
    }
    STEADI_ALL = {'steadi_%d' % i: 'No' for i in range(1, 13)}

    def test_the_lead_in_rides_only_on_the_questions_it_belongs_to(self):
        from emr.check_in_forms import FORMS
        fields = {f['key']: f for p in FORMS['awv']['pages'] for f in p['fields']}
        for key in ['phq9_%d' % i for i in range(1, 10)] + ['steadi_%d' % i for i in range(1, 13)]:
            self.assertTrue(fields[key].get('lead_in'), key)
        self.assertIn('2 weeks', fields['phq9_4']['lead_in'])
        for key in ('lonely_companionship', 'prayer_days', 'stretching_days', 'hearing'):
            self.assertNotIn('lead_in', fields[key], key)
        # The standalone PHQ-9 shows its items under one intro: no lead-in there.
        self.assertFalse(any(f.get('lead_in') for p in FORMS['phq9']['pages'] for f in p['fields']))

    def test_the_medicine_list_reaches_the_ipad_only_after_the_date_of_birth(self):
        sid = self._awv()
        before = self._kiosk_get('/api/checkin/kiosk/current')
        self.assertNotIn(b'Atorvastatin', before.content)
        opened = self._verify(sid).json()['session']
        self.assertEqual([m['name'] for m in opened['meds']], ['Atorvastatin', 'Lisinopril'])
        self.assertEqual(opened['context']['has_meds_list'], True)
        self.assertEqual(opened['context']['minicog'], True)
        self.assertEqual(opened['minicog_words'], ['banana', 'sunrise', 'chair'])

    def test_the_memory_topic_can_be_switched_off(self):
        with override_settings(CHECK_IN_MINICOG_ENABLED=False):
            sid = self._awv(client_uuid='awv-off')
            opened = self._verify(sid).json()['session']
            self.assertEqual((opened['context']['minicog'], opened['minicog_words']), (False, []))

    def test_submitting_files_the_form_and_writes_coded_results(self):
        sid = self._awv()
        self._verify(sid)
        answers = dict(self.STEADI_ALL, **self.ANSWERS)
        response = self._submit(sid, answers=answers)
        self.assertEqual(response.status_code, 200, response.content)
        session = CheckInSession.objects.get(pk=sid)
        rows = {r.key: r for r in CheckInResult.objects.filter(session=session)}
        self.assertEqual(rows['steadi'].value, '4')
        self.assertEqual(rows['depression_screen'].value_code, '428171000124102')
        self.assertEqual((rows['tobacco'].code, rows['tobacco'].value), ('72166-2', 'I used to, but I quit'))
        self.assertEqual(rows['auditc'].value, '0')
        self.assertEqual(rows['what_matters'].code, '81363-4')
        self.assertTrue(all(r.respondent == 'patient' and r.entered_by_id is None for r in rows.values()))
        text = session.document.extracted_text
        self.assertIn('Atorvastatin 20 mg — Stopped (muscle aches)', text)
        self.assertIn('Fall risk (STEADI) 4 (at risk of falling)', text)
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('Medicine list: 1 to go over', review['flags'])
        self.assertEqual(review['respondent'], 'patient')

    def test_a_family_member_answering_is_recorded_on_every_result(self):
        sid = self._awv(meds=[])
        self._verify(sid)
        answers = {'respondent': 'A family member', 'respondent_name': 'Ann (daughter)', 'partnership': True,
                   'phq9_1': 'Not at all', 'phq9_2': 'Not at all', 'safety': True}
        self.assertEqual(self._submit(sid, answers=answers).status_code, 200)
        session = CheckInSession.objects.get(pk=sid)
        self.assertEqual(set(CheckInResult.objects.filter(session=session).values_list('respondent', flat=True)),
                         {'family'})
        self.assertNotIn('safety', json.loads(session.answers))
        self.assertIn('Answered by Ann (daughter)', session.document.extracted_text)

    def test_a_draft_is_kept_offered_back_and_extends_the_time(self):
        sid = self._awv()
        self._verify(sid)
        saved = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid,
                                 {'answers': {'respondent': 'Me, the patient', 'general_health': 'Fair'}})
        self.assertEqual(saved.status_code, 200, saved.content)
        CheckInSession.objects.filter(pk=sid).update(verified_at=timezone.now() - datetime.timedelta(minutes=70))
        current = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(current['draft'], {'respondent': 'Me, the patient', 'general_health': 'Fair'})
        bad = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': {'nope': 1}})
        self.assertEqual(bad.status_code, 400)

    def _draw(self, sid, field='minicog_clock'):
        from PIL import Image
        image = Image.new('RGBA', (60, 60), (0, 0, 0, 0))
        out = io.BytesIO()
        image.save(out, format='PNG')
        return self.kiosk.post('/api/checkin/kiosk/session/%d/drawing/%s' % (sid, field), data={
            'image': SimpleUploadedFile('clock.png', out.getvalue(), content_type='image/png'),
            'strokes': json.dumps([{'t': 0, 'points': [[1, 2], [3, 4]]}]), 'duration_ms': '48000',
            'pause_count': '2'}, **self._auth())

    def test_send_again_starts_the_memory_test_over_rather_than_skipping_it(self):
        with override_settings(CHECK_IN_MINICOG_ENABLED=True):
            sid = self._awv()
            self._verify(sid)
            self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': dict(
                self.ANSWERS, minicog_register={'tries': 1, 'repeated': True, 'shown': False})})
            self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=question&key=minicog_recall&n=40&of=60'
                            % sid)
            self._kiosk_post('/api/checkin/kiosk/session/%d/abandon' % sid)
            again = self._awv(client_uuid='awv-again')
            kiosk = json.loads(CheckInSession.objects.get(pk=again).kiosk_data)
            self.assertEqual(kiosk['resumed']['key'], 'minicog_register')
            self.assertNotEqual(kiosk['minicog_list'], json.loads(
                CheckInSession.objects.get(pk=sid).kiosk_data)['minicog_list'])

    def test_a_pause_in_the_middle_of_the_memory_test_gives_it_again(self):
        with override_settings(CHECK_IN_MINICOG_ENABLED=True):
            sid = self._awv()
            self._verify(sid)
            self.assertEqual(self._draw(sid).status_code, 200)
            self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': dict(
                self.ANSWERS, minicog_register={'tries': 1, 'repeated': True, 'shown': False})})
            self._kiosk_get('/api/checkin/kiosk/current?session=%d&screen=question&key=minicog_clock&n=39&of=60'
                            % sid)
            before = json.loads(CheckInSession.objects.get(pk=sid).kiosk_data)['minicog_list']
            self._login(self.team_nurse)
            self._post('/api/checkin/session/%d/pause' % sid)
            self._post('/api/checkin/session/%d/resume' % sid, {'device_id': self.device_id})
            session = CheckInSession.objects.get(pk=sid)
            kiosk = json.loads(session.kiosk_data)
            self.assertNotIn('minicog_register', json.loads(session.answers))
            self.assertNotIn('minicog_clock', kiosk.get('drawings') or {})
            self.assertNotEqual(kiosk['minicog_list'], before)
            self.assertEqual(kiosk['resume_key'], 'minicog_register')
            self.assertEqual(json.loads(session.answers)['general_health'], 'Good')

    def test_the_mini_cog_with_the_switch_on(self):
        with override_settings(CHECK_IN_MINICOG_ENABLED=True):
            sid = self._awv()
            opened = self._verify(sid).json()['session']
            self.assertEqual(opened['minicog_words'], ['banana', 'sunrise', 'chair'])
            drawn = self._draw(sid)
            self.assertEqual(drawn.status_code, 200, drawn.content)
            ref = drawn.json()['ref']
            answers = dict(self.ANSWERS, minicog_register={'tries': 1, 'repeated': True, 'shown': False},
                           minicog_clock=ref, minicog_recall='banana and chair')
            self.assertEqual(self._submit(sid, answers=dict(answers, minicog_clock='x' * 16)).status_code, 400)
            self.assertEqual(self._submit(sid, answers=answers, client_uuid='sub-2').status_code, 200)
            self._login(self.team_nurse)
            review = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
            self.assertEqual(review['minicog']['suggested_words'], 2)
            self.assertEqual(review['minicog']['clock_seconds'], 48)
            picture = self.client.get('/api/checkin/session/%d/drawing/minicog_clock' % sid)
            self.assertEqual(picture.status_code, 200)
            self._login(self.stranger_nurse)
            self.assertEqual(self.client.get('/api/checkin/session/%d/drawing/minicog_clock' % sid).status_code, 404)
            # The next AWV for this patient uses a different list.
            nxt = self._awv(client_uuid='awv-2')
            self.assertEqual(json.loads(CheckInSession.objects.get(pk=nxt).kiosk_data)['minicog_list'], 2)

    def test_without_a_medicine_list_the_yes_no_question_is_asked(self):
        sid = self._awv(meds=[])
        self._verify(sid)
        answers = dict(self.ANSWERS)
        answers.pop('med_review')
        answers['meds_changed'] = True
        answers['meds_changes'] = 'Started metformin'
        self.assertEqual(self._submit(sid, answers=answers).status_code, 200)
        self.assertIn('Started metformin', CheckInSession.objects.get(pk=sid).document.extracted_text)

    def test_another_ipad_cannot_save_or_draw_on_this_form(self):
        sid = self._awv()
        self._verify(sid)
        _, other = self._pair('Other iPad')
        draft = self._kiosk_post('/api/checkin/kiosk/session/%d/draft' % sid, {'answers': {}}, token=other)
        self.assertEqual(draft.status_code, 404)
        drawn = self.kiosk.post('/api/checkin/kiosk/session/%d/drawing/minicog_clock' % sid,
                                data={'image': SimpleUploadedFile('c.jpg', _jpeg(), content_type='image/jpeg')},
                                **self._auth(other))
        self.assertEqual(drawn.status_code, 404)
        self.assertEqual(self.kiosk.post('/api/checkin/kiosk/session/%d/draft' % sid).status_code, 401)

    def test_switched_off_the_form_is_not_offered(self):
        with override_settings(AWV_FORM_ENABLED=False):
            self._login(self.team_nurse)
            keys = [f['key'] for f in self.client.get('/api/checkin/devices').json()['forms']]
            self.assertNotIn('awv', keys)
            self.assertEqual(self._send_many(['awv']).json()['error'], 'unknown_form')


class CheckInAwvReviewTests(_HandOffBase):
    """What the physician records on review, as coded results. Also the
    dedicated stamp test `StampCoverageSweepTests.MANUAL_TOUCH` names for
    `mobile_check_in_results`."""

    def _submitted_awv(self):
        with override_settings(CHECK_IN_MINICOG_ENABLED=True):
            sid = self._sent_ids(['awv'], client_uuid='awv-r', medicare=True)[0]
            self._verify(sid)
            answers = {'respondent': 'Me, the patient', 'partnership': True,
                       'phq9_1': 'Not at all', 'phq9_2': 'Not at all', 'minicog_recall': 'river'}
            self.assertEqual(self._submit(sid, answers=answers).status_code, 200)
        return sid

    def _results(self, sid, results, user=None):
        self._login(user or self.team_nurse)
        return self._post('/api/checkin/session/%d/results' % sid, {'results': results})

    def test_the_mini_cog_total_is_written_once_clock_and_words_are_in(self):
        sid = self._submitted_awv()
        before = self._stamp()
        self.assertEqual(self._results(sid, {'minicog_clock': 2}).status_code, 200)
        self.assertFalse(CheckInResult.objects.filter(session_id=sid, key='minicog').exists())
        response = self._results(sid, {'minicog_words': 1, 'follow_up': {'cognition': 'recheck'}})
        self.assertEqual(response.status_code, 200)
        live = {r.key: r for r in CheckInResult.objects.filter(session_id=sid, superseded_by__isnull=True)}
        self.assertEqual((live['minicog'].code, live['minicog'].value), ('72233-0', '3'))
        self.assertEqual(live['minicog_list'].value, '1')
        self.assertEqual(live['follow_up.cognition'].value, 'recheck')
        self.assertEqual(live['minicog'].entered_by_id, self.team_nurse.id)
        self.assertNotEqual(self._stamp(), before)

    def test_a_correction_supersedes_the_earlier_entry(self):
        sid = self._submitted_awv()
        self._results(sid, {'minicog_clock': 2, 'minicog_words': 3})
        self._results(sid, {'minicog_clock': 0})
        live = {r.key: r for r in CheckInResult.objects.filter(session_id=sid, superseded_by__isnull=True)}
        self.assertEqual((live['minicog_clock'].value, live['minicog'].value), ('0', '3'))
        self.assertEqual(CheckInResult.objects.filter(session_id=sid, key='minicog').count(), 2)

    def test_bad_entries_and_strangers_are_refused(self):
        sid = self._submitted_awv()
        self.assertEqual(self._results(sid, {'minicog_clock': 1}).json()['error'], 'bad_minicog_clock')
        self.assertEqual(self._results(sid, {'follow_up': {'depression': 'pray'}}).json()['error'], 'bad_follow_up')
        self.assertEqual(self._results(sid, {'minicog_clock': 2}, user=self.stranger_nurse).status_code, 404)

    def test_apply_takes_results_too_and_refuses_bad_ones_before_changing_anything(self):
        sid = self._submitted_awv()
        self._login(self.team_nurse)
        bad = self._post('/api/checkin/session/%d/apply' % sid, {'results': {'minicog_words': 9}})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(CheckInSession.objects.get(pk=sid).status, 'submitted')
        good = self._post('/api/checkin/session/%d/apply' % sid,
                          {'results': {'follow_up': {'depression': 'none_needed'}}})
        self.assertEqual(good.status_code, 200)
        self.assertTrue(CheckInResult.objects.filter(session_id=sid, key='follow_up.depression').exists())


class CheckInPhysicalFormTests(TestCase):
    """The Yearly physical's definition (2026-11-30, SBR1
    PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part A): the wellness form's
    questions under the same keys, values third, GAD-2 then GAD-7, smoking
    history on both forms, and screening questions only at the right age and
    sex."""

    def _forms(self):
        from emr import check_in_forms
        return check_in_forms

    def _fields(self, key):
        forms = self._forms()
        return {f['key']: f for f in forms.fields(forms.form(key))}

    def test_the_topics_are_the_plans_with_values_third(self):
        forms = self._forms()
        self.assertEqual([p['title'] for p in forms.form('physical')['pages']], [
            'Your language', 'How we work together', 'What matters to you', 'Your health', 'About you',
            'Your medicines', 'Your mood', 'Habits', 'Home and life', 'Screenings', 'Planning ahead'])
        values = forms.form('physical')['pages'][2]
        self.assertEqual([f['key'] for f in values['fields']], ['what_matters', 'matters_most'])
        self.assertEqual(values['fields'][0]['code'], {'system': 'LOINC', 'code': '81363-4'})

    def test_every_annual_question_is_carried_unchanged(self):
        """It counts as the PCMH yearly update, like the wellness form."""
        forms = self._forms()
        display_only = {'show_if', 'patient_only', 'flag_if_hidden', 'flag_if_hidden_label', 'code'}
        physical = self._fields('physical')
        for field in forms.fields(forms.form('annual')):
            self.assertIn(field['key'], physical)
            carried = {k: v for k, v in physical[field['key']].items() if k not in display_only}
            original = {k: v for k, v in field.items() if k not in display_only}
            self.assertEqual(carried, original, field['key'])
        self.assertEqual(forms.form('physical')['includes'], ['annual', 'phq9', 'gad7'])

    def test_shared_questions_are_carried_unchanged(self):
        """Same key, same wording as the wellness form and the GAD-7 form,
        so answers line up across forms."""
        display_only = {'show_if', 'patient_only', 'flag_if_hidden', 'flag_if_hidden_label', 'lead_in', 'code'}
        physical, awv, gad7 = self._fields('physical'), self._fields('awv'), self._fields('gad7')
        shared = 0
        for key, field in physical.items():
            for other in (awv, gad7):
                if key in other:
                    shared += 1
                    self.assertEqual({k: v for k, v in field.items() if k not in display_only},
                                     {k: v for k, v in other[key].items() if k not in display_only}, key)
        new = set(physical) - set(awv) - set(gad7)
        where = {k + suffix for k in ('colon_where', 'stool_where', 'mammogram_where', 'cervix_where', 'lung_where')
                 for suffix in ('', '_other')}
        self.assertEqual(new, {'code_status_who', 'colon_screened', 'colon_test', 'colon_when', 'mammogram_last', 'hysterectomy',
                               'cervix_last', 'lung_ct_past_year'} | where)
        self.assertEqual(shared, len(physical) - len(new))
        for key in ['gad7_%d' % i for i in range(1, 8)]:
            self.assertEqual(physical[key]['label'], gad7[key]['label'])

    def test_no_vaccine_sexual_health_or_pregnancy_questions(self):
        words = re.compile(r'vaccin|immuniz|\bshots?\b|\bHIV\b|hepatitis|pregnan|sexually|\bSTI\b|condom|'
                           r'mini-cog|clock|\bfalls?\b|\bfallen\b|hearing|\bdriv|leak', re.I)
        for key, field in self._fields('physical').items():
            if key == 'sexual_orientation':
                continue  # a PCMH demographic, asked on the yearly update
            self.assertIsNone(words.search(field['label'] + ' ' + field.get('help', '')), key)

    def test_screening_questions_follow_age_and_sex(self):
        forms = self._forms()
        physical = forms.form('physical')
        screening = {'colon_screened', 'mammogram_last', 'hysterectomy', 'cervix_last'}

        def shown(age, sex):
            return screening & set(forms.visible(physical, {}, {'age': age, 'sex': sex})[0])

        self.assertEqual(shown(20, 'female'), set())
        self.assertEqual(shown(21, 'female'), {'hysterectomy', 'cervix_last'})
        self.assertEqual(shown(39, 'female'), {'hysterectomy', 'cervix_last'})
        self.assertEqual(shown(40, 'female'), {'mammogram_last', 'hysterectomy', 'cervix_last'})
        self.assertEqual(shown(45, 'female'), {'colon_screened', 'mammogram_last', 'hysterectomy', 'cervix_last'})
        self.assertEqual(shown(66, 'female'), {'colon_screened', 'mammogram_last'})
        self.assertEqual(shown(74, 'female'), {'colon_screened', 'mammogram_last'})
        self.assertEqual(shown(75, 'female'), {'colon_screened'})
        self.assertEqual(shown(76, 'female'), set())
        self.assertEqual(shown(50, 'male'), {'colon_screened'})
        self.assertEqual(shown(30, 'male'), set())
        self.assertEqual(shown(None, 'female'), set())
        self.assertEqual(shown(50, ''), {'colon_screened'})

    def test_screening_questions_have_five_choices_or_fewer(self):
        fields = self._fields('physical')
        for key in ('colon_test', 'colon_when', 'mammogram_last', 'cervix_last'):
            self.assertLessEqual(len(fields[key]['options']), 5, key)
        self.assertEqual(fields['colon_when']['options'][1], '1 to 3 years ago')

    def test_the_colon_follow_ups_and_a_hysterectomy_skip(self):
        forms = self._forms()
        physical = forms.form('physical')
        ctx = {'age': 50, 'sex': 'female'}
        shown, _ = forms.visible(physical, {'colon_screened': True}, ctx)
        self.assertIn('colon_test', shown)
        self.assertIn('colon_when', shown)
        shown, _ = forms.visible(physical, {'colon_screened': False, 'hysterectomy': True}, ctx)
        self.assertNotIn('colon_when', shown)
        self.assertNotIn('cervix_last', shown)
        shown, _ = forms.visible(physical, {'hysterectomy': False}, ctx)
        self.assertIn('cervix_last', shown)

    def test_smoking_history_is_asked_on_both_forms_of_smokers_50_to_80(self):
        forms = self._forms()
        from emr import check_in_awv
        for key in ('awv', 'physical'):
            fields = self._fields(key)
            for expected in check_in_awv.SMOKING_HISTORY:
                self.assertEqual(fields[expected['key']], expected, (key, expected['key']))
            order = [f['key'] for f in forms.fields(forms.form(key))]
            self.assertEqual(order.index('pack_years'), order.index('tobacco_quit') + 1, key)
            self.assertEqual(order.index('quit_year'), order.index('pack_years') + 1, key)

            def shown(age, tobacco):
                answers = {'tobacco': tobacco, 'respondent': 'Me, the patient'}
                return {'pack_years', 'quit_year'} & set(forms.visible(forms.form(key), answers,
                                                                                 {'age': age})[0])

            self.assertEqual(shown(60, 'I used to, but I quit'), {'pack_years', 'quit_year'}, key)
            self.assertEqual(shown(50, 'Yes, every day'), {'pack_years'}, key)
            self.assertEqual(shown(80, 'Yes, some days'), {'pack_years'}, key)
            self.assertEqual(shown(49, 'Yes, every day'), set(), key)
            self.assertEqual(shown(81, 'I used to, but I quit'), set(), key)
            self.assertEqual(shown(60, 'I have never used it'), set(), key)
            self.assertEqual(shown(None, 'Yes, every day'), set(), key)

    def test_the_lung_question_needs_twenty_pack_years(self):
        forms = self._forms()
        physical = forms.form('physical')
        ctx = {'age': 62}
        answers = {'tobacco': 'I used to, but I quit', 'pack_years': 20}
        self.assertIn('lung_ct_past_year', forms.visible(physical, answers, ctx)[0])
        self.assertNotIn('lung_ct_past_year', forms.visible(physical, dict(answers, pack_years=19), ctx)[0])
        # Pack-years from someone too young to be asked them don't count.
        self.assertNotIn('lung_ct_past_year', forms.visible(physical, answers, {'age': 45})[0])
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(physical, dict(answers, quit_year=1900), ctx, partial=True)

    def test_gad2_then_the_rest_of_the_gad7_scored_like_the_phq(self):
        forms = self._forms()
        physical = forms.form('physical')
        calm = {'gad7_1': 'Several days', 'gad7_2': 'Several days'}
        shown, _ = forms.visible(physical, calm)
        self.assertNotIn('gad7_3', shown)
        self.assertEqual([(s['key'], s['total'], s['band']) for s in forms.scores(physical, calm)],
                         [('gad2', 2, 'negative')])
        worried = {'gad7_%d' % i: 'More than half the days' for i in range(1, 8)}
        shown, _ = forms.visible(physical, worried)
        self.assertIn('gad7_7', shown)
        scored = {s['key']: s for s in forms.scores(physical, worried)}
        self.assertEqual((scored['gad2']['total'], scored['gad2']['band']), (4, 'positive'))
        self.assertEqual((scored['gad7']['total'], scored['gad7']['band']), (14, 'moderate'))
        self.assertIn('GAD-2 positive 4 (positive)', forms.flags(physical, worried))
        self.assertIn('GAD-7 anxiety score 14 (moderate)', forms.flags(physical, worried))
        # A positive GAD-2 with the rest unanswered has no GAD-7 total.
        partial = dict(worried)
        del partial['gad7_5']
        self.assertNotIn('gad7', {s['key'] for s in forms.scores(physical, partial)})
        with self.assertRaises(forms.AnswerError):
            forms.clean_answers(physical, dict(partial, partnership=True, phq9_1='Not at all',
                                               phq9_2='Not at all'))

    def test_coded_results(self):
        forms = self._forms()
        physical = forms.form('physical')
        answers = {'phq9_1': 'Not at all', 'phq9_2': 'Several days',
                   'gad7_1': 'Nearly every day', 'gad7_2': 'Several days',
                   'gad7_3': 'Not at all', 'gad7_4': 'Not at all', 'gad7_5': 'Not at all',
                   'gad7_6': 'Not at all', 'gad7_7': 'Several days',
                   'what_matters': 'Coaching my daughter', 'tobacco': 'I used to, but I quit',
                   'pack_years': 25, 'quit_year': 2015}
        rows = {r['key']: r for r in forms.results(physical, answers, {'age': 58})}
        self.assertEqual((rows['phq2']['code'], rows['phq2']['value']), ('55758-7', '1'))
        self.assertEqual(rows['depression_screen']['value_code'], '428171000124102')
        self.assertEqual((rows['gad7']['code'], rows['gad7']['value']), ('70274-6', '5'))
        self.assertNotIn('gad2', rows)  # no confirmed code yet
        self.assertEqual(rows['what_matters']['code'], '81363-4')
        self.assertEqual((rows['pack_years']['code'], rows['pack_years']['value'], rows['pack_years']['unit']),
                         ('8664-5', '25', 'pack-years'))
        self.assertEqual((rows['quit_year']['code'], rows['quit_year']['value']),
                         ('74010-0', '2015'))
        self.assertEqual(rows['tobacco']['code'], '72166-2')

    def test_past_and_family_history_only_on_a_first_physical(self):
        forms = self._forms()
        physical = forms.form('physical')
        shown, _ = forms.visible(physical, {}, {'first_physical': True})
        self.assertIn('past_history', shown)
        self.assertIn('family_history', shown)
        shown, _ = forms.visible(physical, {}, {'first_physical': False, 'first_awv': True})
        self.assertNotIn('past_history', shown)

    def test_the_summaries_say_who_each_wellness_form_is_for(self):
        forms = self._forms()
        listed = {s['key']: s for s in forms.summaries()}
        self.assertEqual((listed['physical']['non_medicare_only'], listed['physical']['min_age'],
                          listed['physical']['medicare_only'], listed['physical']['min_app_build'],
                          listed['physical']['photo']),
                         (True, 18, False, 93, True))
        self.assertEqual((listed['awv']['medicare_only'], listed['awv']['non_medicare_only'],
                          listed['awv']['min_age']), (True, False, None))
        self.assertEqual([k for k in listed if not listed[k]['registration']],
                         ['checkin', 'annual', 'awv', 'physical', 'phq9', 'gad7', 'photo'])


class CheckInPhysicalTests(_HandOffBase):
    """The Yearly physical end to end: who it may be sent for, the context it
    reads, filing and coded results."""

    MEDS = [{'id': 'oe-9', 'name': 'Sertraline', 'dose': '50 mg', 'directions': 'daily'}]

    def _set_patient(self, dob=None, sex=None):
        profile = self.patient.profile
        if dob is not None:
            profile.date_of_birth = timezone.make_aware(datetime.datetime.combine(dob, datetime.time()),
                                                        timezone.get_default_timezone())
        if sex is not None:
            profile.sex = sex
        profile.save()

    def _years_ago(self, years):
        today = timezone.localdate()
        if (today.month, today.day) == (2, 29):
            today = today.replace(day=28)
        return today.replace(year=today.year - years)

    def test_the_wellness_forms_leave_the_visit_questions_to_check_in(self):
        """Owner 2026-12-08: Check-in asks about hospital stays and changed
        medicines at every visit, so Medicare wellness and the Yearly
        physical skip those questions when Check-in goes along or was filled
        in today, and still ask them when sent without it."""
        visit = {'hospital_er': True, 'hospital_er_detail': 'Mercy, the ER, in October',
                 'meds_changed': True, 'meds_changes': 'Stopped metformin'}
        for key in ('awv', 'physical'):
            definition = form_defs.form(key)
            alone = form_defs.visible(definition, visit, {'checkin_today': False, 'has_meds_list': False})[1]
            self.assertEqual(alone, visit, key)
            along = form_defs.visible(definition, visit, {'checkin_today': True, 'has_meds_list': False})[1]
            self.assertEqual(along, {}, key)
        # Check-in keeps them, and now asks what the stay was for.
        checkin = [f['key'] for f in form_defs.fields(form_defs.form('checkin'))]
        for key in ('hospital_er', 'hospital_er_where', 'hospital_er_when', 'hospital_er_why', 'meds_changed',
                    'meds_changes'):
            self.assertIn(key, checkin)

        # The send says whether Check-in goes along or was finished today.
        self._set_patient(dob=self._years_ago(45))
        dob = self._years_ago(45).isoformat()
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=95)
        context = lambda sid: self._verify(sid, dob=dob).json()['session']['context']   # noqa: E731
        # Registration off: Check-in doesn't ask about hospital stays, so the
        # wellness form keeps asking even beside it.
        self.assertFalse(context(self._sent_ids(['checkin', 'physical'], client_uuid='vq-0')[0])['checkin_today'])
        practice = {'practice_name': 'Test Family Practice', 'office_phone': '(555) 010-0100',
                    'practice_fax': '(555) 010-0101', 'physician_name': 'Dr. Test'}
        with override_settings(REGISTRATION_FORMS_ENABLED=True, PRACTICE_INFO=practice):
            self.assertFalse(context(self._sent_ids(['physical'], client_uuid='vq-1')[0])['checkin_today'])
            ids = self._sent_ids(['checkin', 'physical'], client_uuid='vq-2')
            self.assertTrue(context(ids[0])['checkin_today'])
            CheckInSession.objects.filter(pk=ids[0]).update(status='submitted', submitted_at=timezone.now())
            self.assertTrue(context(self._sent_ids(['physical'], client_uuid='vq-3')[0])['checkin_today'])
            # One finished yesterday doesn't count.
            CheckInSession.objects.filter(pk=ids[0]).update(
                submitted_at=timezone.now() - datetime.timedelta(days=1))
            self.assertFalse(context(self._sent_ids(['physical'], client_uuid='vq-4')[0])['checkin_today'])

    def test_the_list_offers_it_with_who_it_is_for(self):
        self._login(self.team_nurse)
        listed = {f['key']: f for f in self.client.get('/api/checkin/devices').json()['forms']}
        self.assertEqual((listed['physical']['non_medicare_only'], listed['physical']['min_age'],
                          listed['physical']['title']), (True, 18, 'Yearly physical'))
        with override_settings(PHYSICAL_FORM_ENABLED=False):
            keys = [f['key'] for f in self.client.get('/api/checkin/devices').json()['forms']]
            self.assertNotIn('physical', keys)
            self.assertEqual(self._send_many(['physical']).json()['error'], 'unknown_form')

    def test_who_it_may_be_sent_for(self):
        cases = [
            (['physical', 'awv'], {}, 'form_conflict'),
            (['physical'], {'medicare': True}, 'form_not_for_medicare'),
            (['physical', 'annual'], {}, 'form_included'),
            (['physical', 'gad7'], {}, 'form_included'),
        ]
        for n, (keys, extra, error) in enumerate(cases):
            response = self._send_many(keys, client_uuid='refused-%d' % n, **extra)
            self.assertEqual((response.status_code, response.json()['error']), (400, error), keys)
        self._set_patient(dob=self._years_ago(17))
        response = self._send_many(['physical'], client_uuid='too-young')
        self.assertEqual((response.status_code, response.json()['error'], response.json()['min_age']),
                         (400, 'form_not_for_age', 18))
        self.assertEqual(CheckInSession.objects.count(), 0)
        # Eighteen today is old enough; so is a chart with no date of birth.
        self._set_patient(dob=self._years_ago(18))
        self.assertEqual(self._send_many(['physical'], client_uuid='eighteen').status_code, 200)
        self.patient.profile.date_of_birth = None
        self.patient.profile.save()
        self.assertEqual(self._send_many(['physical'], client_uuid='no-dob').status_code, 200)
        # An iPad too old for one-a-screen forms is refused it.
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=88)
        self.assertEqual(self._send_many(['physical'], client_uuid='old-ipad').json()['error'], 'update_ipad')

    def test_the_ipad_gets_its_context_and_a_first_physical_asks_history(self):
        self._set_patient(dob=self._years_ago(52), sex='female')
        sid = self._sent_ids(['physical'], client_uuid='p-1', meds=self.MEDS)[0]
        opened = self._verify(sid, dob=self._years_ago(52).isoformat()).json()['session']
        self.assertEqual(opened['form']['key'], 'physical')
        context = opened['context']
        self.assertEqual((context['age'], context['sex'], context['first_physical'], context['has_meds_list']),
                         (52, 'female', True, True))
        self.assertEqual([m['name'] for m in opened['meds']], ['Sertraline'])
        answers = {'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
                   'gad7_1': 'Not at all', 'gad7_2': 'Not at all', 'past_history': 'Appendix out 1990'}
        self.assertEqual(self._submit(sid, answers=answers).status_code, 200)
        self.assertIn('Appendix out 1990', CheckInSession.objects.get(pk=sid).document.extracted_text)
        # The next one is not a first: past history isn't asked, and a stray
        # answer to it is dropped.
        nxt = self._sent_ids(['physical'], client_uuid='p-2')[0]
        opened = self._verify(nxt, dob=self._years_ago(52).isoformat()).json()['session']
        self.assertFalse(opened['context']['first_physical'])
        self.assertEqual(self._submit(nxt, answers=answers, client_uuid='sub-2').status_code, 200)
        self.assertNotIn('past_history', json.loads(CheckInSession.objects.get(pk=nxt).answers))

    def test_eye_and_place_questions_follow_the_chart_and_the_switches(self):
        # SBR1 PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md step 3.
        self._set_patient(dob=self._years_ago(52), sex='female')
        answers = {'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
                   'gad7_1': 'Not at all', 'gad7_2': 'Not at all',
                   'colon_screened': True, 'colon_test': 'Stool test, such as FIT or Cologuard',
                   'colon_when': 'In the past year', 'stool_where': 'Cologuard, by mail',
                   'mammogram_last': '1 to 2 years ago', 'mammogram_where': 'Somewhere else',
                   'mammogram_where_other': '  Lakeshore   Imaging ',
                   'eye_last': 'In the past year', 'eye_doctor': 'Dr. Example Eye Care'}
        dob = self._years_ago(52).isoformat()
        # Off, and no diabetes: neither is asked, and stray answers are dropped.
        sid = self._sent_ids(['physical'], client_uuid='w-1')[0]
        context = self._verify(sid, dob=dob).json()['session']['context']
        self.assertEqual((context['diabetes'], context['ask_where']), (False, False))
        with override_settings(SCREENING_ENABLED=True):
            self.assertEqual(self._submit(sid, answers=answers, client_uuid='ws-1').status_code, 200)
        kept = json.loads(CheckInSession.objects.get(pk=sid).answers)
        self.assertNotIn('eye_last', kept)
        self.assertNotIn('mammogram_where', kept)
        self.assertEqual(ScreeningEvent.objects.get(patient=self.patient, screening='breast').reported_place, '')
        ScreeningEvent.objects.all().delete()
        # On, with a diabetes problem on the chart: both are asked and kept.
        Problem.objects.create(patient=self.patient, problem_name='Diabetes mellitus type 2', icd10_code='E11.9',
                               concept_id='44054006', is_active=True)
        with override_settings(SCREENING_ENABLED=True, SCREENING_DIABETIC_EYE_ENABLED=True,
                               CHECK_IN_ASK_WHERE=True):
            sid = self._sent_ids(['physical'], client_uuid='w-2')[0]
            context = self._verify(sid, dob=dob).json()['session']['context']
            self.assertEqual((context['diabetes'], context['ask_where']), (True, True))
            self.assertEqual(self._submit(sid, answers=answers, client_uuid='ws-2').status_code, 200)
        breast = ScreeningEvent.objects.get(patient=self.patient, screening='breast')
        self.assertEqual(breast.reported_place, 'Lakeshore Imaging')
        stool = ScreeningEvent.objects.get(patient=self.patient, screening='colon')
        self.assertEqual((stool.test_type, stool.reported_place), ('stool_test', 'Cologuard, by mail'))
        eye = ScreeningEvent.objects.get(patient=self.patient, screening='diabetic_eye')
        self.assertEqual((eye.test_type, eye.reported_place, eye.source),
                         ('eye_exam', 'Dr. Example Eye Care', 'patient'))

    def test_submitting_files_the_form_and_writes_coded_results(self):
        self._set_patient(dob=self._years_ago(58), sex='female')
        sid = self._sent_ids(['physical'], client_uuid='p-3', meds=self.MEDS)[0]
        self._verify(sid, dob=self._years_ago(58).isoformat())
        answers = {
            'language': 'English', 'partnership': True,
            'what_matters': 'Hiking with my husband', 'matters_most': ['Being with family and friends',
                                                                       'Hobbies and things I enjoy'],
            'med_review': {'items': [{'id': 'oe-9', 'status': 'taking'}]},
            'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
            'gad7_1': 'More than half the days', 'gad7_2': 'Several days',
            'gad7_3': 'Several days', 'gad7_4': 'Not at all', 'gad7_5': 'Not at all',
            'gad7_6': 'Not at all', 'gad7_7': 'Not at all',
            'tobacco': 'I used to, but I quit', 'pack_years': 30, 'quit_year': 2016,
            'lung_ct_past_year': False, 'colon_screened': True, 'colon_test': 'Colonoscopy',
            'colon_when': '5 to 10 years ago', 'mammogram_last': '1 to 2 years ago', 'hysterectomy': True,
            'cervix_last': 'Never',  # hidden by the hysterectomy answer: dropped
        }
        response = self._submit(sid, answers=answers)
        self.assertEqual(response.status_code, 200, response.content)
        session = CheckInSession.objects.get(pk=sid)
        kept = json.loads(session.answers)
        self.assertNotIn('cervix_last', kept)
        self.assertEqual(kept['colon_when'], '5 to 10 years ago')
        rows = {r.key: r for r in CheckInResult.objects.filter(session=session)}
        self.assertEqual((rows['gad7'].code, rows['gad7'].value), ('70274-6', '4'))
        self.assertEqual((rows['pack_years'].value, rows['quit_year'].value), ('30', '2016'))
        self.assertEqual(rows['what_matters'].value, 'Hiking with my husband')
        self.assertEqual(rows['depression_screen'].value_code, '428171000124102')
        document = session.document
        self.assertTrue(document.document_name.startswith('Yearly physical form '))
        text = document.extracted_text
        self.assertIn('GAD-2: 3 (positive)', text)
        self.assertIn('Have you had a low-dose CT scan of your lungs in the past year?\nNo', text)
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertIn('GAD-2 positive 3 (positive)', review['flags'])
        self.assertEqual(review['form_key'], 'physical')



class CheckInPhotoMidwayTests(_HandOffBase):
    """The face photo midway through both wellness forms (2026-11-30,
    decisions 15 and 23): after "Your medicines", on iPad build 93."""

    def _forms(self):
        from emr import check_in_forms
        return check_in_forms

    def test_both_wellness_forms_ask_for_the_photo_after_the_medicines(self):
        forms = self._forms()
        for key in ('awv', 'physical'):
            definition = forms.form(key)
            self.assertEqual(definition['photo'], {
                'required': False, 'prompt': 'We keep a photo in your chart so everyone here knows you.',
                'after_topic': 'Your medicines'}, key)
            self.assertEqual(definition['min_app_build'], 93, key)
        listed = {s['key']: s for s in forms.summaries()}
        self.assertTrue(listed['awv']['photo'])
        # The check-in form keeps its photo first.
        self.assertNotIn('after_topic', forms.form('checkin')['photo'])

    def test_a_photo_after_a_topic_the_form_lacks_is_refused(self):
        forms = self._forms()
        page = {'title': 'A', 'fields': [{'key': 'a', 'type': 'yesno', 'label': 'A'}]}
        good = {'layout': 'one_per_screen', 'photo': {'required': False, 'prompt': 'p', 'after_topic': 'A'},
                'pages': [page]}
        self.assertEqual(forms.validate_form(good), [])
        self.assertTrue(forms.validate_form(dict(good, photo={'required': False, 'prompt': 'p',
                                                              'after_topic': 'B'})))
        self.assertTrue(forms.validate_form(dict(good, pages=[page, dict(page, fields=[])])))  # two "A"s
        self.assertTrue(forms.validate_form(dict(good, layout=None)))
        self.assertTrue(forms.validate_form(dict(good, photo={'required': False, 'after_topic': 'A'})))

    def test_an_ipad_on_build_92_is_refused_them_but_takes_several_plain_forms(self):
        CheckInDevice.objects.filter(pk=self.device_id).update(app_build=92)
        self.assertEqual(self._send_many(['checkin', 'gad7']).status_code, 200)
        for n, key in enumerate(('awv', 'physical')):
            response = self._send_many([key], client_uuid='old-%d' % n, medicare=key == 'awv')
            self.assertEqual((response.status_code, response.json()['error'], response.json()['min_app_build']),
                             (409, 'update_ipad', 93), key)

    def test_the_photo_taken_midway_is_filed_and_reaches_the_chart_when_ticked(self):
        sid = self._sent_ids(['awv'], client_uuid='awv-photo', medicare=True)[0]
        opened = self._verify(sid).json()['session']
        self.assertEqual(opened['form']['photo']['after_topic'], 'Your medicines')
        self.assertEqual(self._photo(sid).status_code, 200)
        answers = {'respondent': 'Me, the patient', 'partnership': True,
                   'phq9_1': 'Not at all', 'phq9_2': 'Not at all'}
        self.assertEqual(self._submit(sid, answers=answers).status_code, 200)
        self.assertIn('A photo was taken', CheckInSession.objects.get(pk=sid).document.extracted_text)
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertTrue(review['has_photo'])
        response = self._post('/api/checkin/session/%d/apply' % sid, {'photo': True})
        self.assertEqual(response.json()['session']['applied'], ['photo'])
        self.assertIsNotNone(api_views.portrait_version(UserProfile.objects.get(user=self.patient)))

    def test_skipping_the_photo_files_the_form(self):
        sid = self._sent_ids(['physical'], client_uuid='p-photo')[0]
        self._verify(sid)
        answers = {'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
                   'gad7_1': 'Not at all', 'gad7_2': 'Not at all'}
        self.assertEqual(self._submit(sid, answers=answers).status_code, 200)
        self.assertFalse(CheckInSession.objects.get(pk=sid).photo)

    def test_a_photo_taken_at_check_in_is_not_asked_for_again_midway(self):
        """Owner 2026-12-01: with Check-in and the Medicare form together,
        patients were asked for a photo at the start and again midway."""
        ids = self._sent_ids(['checkin', 'awv'], client_uuid='once', medicare=True)
        self._verify(ids[0])
        self.assertEqual(self._photo(ids[0]).status_code, 200)
        self.assertEqual(self._submit(ids[0]).status_code, 200)
        awv = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual((awv['id'], awv['form']['key']), (ids[1], 'awv'))
        self.assertIsNone(awv['form']['photo'])
        # The form itself still asks, in a hand-off with no photo yet.
        self.assertEqual(self._forms().form('awv')['photo']['after_topic'], 'Your medicines')

    def test_a_skipped_check_in_photo_is_asked_for_again_midway(self):
        ids = self._sent_ids(['checkin', 'awv'], client_uuid='skipped', medicare=True)
        self._verify(ids[0])
        self.assertEqual(self._submit(ids[0]).status_code, 200)
        awv = self._kiosk_get('/api/checkin/kiosk/current').json()['session']
        self.assertEqual(awv['form']['photo']['after_topic'], 'Your medicines')

    def test_a_required_photo_is_always_asked(self):
        from apps.mobile_api import check_in
        ids = self._sent_ids(['checkin', 'awv'], client_uuid='required', medicare=True)
        self._verify(ids[0])
        self._photo(ids[0])
        self._submit(ids[0])
        later = CheckInSession.objects.get(pk=ids[1])
        self.assertTrue(check_in._photo_taken_earlier(later, {'photo': {'required': False}}))
        self.assertFalse(check_in._photo_taken_earlier(later, {'photo': {'required': True}}))
        self.assertFalse(check_in._photo_taken_earlier(CheckInSession.objects.get(pk=ids[0]),
                                                       {'photo': {'required': False}}))


@override_settings(CHECK_IN_VALUE_ENABLED=False)
class CheckInValuesTests(_HandOffBase):
    """What matters most to the patient, added on review to My Story
    ("Values") and "Who I am" (2026-11-30, decision 22). Since 2026-12-10
    the answer files itself (`test_check_in_value`); this is the staff tick,
    which is what happens with `CHECK_IN_VALUE_ENABLED` off."""

    PHYSICAL = {'partnership': True, 'phq9_1': 'Not at all', 'phq9_2': 'Not at all',
                'gad7_1': 'Not at all', 'gad7_2': 'Not at all',
                'what_matters': 'Walking my dog\nevery morning',
                'matters_most': ['Being with family and friends', 'Being comfortable, without pain']}

    def _submitted(self, answers=None, form_key='physical', patient=None, client_uuid='v-1'):
        if patient is not None:
            self.patient = patient
        sid = self._sent_ids([form_key], client_uuid=client_uuid, medicare=form_key == 'awv')[0]
        self._verify(sid)
        response = self._submit(sid, answers=self.PHYSICAL if answers is None else answers,
                                client_uuid='sub-' + client_uuid)
        self.assertEqual(response.status_code, 200, response.content)
        return sid

    def _apply(self, sid, values=True, user=None):
        self._login(user or self.team_nurse)
        return self._post('/api/checkin/session/%d/apply' % sid, {'photo': False, 'phone': False,
                                                                  'email': False, 'values': values})

    def _day(self):
        today = timezone.localdate()
        return '%d/%d/%d' % (today.month, today.day, today.year)

    def _summary(self, patient=None):
        return UserProfile.objects.get(user=patient or self.patient).summary

    def _set_summary(self, text, patient=None):
        UserProfile.objects.filter(user=patient or self.patient).update(summary=text)

    def test_the_review_shows_what_would_be_added(self):
        self._submitted()
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions?patient_id=%d' % self.patient.id).json()['to_review'][0]
        self.assertEqual(review['values'], {
            'what_matters': 'Walking my dog\nevery morning',
            'matters_most': ['Being with family and friends', 'Being comfortable, without pain'],
            'line': 'What matters to me (%s): Walking my dog every morning. Most important to me: '
                    'Being with family and friends; Being comfortable, without pain' % self._day()})

    def test_applying_adds_a_shared_values_section_and_a_who_i_am_line(self):
        self._set_summary('Retired teacher.\nLoves fishing.')
        sid = self._submitted()
        before = self._stamp()
        response = self._apply(sid)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['session']['applied'], ['values'])
        self.assertNotEqual(self._stamp(), before)
        self.assertEqual(self._summary(), 'Retired teacher.\nLoves fishing.\nWhat matters to me (%s): Walking my '
                                          'dog every morning. Most important to me: Being with family and friends; '
                                          'Being comfortable, without pain' % self._day())
        tab = MyStoryTab.objects.get(name='Values')
        # Shared like Social History, in the chart physician's name, so every
        # chart of theirs shows it; the reviewer authors the entries.
        self.assertEqual((tab.is_all, tab.private, tab.author_id), (True, False, self.attending.id))
        components = {c.name: c for c in tab.my_story_tab_components.all()}
        self.assertEqual(sorted(components), ['Most important to me', 'What matters most to me'])
        self.assertTrue(all(c.is_all and not c.private for c in components.values()))
        entries = {e.component.name: e for e in MyStoryTextComponentEntry.objects.filter(patient=self.patient)}
        self.assertEqual(entries['What matters most to me'].text, 'Walking my dog\nevery morning')
        self.assertEqual(entries['Most important to me'].text,
                         'Being with family and friends; Being comfortable, without pain')
        self.assertTrue(all(e.author_id == self.team_nurse.id for e in entries.values()))
        # The app's ordinary My Story pull brings it, last.
        self._login(self.attending)
        story = self.client.get('/my_story/%d/get_my_story' % self.patient.id).json()['info']
        self.assertEqual(story[-1]['name'], 'Values')
        texts = [e['text'] for c in story[-1]['my_story_tab_components'] for e in c['text_component_entries']]
        self.assertIn('Walking my dog\nevery morning', texts)

    def test_a_newer_form_replaces_the_line_where_it_was(self):
        self._set_summary('Line one\nWhat matters to me (1/2/2025): Sailing\nLine three\n')
        self._apply(self._submitted(answers=dict(self.PHYSICAL, matters_most=[])))
        self.assertEqual(self._summary(), 'Line one\nWhat matters to me (%s): Walking my dog every morning\n'
                                          'Line three\n' % self._day())

    def test_an_older_form_leaves_a_newer_line(self):
        later = timezone.localdate() + datetime.timedelta(days=30)
        text = 'What matters to me (%d/%d/%d): Grandchildren' % (later.month, later.day, later.year)
        self._set_summary(text)
        response = self._apply(self._submitted())
        self.assertEqual(response.json()['session']['applied'], ['values'])
        self.assertEqual(self._summary(), text)
        self.assertTrue(MyStoryTextComponentEntry.objects.filter(patient=self.patient).exists())

    def test_another_chart_of_the_same_physician_uses_the_same_section(self):
        self._apply(self._submitted())
        second = User.objects.create_user(username='pt_c', password='x', first_name='Ada', last_name='Moss')
        UserProfile.objects.create(user=second, role='patient', date_of_birth=timezone.make_aware(
            datetime.datetime(1970, 5, 6), timezone.get_default_timezone()))
        PatientController.objects.create(patient=second, physician=self.attending)
        self.patient = second
        sid = self._sent_ids(['physical'], client_uuid='v-2')[0]
        self._verify(sid, dob='1970-05-06')
        self._submit(sid, answers=dict(self.PHYSICAL, what_matters='Quilting'), client_uuid='sub-v-2')
        self._apply(sid)
        self.assertEqual(MyStoryTab.objects.filter(name='Values').count(), 1)
        self.assertEqual(MyStoryTextComponent.objects.filter(tab__name='Values').count(), 2)
        self._login(self.attending)
        story = self.client.get('/my_story/%d/get_my_story' % second.id).json()['info']
        texts = [e['text'] for c in story[-1]['my_story_tab_components'] for e in c['text_component_entries']]
        self.assertIn('Quilting', texts)
        self.assertNotIn('Walking my dog\nevery morning', texts)  # entries are each chart's own

    def test_a_chart_with_no_physician_gets_a_section_of_its_own(self):
        sid = self._submitted()
        PatientController.objects.filter(patient=self.patient).delete()
        # The team nurse can't open the chart now; an admin can.
        response = self._apply(sid, user=self.admin_user)
        self.assertEqual(response.status_code, 200, response.content)
        tab = MyStoryTab.objects.get(name='Values')
        self.assertEqual((tab.is_all, tab.patient_id, tab.author_id), (False, self.patient.id, self.admin_user.id))

    def test_unticked_or_unanswered_adds_nothing(self):
        self._set_summary('Kept as is')
        response = self._apply(self._submitted(), values=False)
        self.assertEqual(response.json()['session']['applied'], [])
        blank = dict(self.PHYSICAL)
        del blank['what_matters'], blank['matters_most']
        response = self._apply(self._submitted(answers=blank, client_uuid='v-3'))
        self.assertEqual(response.json()['session']['applied'], [])
        self.assertEqual(self._summary(), 'Kept as is')
        self.assertFalse(MyStoryTab.objects.filter(name='Values').exists())
        self._login(self.team_nurse)
        review = self.client.get('/api/checkin/sessions').json()
        self.assertEqual(review['to_review'], [])

    def test_the_medicare_wellness_form_adds_its_values_too(self):
        answers = {'respondent': 'Me, the patient', 'partnership': True, 'phq9_1': 'Not at all',
                   'phq9_2': 'Not at all', 'matters_most': ['Staying in my own home']}
        response = self._apply(self._submitted(answers=answers, form_key='awv', client_uuid='v-awv'))
        self.assertEqual(response.json()['session']['applied'], ['values'])
        self.assertEqual(self._summary(), 'What matters to me (%s): Most important to me: Staying in my own home'
                         % self._day())
        self.assertEqual(MyStoryTextComponentEntry.objects.get(patient=self.patient).text, 'Staying in my own home')

    def test_a_form_without_values_questions_ignores_the_tick(self):
        sid = self._sent_ids(['checkin'], client_uuid='v-checkin')[0]
        self._verify(sid)
        self._submit(sid, client_uuid='sub-v-checkin')
        response = self._apply(sid)
        self.assertEqual(response.json()['session']['applied'], [])
        self._login(self.team_nurse)
        self.assertFalse(MyStoryTab.objects.exists())


class UserPortraitUploadTests(_RBACTestBase):
    """POST /api/user/<id>/portrait (2026-11-21): a new profile photo from the
    app's Settings → Edit Profile. The person themself, an admin, or staff for
    a patient whose chart they can open; everyone else a JSON 404 (never 403,
    which the app reads as signed out). The photo
    is re-encoded, a patient's chart stamp moves, and the photo it replaces is
    kept in PortraitHistory (source `app`). This is also the dedicated stamp
    test `StampCoverageSweepTests.MANUAL_TOUCH` names."""

    def setUp(self):
        super().setUp()
        import shutil
        import tempfile
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)

    def _login(self, user, password='top_secret'):
        self.client.logout()
        self.assertTrue(self.client.login(username=user.username, password=password))

    def _upload(self, user_id, data=None, name='p.jpg'):
        return self.client.post('/api/user/%d/portrait' % user_id, data={
            'file': SimpleUploadedFile(name, data if data is not None else _jpeg(), content_type='image/jpeg')})

    def _stamp(self, user):
        row = PatientMutationStamp.objects.filter(patient=user).first()
        return row.last_mutation_at if row else None

    def _stored(self, user):
        from PIL import Image
        profile = UserProfile.objects.get(user=user)
        with profile.portrait_image.open('rb') as handle:
            data = handle.read()
        return data, Image.open(io.BytesIO(data))

    def test_a_patient_changes_their_own_photo(self):
        self._login(self.patient, password='x')
        response = self._upload(self.patient.id)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        profile = UserProfile.objects.get(user=self.patient)
        self.assertTrue(body['success'])
        self.assertEqual(body['portrait_version'], api_views.portrait_version(profile))
        self.assertIsNotNone(body['portrait_version'])
        self.assertIn('portrait-', profile.portrait_image.name)
        self.assertNotIn('pt_a', profile.portrait_image.name)
        self.assertEqual(self._stored(self.patient)[1].format, 'JPEG')

    def test_staff_change_their_own_photo_and_no_chart_is_stamped(self):
        self._login(self.team_nurse)
        response = self._upload(self.team_nurse.id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNotNone(api_views.portrait_version(UserProfile.objects.get(user=self.team_nurse)))
        self.assertFalse(PatientMutationStamp.objects.exists())

    def test_an_admin_changes_anyones_photo_and_it_is_logged(self):
        self._login(self.admin_user)
        with self.assertLogs('smallbrain.profile_edits', level='INFO') as logs:
            response = self._upload(self.patient.id)
        self.assertEqual(response.status_code, 200, response.content)
        line = json.loads(logs.records[0].getMessage())
        self.assertEqual((line['fields'], line['editor_id'], line['target_user_id'], line['source']),
                         (['portrait_image'], self.admin_user.id, self.patient.id, 'app'))

    def test_a_self_change_is_not_logged_as_someone_elses_edit(self):
        self._login(self.patient, password='x')
        with mock.patch.object(logging.getLogger('smallbrain.profile_edits'), 'info') as info:
            self._upload(self.patient.id)
        info.assert_not_called()

    def test_staff_who_can_open_the_chart_change_a_patients_photo(self):
        # Owner decision 2026-11-21: as check-in already allowed.
        self._login(self.team_nurse)
        with self.assertLogs('smallbrain.profile_edits', level='INFO') as logs:
            first = self._upload(self.patient.id)
        self.assertEqual(first.status_code, 200, first.content)
        line = json.loads(logs.records[0].getMessage())
        self.assertEqual((line['editor_id'], line['editor_role'], line['target_user_id']),
                         (self.team_nurse.id, 'nurse', self.patient.id))
        self.assertIsNotNone(self._stamp(self.patient))
        self._login(self.attending)
        second = self._upload(self.patient.id, _jpeg(color=(1, 2, 3)))
        self.assertEqual(second.status_code, 200, second.content)
        row = PortraitHistory.objects.get()
        self.assertEqual((row.replaced_by, row.source), (self.attending, PortraitHistory.SOURCE_APP))

    def test_everyone_else_gets_a_json_404_and_nothing_changes(self):
        before = UserProfile.objects.get(user=self.patient).portrait_image.name
        # Staff who can't open the chart, and another patient.
        for user in (self.stranger_doc, self.stranger_nurse, self.other_patient, self.no_profile):
            self._login(user)
            response = self._upload(self.patient.id)
            self.assertEqual(response.status_code, 404, user.username)
            self.assertEqual(response.json()['error'], 'not_found')
        self._login(self.admin_user)
        self.assertEqual(self._upload(999999).json()['error'], 'not_found')
        self.assertEqual(UserProfile.objects.get(user=self.patient).portrait_image.name, before)
        self.assertFalse(PortraitHistory.objects.exists())
        self.assertIsNone(self._stamp(self.patient))

    def test_staff_may_not_change_another_staff_members_photo(self):
        # Chart access is about patients; a colleague's or an admin's photo
        # stays theirs (or an admin's) to change.
        self._login(self.team_nurse)
        for target in (self.attending, self.admin_user):
            response = self._upload(target.id)
            self.assertEqual(response.status_code, 404, target.username)
            self.assertIsNone(api_views.portrait_version(UserProfile.objects.get(user=target)))

    def test_signed_out_and_wrong_method_change_nothing(self):
        self.client.logout()
        self.assertNotEqual(self._upload(self.patient.id).status_code, 200)
        self._login(self.patient, password='x')
        self.assertEqual(self.client.get('/api/user/%d/portrait' % self.patient.id).status_code, 405)
        self.assertIsNone(api_views.portrait_version(UserProfile.objects.get(user=self.patient)))

    def test_not_an_image_no_file_and_too_large_are_refused(self):
        from apps.mobile_api import check_in
        self._login(self.patient, password='x')
        self.assertEqual(self._upload(self.patient.id, b'not a jpeg').json()['error'], 'not_an_image')
        missing = self.client.post('/api/user/%d/portrait' % self.patient.id, data={})
        self.assertEqual((missing.status_code, missing.json()['error']), (400, 'no_file'))
        with mock.patch.object(check_in, 'PHOTO_MAX_BYTES', 10):
            self.assertEqual(self._upload(self.patient.id).json()['error'], 'too_large')
        self.assertIsNone(api_views.portrait_version(UserProfile.objects.get(user=self.patient)))

    def test_the_photo_is_re_encoded_upright_small_and_without_metadata(self):
        self._login(self.patient, password='x')
        # Orientation 6 = the camera was turned; the stored photo is upright.
        self._upload(self.patient.id, _jpeg(40, 30, orientation=6))
        _, image = self._stored(self.patient)
        self.assertEqual(image.size, (30, 40))
        self.assertNotIn(0x0112, image.getexif())
        self._upload(self.patient.id, _jpeg(2400, 1600))
        self.assertEqual(self._stored(self.patient)[1].size, (1200, 800))

    def test_a_patients_chart_stamp_moves(self):
        self._login(self.patient, password='x')
        self._upload(self.patient.id)
        first = self._stamp(self.patient)
        self.assertIsNotNone(first)
        self._login(self.admin_user)
        self._upload(self.patient.id, _jpeg(color=(1, 2, 3)))
        self.assertGreater(self._stamp(self.patient), first)

    def test_the_photo_it_replaces_is_kept(self):
        self._login(self.patient, password='x')
        self._upload(self.patient.id)
        # The first photo replaced only the default avatar: nothing to keep.
        self.assertFalse(PortraitHistory.objects.exists())
        name_one = UserProfile.objects.get(user=self.patient).portrait_image.name
        bytes_one = self._stored(self.patient)[0]
        self._login(self.admin_user)
        response = self._upload(self.patient.id, _jpeg(color=(1, 2, 3)))
        row = PortraitHistory.objects.get()
        self.assertEqual((row.user, row.original_name, row.replaced_by, row.source),
                         (self.patient, name_one, self.admin_user, PortraitHistory.SOURCE_APP))
        with row.image.open('rb') as kept:
            self.assertEqual(kept.read(), bytes_one)
        # The new photo is a different object, and its version changed.
        profile = UserProfile.objects.get(user=self.patient)
        self.assertNotEqual(profile.portrait_image.name, name_one)
        self.assertEqual(response.json()['portrait_version'], api_views.portrait_version(profile))


class SimplePdfTests(TestCase):

    def test_long_text_wraps_onto_more_pages_and_escapes_parentheses(self):
        from emr import simple_pdf
        doc = simple_pdf.Document()
        for i in range(120):
            doc.text('Line %d (with parentheses) and a back\\slash ' % i + 'word ' * 30)
        pdf = doc.render()
        self.assertGreater(pdf.count(b'/Type /Page '), 3)
        self.assertIn(b'\\(with parentheses\\)', pdf)
        self.assertTrue(pdf.rstrip().endswith(b'%%EOF'))

    def test_every_line_fits_the_page(self):
        from emr import simple_pdf
        width = simple_pdf.PAGE_W - 2 * simple_pdf.MARGIN
        for line in simple_pdf.wrap('W' * 400 + ' short ' + 'm' * 90, 11, width, bold=True):
            self.assertLessEqual(simple_pdf.text_width(line, 11, True), width)


# ---------------------------------------------------------------------------
# The Office list (2026-11-18): apps/mobile_api/office.py
# ---------------------------------------------------------------------------

class _OfficeBase(_FaxReviewBase):
    """A fax in the attending's pool (from `_FaxReviewBase`), plus a
    secretary on nobody's team: everyone on staff sees Office."""

    def setUp(self):
        super().setUp()
        self.secretary = User.objects.create_user(
            username='sec_c', password='top_secret', email='s@x.com', first_name='Kelly', last_name='Moss')
        UserProfile.objects.create(user=self.secretary, role='secretary')
        self.attending.first_name, self.attending.last_name = 'James', 'Ryan'
        self.attending.save()

    def _office(self, action, body=None, doc=None, method='post'):
        url = f'/api/office/document/{(doc or self.doc).id}' + (f'/{action}' if action else '')
        call = getattr(self.client, method)
        return call(url, data=json.dumps(body or {}), content_type='application/json')

    def _move_in(self, **body):
        return self._office('move-in', body)

    def _list(self):
        return self.client.get('/api/office/documents').json()

    def _row(self, doc=None):
        rows = [d for d in self._list()['documents'] if d['id'] == (doc or self.doc).id]
        return rows[0] if rows else None



class DocumentUndoDeleteTests(_OfficeBase):
    """Undo for the last deleted PDF (owner ask 2026-12-05): every delete
    holds the document instead of destroying it, and
    POST /api/document/undo-delete brings the caller's last one back."""

    def _undo(self, body=None):
        return self.client.post('/api/document/undo-delete', data=json.dumps(body or {}),
                                content_type='application/json')

    def _delete_from_chart(self, doc=None):
        return self.client.delete(f'/api/patient/{self.patient.id}/document/{(doc or self.doc).id}')

    def _stored(self, doc=None):
        from django.core.files.storage import default_storage
        (doc or self.doc).refresh_from_db()
        return default_storage.exists((doc or self.doc).document.name)

    def _second_pool_document(self):
        from django.core.files.base import ContentFile
        return Document.objects.create(document=ContentFile(b'%PDF-1.4 second', name='b.pdf'),
                                       document_name='Second', author=self.attending, team=self.attending)

    def test_a_chart_document_comes_back_with_its_links_and_its_review(self):
        from emr.models import DeletedDocument, DocumentReview
        self._prepared()
        before = self._stamp()
        self.assertEqual(self._delete_from_chart().status_code, 200)
        # Gone from the chart, the queue and its problem; the row and file kept.
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id), (None, None))
        self.assertFalse(DocumentProblem.objects.filter(document=self.doc).exists())
        self.assertEqual(DocumentReview.objects.get(document=self.doc).state, 'deleted')
        self.assertEqual(self.client.get('/api/fax/reviews').json()['queue'], [])
        self.assertFalse(self.client.get(f'/api/patient/{self.patient.id}/document-reviews').json().get('reviews'))
        self.assertTrue(self._stored())
        self.assertTrue(ProblemActivity.objects.filter(problem=self.problem, activity='Removed document: CMP').exists())
        held = self.client.get('/api/document/undo-delete').json()['held']
        self.assertEqual((held['document_id'], held['origin'], held['patient_id']),
                         (self.doc.id, 'chart', self.patient.id))

        response = self._undo({'document_id': self.doc.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()['origin'], response.json()['patient_id']), ('chart', self.patient.id))
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.patient_id, self.patient.id)
        self.assertTrue(DocumentProblem.objects.filter(document=self.doc, problem=self.problem).exists())
        self.assertEqual(DocumentReview.objects.get(document=self.doc).state, 'ready')
        self.assertEqual([r['document_id'] for r in self.client.get('/api/fax/reviews').json()['queue']], [self.doc.id])
        self.assertTrue(ProblemActivity.objects.filter(problem=self.problem, activity='Restored document: CMP').exists())
        self.assertFalse(DeletedDocument.objects.exists())
        self.assertGreater(self._stamp(), before)
        # Nothing left to undo.
        self.assertEqual(self._undo().status_code, 404)

    def test_a_todo_link_comes_back(self):
        self._prepared()
        self._post('approve', {'next_step': 'nothing_to_tell'})
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=self.order).exists())
        self._delete_from_chart()
        self.assertFalse(DocumentTodo.objects.filter(document=self.doc).exists())
        self.assertEqual(self._undo().status_code, 200)
        self.assertTrue(DocumentTodo.objects.filter(document=self.doc, todo=self.order).exists())
        self.assertTrue(TodoActivity.objects.filter(todo=self.order, activity='Restored document: CMP').exists())
        self.assertEqual(self._review().state, 'approved')

    def test_a_pool_document_goes_back_to_its_pool(self):
        self._login(self.team_nurse)
        self.assertEqual(self.client.delete(f'/api/team/unassigned-document/{self.doc.id}').status_code, 200)
        listed = [d['id'] for d in self.client.get('/api/team/unassigned-documents/list').json().get('documents', [])]
        self.assertNotIn(self.doc.id, listed)
        self.assertTrue(self._stored())
        response = self._undo()
        self.assertEqual((response.status_code, response.json()['origin'], response.json()['team_id']),
                         (200, 'pool', self.attending.id))
        listed = [d['id'] for d in self.client.get('/api/team/unassigned-documents/list').json().get('documents', [])]
        self.assertIn(self.doc.id, listed)

    def test_an_office_document_comes_back_with_its_hand_offs(self):
        from emr.models import OfficeDocument, OfficeHandoff
        self._login(self.team_nurse)
        self._move_in(note='Audit', hand_to=[self.secretary.id], hand_note='Fill page 2')
        self.assertEqual(self._office('', method='delete').status_code, 200)
        self.assertIsNone(self._row())
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())
        self.assertTrue(self._stored())
        self.assertEqual(self._undo().status_code, 200)
        row = self._row()
        self.assertEqual((row['note'], [h['name'] for h in row['handoffs']]), ('Audit', ['Kelly Moss']))
        self.assertEqual(OfficeHandoff.objects.get(document=self.doc).note, 'Fill page 2')

    def test_only_the_last_deleted_document_can_come_back(self):
        from emr.models import DeletedDocument
        second = self._second_pool_document()
        self._login(self.team_nurse)
        first_file = self.doc.document.name
        self.client.delete(f'/api/team/unassigned-document/{self.doc.id}')
        with self.captureOnCommitCallbacks(execute=True):
            self.client.delete(f'/api/team/unassigned-document/{second.id}')
        # The first is gone for good, file and all.
        from django.core.files.storage import default_storage
        self.assertFalse(Document.objects.filter(id=self.doc.id).exists())
        self.assertFalse(default_storage.exists(first_file))
        self.assertEqual(list(DeletedDocument.objects.values_list('document_id', flat=True)), [second.id])
        # Asking for the first by id brings back nothing, never the second.
        self.assertEqual(self._undo({'document_id': self.doc.id}).status_code, 404)
        self.assertEqual(self._undo().json()['document_id'], second.id)

    def test_nobody_else_can_undo_it(self):
        self._login(self.team_nurse)
        self.client.delete(f'/api/team/unassigned-document/{self.doc.id}')
        self.client.logout()
        for user in (self.attending, self.secretary, self.stranger_nurse):
            self._login(user)
            self.assertIsNone(self.client.get('/api/document/undo-delete').json()['held'])
            response = self._undo({'document_id': self.doc.id})
            self.assertEqual((response.status_code, response.json()['error']), (404, 'nothing_to_restore'))
            self.client.logout()
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.team_id)

    def test_one_persons_delete_never_purges_anothers(self):
        second = self._second_pool_document()
        self._login(self.team_nurse)
        self.client.delete(f'/api/team/unassigned-document/{self.doc.id}')
        self.client.logout()
        self._login(self.attending)
        self.client.delete(f'/api/team/unassigned-document/{second.id}')
        self.assertTrue(Document.objects.filter(id=self.doc.id).exists())
        self.assertEqual(self._undo().json()['document_id'], second.id)

    def test_the_undo_time_runs_out(self):
        from emr import document_trash
        from emr.models import DeletedDocument
        self._login(self.team_nurse)
        self.client.delete(f'/api/team/unassigned-document/{self.doc.id}')
        name = self.doc.document.name
        DeletedDocument.objects.update(
            deleted_at=timezone.now() - datetime.timedelta(hours=document_trash.HOLD_HOURS + 1))
        self.assertIsNone(self.client.get('/api/document/undo-delete').json()['held'])
        self.assertEqual(self._undo().status_code, 404)
        from django.core.management import call_command
        from io import StringIO
        out = StringIO()
        call_command('purge_deleted_documents', stdout=out)
        self.assertIn('past their time: 1, purged: 0 (dry run)', out.getvalue())
        self.assertTrue(Document.objects.filter(id=self.doc.id).exists())
        with self.captureOnCommitCallbacks(execute=True):
            call_command('purge_deleted_documents', '--apply', stdout=out)
        from django.core.files.storage import default_storage
        self.assertFalse(Document.objects.filter(id=self.doc.id).exists())
        self.assertFalse(default_storage.exists(name))

    def test_a_repeated_delete_is_still_a_success_and_holds_nothing_new(self):
        from emr.models import DeletedDocument
        self._prepared()
        self.assertEqual(self._delete_from_chart().status_code, 200)
        self.assertEqual(self._delete_from_chart().status_code, 200)
        self.assertEqual(DeletedDocument.objects.count(), 1)

    def test_a_held_fax_is_never_imported_again(self):
        # The importer skips a fax whose row has imported_on; a held
        # document keeps its InboundFax row pointing at it either way.
        self._login(self.team_nurse)
        self.client.delete(f'/api/team/unassigned-document/{self.doc.id}')
        self.assertTrue(Document.objects.filter(id=self.doc.id, patient__isnull=True, team__isnull=True).exists())

    def test_signed_out_is_not_served(self):
        self.assertIn(self._undo().status_code, (302, 401))


class OfficeListTests(_OfficeBase):
    """GET /api/office/documents."""

    def test_every_staff_member_sees_office_and_a_patient_does_not(self):
        self._login(self.team_nurse)
        self.assertEqual(self._move_in(note='Audit request').status_code, 200)
        self.client.logout()
        for user in (self.secretary, self.stranger_nurse, self.stranger_doc, self.admin_user):
            self._login(user)
            body = self._list()
            self.assertTrue(body['enabled'])
            self.assertEqual([d['id'] for d in body['documents']], [self.doc.id], user.username)
            self.client.logout()
        self._login(self.patient)
        self.assertEqual(self.client.get('/api/office/documents').status_code, 404)

    def test_a_row_says_where_it_came_from_and_who_moved_it(self):
        self._login(self.team_nurse)
        self._move_in(note='Audit request')
        row = self._row()
        self.assertEqual((row['document_name'], row['source'], row['moved_by_name'], row['note'], row['team_id']),
                         ('Fax from NMRL', 'pool', 'Amy Stone', 'Audit request', self.attending.id))
        self.assertTrue(row['file_path'])
        self.assertEqual((row['handoffs'], row['faxes'], row['edited']), ([], [], False))

    def test_people_are_the_active_staff(self):
        self.stranger_nurse.is_active = False
        self.stranger_nurse.save()
        self._login(self.secretary)
        names = [p['name'] for p in self._list()['people']]
        self.assertIn('Kelly Moss', names)
        self.assertIn('Amy Stone', names)
        self.assertNotIn('nurse_b', names)
        self.assertNotIn('Nora Vance', names)

    def test_switched_off(self):
        self._login(self.team_nurse)
        with override_settings(OFFICE_ENABLED=False):
            self.assertEqual(self._list(), {'success': True, 'enabled': False})
            self.assertEqual(self._move_in().status_code, 503)


class OfficeMoveInTests(_OfficeBase):
    """POST /api/office/document/<id>/move-in — from the pool, or off a chart
    while the fax is in review. Taking a document off a chart moves that
    chart's stamp (the URL carries the document, not the patient)."""

    def test_from_the_pool_it_leaves_the_pool_list(self):
        from emr.models import OfficeDocument
        self._login(self.team_nurse)
        self.assertEqual(self._move_in(note='Not for a chart').status_code, 200)
        self.assertEqual(self.client.get('/api/team/unassigned-documents/list').json()['documents'], [])
        office = OfficeDocument.objects.get(document=self.doc)
        self.assertEqual((office.source, office.moved_by_id, office.note), ('pool', self.team_nurse.id, 'Not for a chart'))
        self.assertIsNone(self._stamp())

    def test_the_callers_hold_is_let_go_and_someone_elses_refuses(self):
        self.doc.claimed_by, self.doc.claimed_at = self.attending, timezone.now()
        self.doc.save()
        self._login(self.team_nurse)
        response = self._move_in()
        self.assertEqual((response.status_code, response.json()['error']), (409, 'already_claimed'))
        self.client.logout()
        self._login(self.attending)
        self.assertEqual(self._move_in().status_code, 200)
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.claimed_by_id)

    def test_off_the_physicians_queue_it_leaves_the_chart_and_stamps_it(self):
        from emr.models import OfficeDocument
        self._prepared()
        before = self._stamp()
        self.assertEqual(self._move_in(note='Belongs to the office').status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id), (None, self.attending.id))
        self.assertTrue(ProblemActivity.objects.filter(
            problem=self.problem, activity='Removed document: CMP').exists())
        self.assertEqual(OfficeDocument.objects.get(document=self.doc).source, 'queue')
        self.assertEqual((self._review().state, self._review().order_todo_id), ('new', None))
        after = self._stamp()
        self.assertTrue(after is not None and (before is None or after > before))

    def test_a_fax_sent_back_is_recorded_as_returned(self):
        from emr.models import OfficeDocument
        self._prepared()
        self._post('send-back', {'note': 'wrong patient'})
        self.client.logout()
        self._login(self.team_nurse)
        self.assertEqual(self._move_in().status_code, 200)
        self.assertEqual(OfficeDocument.objects.get(document=self.doc).source, 'returned')
        self.assertEqual(self._review().returned_note, '')

    def test_an_approved_fax_is_refused(self):
        self._prepared()
        self._post('approve', {'next_step': 'nothing_to_tell'})
        response = self._move_in()
        self.assertEqual((response.status_code, response.json()['error']), (409, 'already_approved'))

    def test_a_chart_document_filed_the_old_way_is_refused(self):
        self.doc.patient, self.doc.team = self.patient, None
        self.doc.save()
        self._login(self.attending)
        response = self._move_in()
        self.assertEqual((response.status_code, response.json()['error']), (409, 'not_in_review'))

    def test_moving_it_again_answers_already(self):
        self._login(self.team_nurse)
        self._move_in()
        self.client.logout()
        self._login(self.secretary)
        response = self._move_in()
        self.assertEqual((response.status_code, response.json()['already']), (200, True))

    def test_someone_who_cannot_reach_the_pool_is_refused(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self._move_in().status_code, 404)
        self.client.logout()
        self._login(self.patient)
        self.assertEqual(self._move_in().status_code, 404)

    def test_handed_to_people_in_the_same_step(self):
        self._login(self.team_nurse)
        response = self._move_in(note='Audit', hand_to=[self.secretary.id, self.attending.id], hand_note='Fill page 2')
        self.assertEqual(response.status_code, 200)
        handoffs = response.json()['document']['handoffs']
        self.assertEqual(sorted((h['name'], h['note']) for h in handoffs),
                         [('James Ryan', 'Fill page 2'), ('Kelly Moss', 'Fill page 2')])

    def test_a_bad_hand_off_moves_nothing(self):
        from emr.models import OfficeDocument
        self._login(self.team_nurse)
        response = self._move_in(hand_to=[self.patient.id])
        self.assertEqual((response.status_code, response.json()['error']), (400, 'person_not_found'))
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())


class OfficeHandoffTests(_OfficeBase):
    """Handing a document to several people, and each person's own seen/done."""

    def setUp(self):
        super().setUp()
        self._login(self.team_nurse)
        self._move_in()

    def test_hand_to_several_and_each_marks_their_own(self):
        response = self._office('hand', {'user_ids': [self.secretary.id, self.attending.id], 'note': 'Please sign'})
        self.assertEqual(response.status_code, 200)
        self.client.logout()
        self._login(self.secretary)
        self.assertEqual(self._office('handoff/seen').status_code, 200)
        self.assertEqual(self._office('handoff/done', {'done': True}).status_code, 200)
        states = {h['name']: (h['seen_at'] is not None, h['done_at'] is not None) for h in self._row()['handoffs']}
        self.assertEqual(states, {'Kelly Moss': (True, True), 'James Ryan': (False, False)})
        self.assertEqual(self._office('handoff/done', {'done': False}).status_code, 200)
        self.assertIsNone([h for h in self._row()['handoffs'] if h['name'] == 'Kelly Moss'][0]['done_at'])

    def test_handing_again_reopens_with_the_new_note(self):
        self._office('hand', {'user_ids': [self.secretary.id], 'note': 'first'})
        self.client.logout()
        self._login(self.secretary)
        self._office('handoff/done', {'done': True})
        self.client.logout()
        self._login(self.team_nurse)
        self._office('hand', {'user_ids': [self.secretary.id], 'note': 'one more page'})
        row = self._row()['handoffs'][0]
        self.assertEqual((row['note'], row['seen_at'], row['done_at'], row['handed_by_name']),
                         ('one more page', None, None, 'Amy Stone'))

    def test_only_active_staff_can_be_handed_to(self):
        for bad in ([self.patient.id], [999999], ['x']):
            response = self._office('hand', {'user_ids': bad, 'note': ''})
            self.assertEqual(response.status_code, 400, bad)

    def test_someone_not_handed_to_has_no_done_to_mark(self):
        response = self._office('handoff/done', {'done': True})
        self.assertEqual((response.status_code, response.json()['error']), (404, 'not_handed_to_you'))

    def test_a_hand_off_can_be_taken_back(self):
        self._office('hand', {'user_ids': [self.secretary.id], 'note': ''})
        response = self.client.delete(f'/api/office/document/{self.doc.id}/handoff/{self.secretary.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._row()['handoffs'], [])


class OfficeDocumentTests(_OfficeBase):
    """Rename, delete, back to Unassigned, upload, and the file route."""

    def _upload(self, uuid='22222222-2222-2222-2222-222222222222', name='Annova audit request'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post('/api/office/documents/upload', data={
            'file': SimpleUploadedFile('audit.pdf', b'%PDF-1.4 audit', content_type='application/pdf'),
            'client_uuid': uuid, 'document_name': name, 'note': 'Due Friday'})

    def test_rename(self):
        self._login(self.team_nurse)
        self._move_in()
        self.client.logout()
        self._login(self.secretary)
        response = self._office('', {'document_name': 'Annova request'}, method='patch')
        self.assertEqual((response.status_code, response.json()['document']['document_name']), (200, 'Annova request'))

    def test_delete_removes_the_file_and_every_earlier_version(self):
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage
        from emr.models import DocumentEdit, DocumentReview, OfficeHandoff
        self._login(self.team_nurse)
        self._move_in(hand_to=[self.secretary.id])
        old_name = self.doc.document.name
        self.doc.refresh_from_db()
        self.doc.document.save('v2.pdf', ContentFile(b'%PDF-1.4 v2'))
        DocumentEdit.objects.create(document=self.doc, edited_by=self.team_nurse, kind='edit',
                                    previous_file=old_name, new_file=self.doc.document.name, client_uuid='e1')
        original = default_storage.save('original.pdf', ContentFile(b'%PDF-1.4 original'))
        DocumentReview.objects.update_or_create(document=self.doc, defaults={'original_file': original})
        files = [old_name, self.doc.document.name, original]
        self.assertTrue(all(default_storage.exists(f) for f in files))
        self.client.logout()
        self._login(self.secretary)
        self.assertEqual(self._office('', method='delete').status_code, 200)
        self.assertIsNone(self._row(), 'it leaves Office at once')
        self.assertFalse(OfficeHandoff.objects.exists())
        self.assertTrue(all(default_storage.exists(f) for f in files), 'kept while it can be undone')
        # Held for Undo Delete (2026-12-05), then purged for good.
        from emr import document_trash
        from emr.models import DeletedDocument
        self.assertTrue(Document.objects.filter(id=self.doc.id, patient__isnull=True, team__isnull=True).exists())
        with self.captureOnCommitCallbacks(execute=True):
            document_trash.purge(DeletedDocument.objects.get(document_id=self.doc.id))
        self.assertFalse(Document.objects.filter(id=self.doc.id).exists())
        self.assertFalse(any(default_storage.exists(f) for f in files))
        self.assertEqual(self._office('', method='delete').json().get('already'), True)

    def test_a_pool_document_is_not_deleted_through_office(self):
        self._login(self.team_nurse)
        self.assertEqual(self._office('', method='delete').json().get('already'), True)
        self.assertTrue(Document.objects.filter(id=self.doc.id).exists())

    def test_back_to_unassigned_returns_it_to_its_teams_pool(self):
        self._login(self.team_nurse)
        self._move_in(hand_to=[self.secretary.id])
        self.client.logout()
        self._login(self.secretary)
        response = self._office('to-unassigned')
        self.assertEqual((response.status_code, response.json()['team_id']), (200, self.attending.id))
        self.client.logout()
        self._login(self.team_nurse)
        pool = self.client.get('/api/team/unassigned-documents/list').json()['documents']
        self.assertEqual([d['id'] for d in pool], [self.doc.id])
        self.assertEqual(self._list()['documents'], [])

    def test_an_upload_needs_a_team_of_the_callers_to_go_to_unassigned(self):
        self._login(self.team_nurse)
        doc_id = self._upload().json()['document']['id']
        doc = Document.objects.get(id=doc_id)
        self.assertEqual(self._office('to-unassigned', doc=doc).json()['error'], 'team_required')
        self.assertEqual(self._office('to-unassigned', {'team_id': self.stranger_doc.id}, doc=doc).json()['error'],
                         'team_not_allowed')
        response = self._office('to-unassigned', {'team_id': self.attending.id}, doc=doc)
        self.assertEqual(response.status_code, 200)
        doc.refresh_from_db()
        self.assertEqual(doc.team_id, self.attending.id)

    def test_upload_is_idempotent(self):
        self._login(self.secretary)
        first = self._upload().json()
        self.assertTrue(first['created'])
        self.assertEqual((first['document']['source'], first['document']['note'], first['document']['team_id']),
                         ('upload', 'Due Friday', None))
        again = self._upload().json()
        self.assertEqual((again['created'], again['document']['id']), (False, first['document']['id']))
        self.assertEqual(self._upload(uuid='not-a-uuid').status_code, 400)

    def test_any_staff_member_downloads_an_office_document_and_a_patient_cannot(self):
        self._login(self.team_nurse)
        self._move_in()
        self.client.logout()
        self._login(self.stranger_nurse)
        response = self.client.get(f'/api/media/document/{self.doc.id}/file')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b''.join(response.streaming_content), b'%PDF-1.4 as received')
        self.client.logout()
        self._login(self.patient)
        self.assertEqual(self.client.get(f'/api/media/document/{self.doc.id}/file').status_code, 404)


class OfficeEditTests(_OfficeBase):
    """The chart editor's routes over Office documents."""

    def setUp(self):
        super().setUp()
        self._login(self.team_nurse)
        self._move_in()

    def _edit(self, uuid='33333333-3333-3333-3333-333333333333', doc=None, url=None, **fields):
        from django.core.files.uploadedfile import SimpleUploadedFile
        data = {'file': SimpleUploadedFile('e.pdf', b'%PDF-1.4 edited', content_type='application/pdf'),
                'client_uuid': uuid, **fields}
        return self.client.post(url or f'/api/office/document/{(doc or self.doc).id}/edit', data=data)

    def test_text_and_a_signature_make_a_new_version(self):
        from emr.models import DocumentEdit
        previous = self.doc.document.name
        response = self._edit(text_count='2', pages='[1]', signed='true')
        self.assertEqual(response.status_code, 200)
        edit = DocumentEdit.objects.get(document=self.doc)
        self.assertEqual((edit.kind, edit.signed, edit.signature_of_id, edit.previous_file),
                         ('edit', True, self.team_nurse.id, previous))
        self.assertTrue(self._row()['edited'])
        # No chart, so no chart audit row.
        self.assertFalse(ProblemActivity.objects.filter(activity__contains='Signed document').exists())

    def test_the_physician_the_editor_works_for_may_be_signed_for_and_no_one_else(self):
        self.assertEqual(self._edit(signed='true', signature_of=str(self.attending.id)).status_code, 200)
        response = self._edit(uuid='44444444-4444-4444-4444-444444444444', signed='true',
                              signature_of=str(self.stranger_doc.id))
        self.assertEqual((response.status_code, response.json()['error']), (400, 'signature_not_allowed'))

    def test_an_edited_copy_uploaded_whole(self):
        from emr.models import DocumentEdit
        response = self._edit(kind='upload')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(DocumentEdit.objects.get(document=self.doc).kind, 'upload')

    def test_a_change_made_on_an_old_copy_is_refused(self):
        response = self._edit(text_count='1', base_file='documents/old.pdf')
        self.assertEqual((response.status_code, response.json()['error']), (409, 'file_changed'))

    def test_history_restore_and_before_edits(self):
        previous = self.doc.document.name
        edit_id = self._edit(text_count='1').json()['edit']['id']
        edits = self.client.get(f'/api/office/document/{self.doc.id}/edits').json()['edits']
        self.assertEqual([e['id'] for e in edits], [edit_id])
        before = self.client.get(f'/api/office/document/{self.doc.id}/before-edits')
        self.assertEqual(b''.join(before.streaming_content), b'%PDF-1.4 as received')
        response = self._office('restore', {'edit_id': edit_id, 'client_uuid': 'r1'})
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.document.name, previous)

    def test_the_routes_do_not_cross(self):
        # An Office document is on no chart; a chart document is not in Office.
        chart_url = f'/api/patient/{self.patient.id}/document/{self.doc.id}/edit'
        self.assertEqual(self._edit(text_count='1', url=chart_url).status_code, 404)
        other = Document.objects.create(document_name='On a chart', author=self.attending, patient=self.patient)
        self.assertEqual(self._edit(text_count='1', doc=other).status_code, 404)


class OfficeFaxTests(_OfficeBase):
    """POST /api/office/document/<id>/fax, and a failure handed back."""

    def setUp(self):
        super().setUp()
        from emr.models import FaxRecipient
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self.recipient = FaxRecipient.objects.create(name='Annova Health', fax_number='15865551234')
        self._login(self.team_nurse)
        self._move_in()

    def _send(self, uuid='55555555-5555-5555-5555-555555555555', recipient_id=None, cover='1'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post(f'/api/office/document/{self.doc.id}/fax', data={
            'file': SimpleUploadedFile('out.pdf', b'%PDF-1.4 cover and document', content_type='application/pdf'),
            'client_uuid': uuid, 'recipient_id': str(recipient_id or self.recipient.id), 'cover': cover})

    def test_the_mac_built_pdf_is_sent_and_recorded_against_the_document(self):
        from emr.models import FaxTransmission
        response = self._send()
        self.assertEqual(response.status_code, 200)
        body = response.json()['transmission']
        self.assertEqual((body['document_id'], body['patient_id'], body['status'], body['todo_ids']),
                         (self.doc.id, None, 'queued', []))
        self.assertEqual(self.rc.sent, [(b'%PDF-1.4 cover and document', '15865551234')])
        self.assertEqual(self.rc.filenames, ['document.pdf'])
        row = FaxTransmission.objects.get()
        self.assertEqual((row.document_id, row.sender_id), (self.doc.id, self.team_nurse.id))
        self.assertEqual(self._row()['faxes'][0]['recipient_name'], 'Annova Health')

    def test_a_retry_never_faxes_twice(self):
        self._send()
        again = self._send()
        self.assertEqual((again.status_code, again.json().get('replayed')), (200, True))
        self.assertEqual(len(self.rc.sent), 1)

    def test_ringcentral_refusing_answers_502(self):
        self.rc.send_error = 'invalid number'
        response = self._send()
        self.assertEqual((response.status_code, response.json()['error']), (502, 'fax_send_failed'))
        self.assertNotIn('busy', response.json())

    def test_ringcentral_busy_says_busy(self):
        self.rc.send_error = 'RingCentral did not accept the fax: HTTP 429'
        self.rc.send_status = 429
        response = self._send()
        self.assertEqual((response.status_code, response.json()['error'], response.json().get('busy')),
                         (502, 'fax_send_failed', True))

    def test_not_configured_and_unknown_recipient(self):
        self.assertEqual(self._send(recipient_id=999999).json()['error'], 'recipient_not_found')
        self.rc.configured = False
        self.assertEqual(self._send().status_code, 503)

    def test_a_failed_fax_is_handed_back_to_its_sender(self):
        from emr.models import OfficeHandoff
        self._send()
        self.rc.status_reading = {'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'LineBusy', 'page_count': 3}
        self.client.logout()
        self._login(self.secretary)
        row = self._row()
        self.assertEqual(row['faxes'][0]['status'], 'failed')
        handoff = OfficeHandoff.objects.get(document=self.doc)
        self.assertEqual((handoff.user_id, handoff.done_at), (self.team_nurse.id, None))
        self.assertIn('failed', handoff.note)

    def test_a_delivered_fax_hands_nothing_back(self):
        from emr.models import OfficeHandoff
        self._send()
        self.rc.status_reading = {'state': 'delivered', 'rc_status': 'Sent', 'error': '', 'page_count': 3}
        self.assertEqual(self._row()['faxes'][0]['status'], 'delivered')
        self.assertFalse(OfficeHandoff.objects.exists())

    def test_the_senders_transmissions_include_it(self):
        self._send()
        mine = self.client.get('/api/fax/transmissions').json()['transmissions']
        self.assertEqual([t['document_id'] for t in mine], [self.doc.id])


class FaxReviewOfficeRefusalTests(_OfficeBase):
    """A document in Office goes back to the pool before it is prepared."""

    def test_ready_file_and_pages_refuse_an_office_document(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self._login(self.team_nurse)
        self._move_in()
        self.assertEqual(self._ready().json()['error'], 'in_office')
        self.assertEqual(self._post('file', {'patient_id': self.patient.id, 'label': 'Correspondence'}).json()['error'],
                         'in_office')
        response = self.client.post(f'/api/fax/review/{self.doc.id}/pages', data={
            'removed_pages': '[1]', 'original_page_count': '2',
            'file': SimpleUploadedFile('k.pdf', b'%PDF-1.4 kept', content_type='application/pdf')})
        self.assertEqual(response.json()['error'], 'in_office')


class MoveParkedFaxesToOfficeTests(_OfficeBase):
    """`manage.py move_parked_faxes_to_office`: the retired states' faxes."""

    def _run(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('move_parked_faxes_to_office', *args, stdout=out)
        return json.loads(out.getvalue())

    def test_dry_run_then_apply_then_nothing_left(self):
        from emr.models import DocumentReview, OfficeDocument
        parked_at = timezone.now() - datetime.timedelta(hours=3)
        DocumentReview.objects.create(document=self.doc, team=self.attending, state='later',
                                      later_by=self.team_nurse, later_at=parked_at, note='Call the sender')
        aside = Document.objects.create(document_name='Junk fax', author=self.attending, team=self.attending)
        DocumentReview.objects.create(document=aside, team=self.attending, state='set_aside',
                                      set_aside_by=self.attending, set_aside_at=parked_at)
        filed = Document.objects.create(document_name='Filed since', author=self.attending, patient=self.patient)
        DocumentReview.objects.create(document=filed, team=self.attending, state='later')

        dry = self._run()
        self.assertEqual((dry['later'], dry['set_aside'], dry['on_a_chart'], dry['moved']), (2, 1, 1, 0))
        self.assertFalse(OfficeDocument.objects.exists())

        applied = self._run('--apply')
        self.assertEqual(applied['moved'], 2)
        later = OfficeDocument.objects.get(document=self.doc)
        self.assertEqual((later.source, later.moved_by_id, later.note, later.moved_at),
                         ('later', self.team_nurse.id, 'Call the sender', parked_at))
        self.assertEqual(OfficeDocument.objects.get(document=aside).source, 'set_aside')
        self.assertFalse(OfficeDocument.objects.filter(document=filed).exists())
        self.assertEqual(DocumentReview.objects.get(document=self.doc).state, 'new')

        again = self._run('--apply')
        self.assertEqual((again['later'], again['set_aside'], again['moved']), (1, 0, 0))


class OfficeToChartTests(_OfficeBase):
    """POST /api/office/document/<id>/to-chart: filing an Office document to a
    patient's chart (owner ask 2026-11-18), as the pool's assign does."""

    def setUp(self):
        super().setUp()
        self._login(self.team_nurse)
        self._move_in(hand_to=[self.secretary.id])

    def test_it_lands_on_the_chart_with_the_audit_and_the_stamp(self):
        from emr.models import OfficeDocument, OfficeHandoff
        before = self._stamp()
        response = self._office('to-chart', {'patient_id': self.patient.id, 'document_name': 'Lab results'})
        self.assertEqual(response.status_code, 200)
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.patient_id, self.doc.team_id, self.doc.document_name),
                         (self.patient.id, None, 'Lab results'))
        self.assertFalse(OfficeDocument.objects.filter(document=self.doc).exists())
        self.assertFalse(OfficeHandoff.objects.filter(document=self.doc).exists())
        activities = list(ProblemActivity.objects.filter(problem=None).order_by('id')
                          .values_list('activity', flat=True))
        self.assertEqual(activities[-2:], ['Renamed document: Fax from NMRL -> Lab results',
                                           'Added document: Lab results'])
        after = self._stamp()
        self.assertTrue(after is not None and (before is None or after > before))
        self.assertEqual(self._list()['documents'], [])

    def test_the_name_left_alone_writes_no_rename(self):
        self._office('to-chart', {'patient_id': self.patient.id})
        self.assertFalse(ProblemActivity.objects.filter(activity__startswith='Renamed document').exists())
        self.assertTrue(ProblemActivity.objects.filter(activity='Added document: Fax from NMRL').exists())

    def test_a_chart_the_caller_cannot_open_is_refused(self):
        self.client.logout()
        self._login(self.secretary)
        response = self._office('to-chart', {'patient_id': self.patient.id})
        self.assertEqual((response.status_code, response.json()['error']), (404, 'patient_not_found'))
        self.doc.refresh_from_db()
        self.assertIsNone(self.doc.patient_id)

    def test_only_a_patient_can_receive_it(self):
        response = self._office('to-chart', {'patient_id': self.attending.id})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self._office('to-chart', {}).status_code, 400)

    def test_a_document_not_in_office_is_not_found(self):
        self._office('to-chart', {'patient_id': self.patient.id})
        self.assertEqual(self._office('to-chart', {'patient_id': self.patient.id}).status_code, 404)


class StorableTests(TestCase):
    """emr.storable (2026-11-18): text the database connection can carry, and
    a file check that really asks the storage."""

    def test_text_outside_the_basic_plane_becomes_a_replacement_character(self):
        from emr.storable import storable_text
        self.assertEqual(storable_text('a \U0001F642 b \U0001D465 c'), 'a \ufffd b \ufffd c')
        self.assertEqual(storable_text('caf\u00e9 \u2014 \u00b0F'), 'caf\u00e9 \u2014 \u00b0F', 'BMP text is untouched')
        self.assertEqual(storable_text('lone \ud83d surrogate'), 'lone \ufffd surrogate')
        self.assertIsNone(storable_text(None))
        self.assertEqual(storable_text(''), '')

    def test_a_file_check_asks_the_storage_not_exists(self):
        from django.core.files.base import ContentFile
        from django.core.files.storage import FileSystemStorage
        import shutil
        import tempfile
        from emr.storable import stored_file_exists
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        storage = FileSystemStorage(location=media)
        name = storage.save('documents/kept.pdf', ContentFile(b'%PDF-1.4'))
        with mock.patch.object(FileSystemStorage, 'exists', lambda s, n: False):
            self.assertTrue(stored_file_exists(name, storage))
            self.assertFalse(stored_file_exists('documents/gone.pdf', storage))
        self.assertFalse(stored_file_exists('', storage))

    def test_no_route_trusts_storage_exists(self):
        """GoogleCloudStorage.exists() always says no in production. Every
        check goes through emr.storable.stored_file_exists."""
        import pathlib
        import re as _re
        apps_dir = pathlib.Path(__file__).resolve().parents[1]
        offenders = []
        for path in apps_dir.rglob('*.py'):
            if 'tests' in path.parts or path.name.startswith('test') or path.name == 'storable.py':
                continue
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if _re.search(r'storage\.exists\(', line) and not line.lstrip().startswith('#'):
                    offenders.append('%s:%d' % (path.relative_to(apps_dir), number))
        self.assertEqual(offenders, [])


class WaitingFaxesTests(_FaxReviewBase):
    """Waiting faxes on the chart (2026-11-18): Macs read pool documents in
    the background (read-next, read); a chart lists its patient's matches
    (waiting-faxes) and can say "not this patient"."""

    def setUp(self):
        super().setUp()
        from django.core.files.base import ContentFile
        from emr.models import InboundFax
        self.other_patient.first_name, self.other_patient.last_name = 'Otto', 'Field'
        self.other_patient.save()
        PatientController.objects.create(physician=self.attending, patient=self.other_patient)
        self.unreached = User.objects.create_user(username='pt_c', password='top_secret')
        UserProfile.objects.create(user=self.unreached, role='patient')
        self.second = Document.objects.create(
            document=ContentFile(b'%PDF-1.4 second', name='fax2.pdf'),
            document_name='Fax from Quest', author=self.attending, patient=None, team=self.attending)
        InboundFax.objects.create(rc_message_id='rc-1', received_at=timezone.now(),
                                  from_number='+1 (586) 555-1234', page_count=2, document=self.doc)

    def _next(self):
        return self.client.post('/api/inbox/read-next', data='{}', content_type='application/json').json()

    def _read(self, doc, matches=(), text='page text', **extra):
        body = dict({'matches': list(matches), 'text': text}, **extra)
        return self.client.post(f'/api/inbox/document/{doc.id}/read', data=json.dumps(body),
                                content_type='application/json')

    def _waiting(self, patient=None):
        return self.client.get(f'/api/patient/{(patient or self.patient).id}/waiting-faxes')

    def test_each_document_is_leased_to_one_mac_oldest_first(self):
        self._login(self.team_nurse)
        first = self._next()
        self.assertEqual(first['document_id'], self.doc.id)
        self.assertEqual((first['file_ext'], first['lease_seconds']), ('.pdf', 600))
        self.client.logout()
        self._login(self.attending)
        self.assertEqual(self._next()['document_id'], self.second.id, 'a leased document is not handed out twice')
        self.assertEqual(self._next(), {'success': True, 'none': True})

    def test_an_expired_lease_is_handed_out_again(self):
        from emr.models import FaxScan
        self._login(self.team_nurse)
        self._next()
        FaxScan.objects.filter(document=self.doc).update(leased_until=timezone.now() - datetime.timedelta(minutes=1))
        self.assertEqual(self._next()['document_id'], self.doc.id)

    def test_office_chart_and_other_pools_are_never_offered(self):
        from emr.models import OfficeDocument
        OfficeDocument.objects.create(document=self.second, moved_by=self.attending, moved_at=timezone.now())
        self.doc.patient = self.patient
        self.doc.save()
        self._login(self.team_nurse)
        self.assertTrue(self._next().get('none'))
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertTrue(self._next().get('none'), 'another team cannot see this pool')
        self.client.logout()
        self._login(self.patient)
        self.assertEqual(self.client.post('/api/inbox/read-next').status_code, 404)

    def test_a_read_stores_safe_text_and_keeps_only_reachable_patients(self):
        self._login(self.team_nurse)
        response = self._read(self.doc, [
            {'patient_id': self.patient.id, 'strength': 'strong', 'reasons': ['name', 'dob', 'bogus']},
            {'patient_id': self.unreached.id, 'strength': 'strong', 'reasons': ['name']},
            {'patient_id': self.team_nurse.id, 'strength': 'possible', 'reasons': ['full_name']},
            {'patient_id': self.other_patient.id, 'strength': 'sure', 'reasons': []},
        ], text='Nora Vance \U0001F642 DOB 1/2/1950')
        self.assertEqual(response.json(), {'success': True, 'matches': 1})
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.extracted_text, 'Nora Vance \ufffd DOB 1/2/1950')
        from emr.models import FaxPatientMatch, FaxScan
        match = FaxPatientMatch.objects.get(document=self.doc)
        self.assertEqual((match.patient_id, match.strength, json.loads(match.reasons)),
                         (self.patient.id, 'strong', ['name', 'dob']))
        self.assertIsNotNone(FaxScan.objects.get(document=self.doc).scanned_at)
        self.assertTrue(self._next()['document_id'] == self.second.id, 'a read document is not offered again')

    def test_a_dismissal_outlives_a_new_read_and_stale_matches_go(self):
        self._login(self.team_nurse)
        self._read(self.doc, [{'patient_id': self.patient.id, 'strength': 'strong', 'reasons': ['name', 'dob']},
                              {'patient_id': self.other_patient.id, 'strength': 'possible', 'reasons': ['full_name']}])
        self.client.post(f'/api/patient/{self.patient.id}/waiting-faxes/{self.doc.id}/not-this-patient')
        self._read(self.doc, [{'patient_id': self.patient.id, 'strength': 'strong', 'reasons': ['name', 'dob']}])
        from emr.models import FaxPatientMatch
        rows = {m.patient_id: m for m in FaxPatientMatch.objects.filter(document=self.doc)}
        self.assertEqual(set(rows), {self.patient.id}, 'what the new read no longer finds goes')
        self.assertIsNotNone(rows[self.patient.id].dismissed_at, 'the dismissal is kept')

    def test_failed_reads_are_counted_then_given_up(self):
        self._login(self.team_nurse)
        for attempt in (1, 2, 3):
            self.assertEqual(self._read(self.doc, failed=True, error='download').json()['attempts'], attempt)
        offered = [self._next().get('document_id') for _ in range(2)]
        self.assertNotIn(self.doc.id, offered)

    def test_the_chart_lists_its_matches_strong_first_with_the_faxed_number_signal(self):
        from emr.models import FaxTransmission
        FaxTransmission.objects.create(client_uuid='u1', patient=self.patient, recipient_name='NMRL',
                                       fax_number='15865551234', status='delivered')
        self._login(self.team_nurse)
        self._read(self.doc, [{'patient_id': self.patient.id, 'strength': 'possible', 'reasons': ['full_name']}],
                   text='Nora Vance labs')
        self._read(self.second, [{'patient_id': self.patient.id, 'strength': 'strong', 'reasons': ['name', 'dob']}])
        body = self._waiting().json()
        self.assertTrue(body['enabled'])
        self.assertEqual([f['document_id'] for f in body['faxes']], [self.second.id, self.doc.id])
        nmrl = body['faxes'][1]
        self.assertEqual((nmrl['document_name'], nmrl['page_count'], nmrl['from_number'], nmrl['faxed_this_number']),
                         ('Fax from NMRL', 2, '586-555-1234', True))
        self.assertEqual(nmrl['text'], 'Nora Vance labs')
        self.assertFalse(body['faxes'][0]['faxed_this_number'])

    def test_a_document_that_left_the_pool_leaves_the_chart(self):
        self._login(self.team_nurse)
        self._read(self.doc, [{'patient_id': self.patient.id, 'strength': 'strong', 'reasons': ['name', 'dob']}])
        self.doc.patient = self.other_patient
        self.doc.team = None
        self.doc.save()
        self.assertEqual(self._waiting().json()['faxes'], [])

    def test_not_this_patient_hides_it_on_this_chart_only(self):
        self._login(self.team_nurse)
        self._read(self.doc, [{'patient_id': self.patient.id, 'strength': 'strong', 'reasons': ['name', 'dob']},
                              {'patient_id': self.other_patient.id, 'strength': 'possible', 'reasons': ['full_name']}])
        response = self.client.post(f'/api/patient/{self.patient.id}/waiting-faxes/{self.doc.id}/not-this-patient')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._waiting().json()['faxes'], [])
        self.assertEqual([f['document_id'] for f in self._waiting(self.other_patient).json()['faxes']], [self.doc.id])
        unknown = self.client.post(f'/api/patient/{self.patient.id}/waiting-faxes/{self.second.id}/not-this-patient')
        self.assertEqual(unknown.status_code, 404)

    def test_access_and_the_switch(self):
        self._login(self.stranger_nurse)
        self.assertEqual(self._waiting().status_code, 404, 'a chart the caller cannot open')
        self.client.logout()
        self._login(self.team_nurse)
        with override_settings(WAITING_FAXES_ENABLED=False):
            self.assertEqual(self._waiting().json(), {'success': True, 'enabled': False, 'faxes': []})
            self.assertEqual(self.client.post('/api/inbox/read-next').status_code, 503)


class ChartFaxTests(_FaxReviewBase):
    """POST /api/patient/<pid>/fax/documents (2026-11-18): chart documents,
    one or several, in one fax; logged on the chart; a failure comes back to
    the sender in Office."""

    def setUp(self):
        super().setUp()
        from django.core.files.base import ContentFile
        from emr.models import DocumentProblem, FaxRecipient
        self.rc = _FakeRingCentral()
        self.rc.install(self)
        self.recipient = FaxRecipient.objects.create(name='Annova Health', fax_number='15865551234')
        self.echo = Document.objects.create(document=ContentFile(b'%PDF-1.4 echo', name='echo.pdf'),
                                            document_name='Echocardiogram', author=self.attending,
                                            patient=self.patient)
        DocumentProblem.objects.create(document=self.echo, problem=self.problem, author=self.attending)
        self.labs = Document.objects.create(document=ContentFile(b'%PDF-1.4 labs', name='labs.pdf'),
                                            document_name='Lab results', author=self.attending,
                                            patient=self.patient)
        self._login(self.team_nurse)

    def _send(self, ids=None, uuid='77777777-7777-7777-7777-777777777777', patient=None):
        from django.core.files.uploadedfile import SimpleUploadedFile
        ids = ids if ids is not None else [self.echo.id, self.labs.id]
        return self.client.post(f'/api/patient/{(patient or self.patient).id}/fax/documents', data={
            'file': SimpleUploadedFile('out.pdf', b'%PDF-1.4 cover, echo, labs', content_type='application/pdf'),
            'client_uuid': uuid, 'recipient_id': str(self.recipient.id), 'document_ids': json.dumps(ids),
            'cover': '1'})

    def _activities(self, prefix):
        return list(ProblemActivity.objects.filter(activity__startswith=prefix)
                    .order_by('id').values_list('problem_id', 'activity'))

    def test_the_documents_are_faxed_and_each_is_logged_on_the_chart(self):
        from django.core.files.storage import default_storage
        from emr.models import FaxTransmission
        response = self._send()
        self.assertEqual(response.status_code, 200)
        body = response.json()['transmission']
        self.assertEqual((body['patient_id'], body['document_ids'], body['status']),
                         (self.patient.id, [self.echo.id, self.labs.id], 'queued'))
        self.assertEqual(self.rc.sent, [(b'%PDF-1.4 cover, echo, labs', '15865551234')])
        self.assertEqual(self.rc.filenames, ['records.pdf'])
        row = FaxTransmission.objects.get()
        with default_storage.open(row.file_path, 'rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 cover, echo, labs', 'the pages as sent are kept')
        self.assertEqual(self._activities('Faxed document:'), [
            (self.problem.id, 'Faxed document: Echocardiogram to Annova Health (fax 586-555-1234)'),
            (None, 'Faxed document: Lab results to Annova Health (fax 586-555-1234)')])

    def test_every_document_must_be_on_this_chart(self):
        from django.core.files.base import ContentFile
        elsewhere = Document.objects.create(document=ContentFile(b'%PDF-1.4 x', name='x.pdf'),
                                            document_name='Other', author=self.attending, patient=self.other_patient)
        self.assertEqual(self._send([self.echo.id, elsewhere.id]).json()['error'], 'document_not_on_chart')
        self.assertEqual(self._send([]).json()['error'], 'documents_required')
        self.assertEqual(self.rc.sent, [])

    def test_a_retry_never_faxes_twice(self):
        self._send()
        again = self._send()
        self.assertEqual((again.status_code, again.json().get('replayed')), (200, True))
        self.assertEqual(len(self.rc.sent), 1)
        self.assertEqual(len(self._activities('Faxed document:')), 2)

    def test_ringcentral_refusing_writes_nothing_on_the_chart(self):
        from emr.models import FaxTransmission
        self.rc.send_error = 'invalid number'
        response = self._send()
        self.assertEqual((response.status_code, response.json()['error']), (502, 'fax_send_failed'))
        self.assertEqual(self._activities('Faxed document:'), [])
        self.assertEqual(FaxTransmission.objects.get().file_path, '', 'nothing left: no copy kept')
        self.assertNotIn('busy', response.json())

    def test_ringcentral_busy_says_busy(self):
        self.rc.send_error = 'RingCentral did not accept the fax: HTTP 429'
        self.rc.send_status = 429
        response = self._send()
        self.assertEqual((response.status_code, response.json()['error'], response.json().get('busy')),
                         (502, 'fax_send_failed', True))
        self.assertEqual(self._activities('Faxed document:'), [])

    def test_a_failed_fax_comes_back_to_the_sender_in_office(self):
        from emr.models import OfficeDocument, OfficeHandoff
        self._send()
        self.rc.status_reading = {'state': 'failed', 'rc_status': 'SendingFailed', 'error': 'LineBusy', 'page_count': 3}
        mine = self.client.get('/api/fax/transmissions').json()['transmissions']
        self.assertEqual(mine[0]['status'], 'failed')
        office = OfficeDocument.objects.get()
        self.assertEqual((office.source, office.source_patient_id), ('chart', self.patient.id))
        with office.document.document.open('rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 cover, echo, labs')
        handoff = OfficeHandoff.objects.get(document=office.document)
        self.assertEqual((handoff.user_id, handoff.done_at), (self.team_nurse.id, None))
        self.assertIn('Fax of 2 documents to Annova Health failed: LineBusy', handoff.note)
        self.assertEqual(len(self._activities('Fax of 2 documents to Annova Health failed')), 2)

    def test_a_delivered_fax_is_logged_and_hands_nothing_back(self):
        from emr.models import OfficeDocument
        self._send([self.echo.id], uuid='88888888-8888-8888-8888-888888888888')
        self.rc.status_reading = {'state': 'delivered', 'rc_status': 'Sent', 'error': '', 'page_count': 3}
        self.client.get('/api/fax/transmissions')
        self.assertEqual(self._activities('Fax of Echocardiogram'),
                         [(self.problem.id, 'Fax of Echocardiogram to Annova Health delivered (3 pages)')])
        self.assertFalse(OfficeDocument.objects.exists())

    def test_staff_who_can_open_the_chart_only(self):
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertEqual(self._send().status_code, 404)
        self.client.logout()
        self._login(self.patient)
        self.assertEqual(self._send().status_code, 404)
        self.assertEqual(self.rc.sent, [])


class OfficeFromChartTests(_OfficeBase):
    """POST /api/office/documents/from-chart (2026-11-18): a copy of a chart
    document in Office; the chart keeps its document."""

    def setUp(self):
        super().setUp()
        from django.core.files.base import ContentFile
        self.chart_doc = Document.objects.create(
            document=ContentFile(b'%PDF-1.4 chart copy', name='records.pdf'), document_name='Records request',
            author=self.attending, patient=self.patient)
        self._login(self.team_nurse)

    def _copy(self, uuid='66666666-6666-6666-6666-666666666666', **body):
        payload = dict({'patient_id': self.patient.id, 'document_id': self.chart_doc.id, 'client_uuid': uuid}, **body)
        return self.client.post('/api/office/documents/from-chart', data=json.dumps(payload),
                                content_type='application/json')

    def test_a_copy_goes_to_office_and_the_chart_keeps_its_document(self):
        from emr.models import OfficeHandoff
        before = self._stamp()
        response = self._copy(hand_to=[self.secretary.id])
        self.assertEqual(response.status_code, 200)
        row = response.json()['document']
        self.assertEqual((row['source'], row['source_patient_id'], row['source_patient_name'], row['note']),
                         ('chart', self.patient.id, 'Nora Vance', 'From Nora Vance\u2019s chart'))
        copy = Document.objects.get(id=row['id'])
        with copy.document.open('rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 chart copy')
        self.assertNotEqual(copy.document.name, self.chart_doc.document.name, 'a file of its own')
        self.chart_doc.refresh_from_db()
        self.assertEqual(self.chart_doc.patient_id, self.patient.id)
        self.assertEqual(OfficeHandoff.objects.get(document=copy).user_id, self.secretary.id)
        self.assertTrue(ProblemActivity.objects.filter(activity='Copied document to Office: Records request').exists())
        after = self._stamp()
        self.assertTrue(after is not None and (before is None or after > before))
        self.assertIn(copy.id, [d['id'] for d in self._list()['documents']])

    def test_a_retry_answers_the_first_copy(self):
        self._copy()
        again = self._copy()
        self.assertEqual((again.status_code, again.json().get('already')), (200, True))
        self.assertEqual(Document.objects.filter(document_name='Records request').count(), 2, 'one copy only')

    def test_access_and_validation(self):
        self.assertEqual(self._copy(uuid='not-a-uuid').json()['error'], 'client_uuid_required')
        self.client.logout()
        self._login(self.stranger_nurse)
        self.assertEqual(self._copy().json()['error'], 'patient_not_found')



# ---------------------------------------------------------------------------
# The offline copy (2026-11-22): what is in each Mac's copy, and for whom
# ---------------------------------------------------------------------------

class _OfflineCopyTestBase(_RBACTestBase):
    """`self.patient` is the attending's; `stranger_patient` the stranger
    physician's; `inactive` the attending's, switched off."""

    def setUp(self):
        super().setUp()
        self.stranger_patient = self._patient('pt_stranger', self.stranger_doc)
        self.inactive = self._patient('pt_inactive', self.attending)
        User.objects.filter(id=self.inactive.id).update(is_active=False)
        self.now = timezone.now()

    def _patient(self, username, physician):
        user = User.objects.create_user(username=username, password='top_secret')
        UserProfile.objects.create(user=user, role='patient')
        PatientController.objects.create(patient=user, physician=physician)
        return user

    def _document(self, path, patient=None, team=None, created=None, size=1234):
        document = Document.objects.create(
            author=self.attending, patient=patient, team=team,
            document_name=path, file_size=size, extracted_text='potassium 4.1 ' * 300)
        Document.objects.filter(id=document.id).update(
            document=path, created_on=created or self.now)
        return document

    def _office(self, document):
        from emr.models import OfficeDocument
        return OfficeDocument.objects.create(document=document, moved_at=self.now)

    def _image(self, patient, path='problem_images/a.jpg', with_problem=True):
        problem = Problem.objects.create(patient=patient, problem_name='Rash') if with_problem else None
        image = PatientImage.objects.create(patient=patient, problem=problem)
        PatientImage.objects.filter(id=image.id).update(image=path)
        return image

    def _portrait(self, patient, path='cover_image/p.jpg'):
        # update(), not save(): saving keeps the replaced photo, which needs storage.
        UserProfile.objects.filter(user=patient).update(portrait_image=path)

    def _get(self, path, user=None, **query):
        self.client.force_login(user or self.attending)
        return self.client.get('/api/offline/' + path, query)


class OfflineCopyChartListTests(_OfflineCopyTestBase):

    def _ids(self, user):
        return set(self._get('charts', user).json()['patient_ids'])

    def test_each_role_gets_exactly_the_active_charts_it_may_open(self):
        from apps.mobile_api.views import _assert_patient_access
        patients = [self.patient, self.other_patient, self.stranger_patient, self.inactive]
        for user in (self.attending, self.stranger_doc, self.team_nurse, self.stranger_nurse,
                     self.admin_user):
            expected = {
                p.id for p in patients
                if p.id != self.inactive.id and _assert_patient_access(user, p.id)
            }
            listed = self._ids(user)
            self.assertEqual(listed & {p.id for p in patients}, expected, user.username)
            self.assertNotIn(self.inactive.id, listed, user.username)
            self.assertNotIn(self.attending.id, listed, 'staff are not charts')

    def test_patients_and_profileless_logins_get_a_json_404(self):
        for user in (self.other_patient, self.no_profile):
            for path in ('charts', 'files', 'file-urls'):
                response = self._get(path, user, keys='document:1')
                self.assertEqual(response.status_code, 404, (user.username, path))
                self.assertEqual(response.json()['error'], 'not_found', 'never 403, never HTML')

    def test_a_signed_out_request_is_sent_to_sign_in(self):
        self.client.logout()
        self.assertEqual(self.client.get('/api/offline/charts').status_code, 302)

    def test_the_first_list_carries_every_stamp(self):
        PatientMutationStamp.objects.create(
            patient=self.patient, last_mutation_at=self.now - datetime.timedelta(days=40))
        body = self._get('charts').json()
        self.assertTrue(body['success'] and body['enabled'] and body['full'])
        self.assertEqual([row['id'] for row in body['changed']], [self.patient.id])

    def test_since_narrows_the_stamps_never_the_chart_ids(self):
        quiet = self._patient('pt_quiet', self.attending)
        PatientMutationStamp.objects.create(
            patient=quiet, last_mutation_at=self.now - datetime.timedelta(hours=2))
        PatientMutationStamp.objects.create(patient=self.patient, last_mutation_at=self.now)
        since = (self.now - datetime.timedelta(hours=1)).isoformat()
        body = self._get('charts', since=since).json()
        self.assertFalse(body['full'])
        self.assertEqual(set(body['patient_ids']), {self.patient.id, quiet.id})
        self.assertEqual([row['id'] for row in body['changed']], [self.patient.id])

    def test_another_physicians_stamp_is_not_listed(self):
        PatientMutationStamp.objects.create(patient=self.stranger_patient, last_mutation_at=self.now)
        self.assertEqual(self._get('charts').json()['changed'], [])

    def test_an_unencoded_plus_and_a_bad_since(self):
        spaced = (self.now - datetime.timedelta(hours=1)).isoformat().replace('+', ' ')
        self.assertEqual(self._get('charts', since=spaced).status_code, 200)
        for bad in ('yesterday', '2026-02-31T09:00:00Z'):
            response = self._get('charts', since=bad)
            self.assertEqual(response.status_code, 400, bad)
            self.assertEqual(response.json()['error'], 'invalid_since')

    def test_server_time_is_read_before_the_lists(self):
        from apps.mobile_api import offline_copy
        read_at = []
        real = offline_copy.active_patient_ids

        def spy(*args, **kwargs):
            read_at.append(timezone.now())
            return real(*args, **kwargs)

        with mock.patch.object(offline_copy, 'active_patient_ids', side_effect=spy):
            body = self._get('charts').json()
        self.assertLessEqual(parse_datetime(body['server_time']), read_at[0])

    def test_the_first_list_is_most_recently_active_first(self):
        seen = self._patient('pt_seen', self.attending)
        edited = self._patient('pt_edited', self.attending)
        for patient in (self.patient, seen):
            Encounter.objects.create(physician=self.attending, patient=patient)
        PatientMutationStamp.objects.create(patient=edited, last_mutation_at=self.now)
        never = self._patient('pt_never', self.attending)
        ordered = self._get('charts').json()['patient_ids']
        self.assertEqual(set(ordered[:2]), {seen.id, edited.id})
        self.assertEqual(ordered[2], self.patient.id)
        self.assertEqual(ordered[-1], never.id)

    def test_a_patient_made_active_again_is_listed_with_no_stamp(self):
        User.objects.filter(id=self.inactive.id).update(is_active=True)
        body = self._get('charts', since=self.now.isoformat()).json()
        self.assertIn(self.inactive.id, body['patient_ids'])

    def test_patient_full_and_the_list_write_the_stamp_identically(self):
        PatientMutationStamp.objects.create(patient=self.patient, last_mutation_at=self.now)
        listed = self._get('charts').json()['changed'][0]['changed_at']
        full = self.client.get('/api/patient/%d/full' % self.patient.id).json()
        self.assertEqual(full['chart_changed_at'], listed, 'the app compares these strings')

    def test_patient_full_has_the_key_before_any_stamp(self):
        self.client.force_login(self.attending)
        full = self.client.get('/api/patient/%d/full' % self.patient.id).json()
        self.assertIn('chart_changed_at', full)
        self.assertIsNone(full['chart_changed_at'])

    @override_settings(OFFLINE_COPY_ENABLED=False)
    def test_the_kill_switch(self):
        for path in ('charts', 'files', 'file-urls'):
            body = self._get(path, keys='document:1').json()
            self.assertEqual(body, {'success': True, 'enabled': False}, path)

    def test_only_get(self):
        self.client.force_login(self.attending)
        self.assertEqual(self.client.post('/api/offline/charts').status_code, 405)

    def test_the_query_count_does_not_grow_with_charts(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.force_login(self.attending)

        def count(path):
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get('/api/offline/' + path).status_code, 200)
            return len([q for q in queries if 'django_session' not in q['sql']
                        and 'SAVEPOINT' not in q['sql']])

        count('charts')  # the first request writes session state
        before = {path: count(path) for path in ('charts', 'files')}
        for n in range(6):
            patient = self._patient('pt_many_%d' % n, self.attending)
            PatientMutationStamp.objects.create(patient=patient, last_mutation_at=self.now)
            self._document('documents/many%d.pdf' % n, patient=patient)
        self.assertEqual({path: count(path) for path in ('charts', 'files')}, before)


class OfflineCopyFileListTests(_OfflineCopyTestBase):

    def _files(self, user=None):
        return {f['key']: f for f in self._get('files', user).json()['files']}

    def test_chart_files_of_the_past_year_on_active_charts_only(self):
        recent = self._document('documents/recent.pdf', patient=self.patient)
        old = self._document('documents/old.pdf', patient=self.patient,
                             created=self.now - datetime.timedelta(days=370))
        inactive = self._document('documents/inactive.pdf', patient=self.inactive)
        theirs = self._document('documents/theirs.pdf', patient=self.stranger_patient)
        fileless = self._document('', patient=self.patient)
        files = self._files()
        row = files['document:%d' % recent.id]
        self.assertEqual(
            (row['kind'], row['patient_id'], row['file_path'], row['file_size']),
            ('chart', self.patient.id, 'documents/recent.pdf', 1234))
        for absent in (old, inactive, theirs, fileless):
            self.assertNotIn('document:%d' % absent.id, files)

    def test_the_window_is_a_calendar_year(self):
        from apps.mobile_api.offline_copy import files_since
        utc = datetime.timezone.utc
        self.assertEqual(files_since(datetime.datetime(2026, 11, 22, 9, tzinfo=utc)),
                         datetime.datetime(2025, 11, 22, 9, tzinfo=utc))
        self.assertEqual(files_since(datetime.datetime(2028, 2, 29, tzinfo=utc)),
                         datetime.datetime(2027, 2, 28, tzinfo=utc))

    def test_the_pool_is_the_logins_own_teams_whatever_its_age(self):
        from emr.models import DocumentReview
        waiting = self._document('documents/waiting.pdf', team=self.attending,
                                 created=self.now - datetime.timedelta(days=400))
        theirs = self._document('documents/their_fax.pdf', team=self.stranger_doc)
        aside = self._document('documents/aside.pdf', team=self.attending)
        DocumentReview.objects.create(document=aside, state='set_aside')
        for user in (self.attending, self.team_nurse):
            files = self._files(user)
            self.assertEqual(files['document:%d' % waiting.id]['kind'], 'pool')
            self.assertEqual(files['document:%d' % waiting.id]['team_id'], self.attending.id)
            self.assertNotIn('document:%d' % theirs.id, files)
            self.assertNotIn('document:%d' % aside.id, files)
        self.assertIn('document:%d' % theirs.id, self._files(self.admin_user))

    def test_the_list_says_what_it_covers(self):
        body = self._get('files', self.team_nurse).json()
        self.assertEqual(body['team_ids'], [self.attending.id])
        self.assertEqual(body['patient_ids'], [self.patient.id])
        self.assertTrue(body['since'].endswith('Z'))
        self.assertIsNone(self._get('files', self.admin_user).json()['team_ids'])

    def test_every_staff_member_gets_every_office_document_once(self):
        document = self._document('documents/audit.pdf', team=self.attending,
                                  created=self.now - datetime.timedelta(days=500))
        self._office(document)
        for user in (self.attending, self.team_nurse, self.stranger_nurse):
            rows = [f for f in self._get('files', user).json()['files'] if f['id'] == document.id]
            self.assertEqual([f['kind'] for f in rows], ['office'], user.username)

    @override_settings(OFFICE_ENABLED=False)
    def test_no_office_files_while_office_is_off(self):
        self._office(self._document('documents/audit.pdf'))
        self.assertEqual(self._files(), {})

    def test_problem_photos_of_any_age_and_chart_photos(self):
        from apps.mobile_api.views import portrait_version
        photo = self._image(self.patient)
        PatientImage.objects.filter(id=photo.id).update(
            datetime=self.now - datetime.timedelta(days=900))
        off_chart = self._image(self.patient, 'problem_images/b.jpg', with_problem=False)
        theirs = self._image(self.stranger_patient, 'problem_images/c.jpg')
        self._portrait(self.patient)
        files = self._files()
        self.assertEqual(files['image:%d' % photo.id]['patient_id'], self.patient.id)
        self.assertNotIn('image:%d' % off_chart.id, files, 'on no problem, so on no chart')
        self.assertNotIn('image:%d' % theirs.id, files)
        portrait = files['portrait:%d' % self.patient.id]
        self.assertEqual(portrait['version'],
                         portrait_version(UserProfile.objects.get(user=self.patient)))

    def test_the_default_avatar_is_no_photo(self):
        self.assertNotIn('portrait:%d' % self.patient.id, self._files())

    def test_newest_first(self):
        older = self._document('documents/older.pdf', patient=self.patient,
                               created=self.now - datetime.timedelta(days=3))
        newer = self._document('documents/newer.pdf', patient=self.patient)
        keys = [f['key'] for f in self._get('files').json()['files']]
        self.assertEqual(keys, ['document:%d' % newer.id, 'document:%d' % older.id])

    def test_a_new_version_shows_as_a_new_file_path(self):
        document = self._document('documents/v1.pdf', patient=self.patient)
        Document.objects.filter(id=document.id).update(document='documents/v2.pdf')
        self.assertEqual(self._files()['document:%d' % document.id]['file_path'], 'documents/v2.pdf')

    def test_a_file_storage_lacks_is_left_out_until_the_record_has_a_new_one(self):
        """2026-11-24: 17 legacy photos the bucket doesn't have kept every
        Mac's copy "Not complete" for good."""
        from emr.models import MissingStoredFile
        gone = self._image(self.patient, 'problem_images/gone.jpg')
        kept = self._image(self.patient, 'problem_images/kept.jpg')
        self._portrait(self.patient, 'cover_image/gone.jpg')
        document = self._document('documents/gone.pdf', patient=self.patient)
        for key, path in (('image:%d' % gone.id, 'problem_images/gone.jpg'),
                          ('portrait:%d' % self.patient.id, 'cover_image/gone.jpg'),
                          ('document:%d' % document.id, 'documents/gone.pdf')):
            MissingStoredFile.objects.create(key=key, file_path=path)
        self.assertEqual(set(self._files()), {'image:%d' % kept.id})
        PatientImage.objects.filter(id=gone.id).update(image='problem_images/retaken.jpg')
        self.assertEqual(self._files()['image:%d' % gone.id]['file_path'], 'problem_images/retaken.jpg')


class CheckOfflineFilesTests(_OfflineCopyTestBase):
    """check_offline_files (2026-11-24): the files any login's list could
    offer that storage doesn't have are recorded, so the list leaves them
    out. Storage answers come from `self.present` unless a test says so."""

    COMMAND = 'emr.management.commands.check_offline_files.stored_file_exists'

    def setUp(self):
        super().setUp()
        self.present = set()

    def _run(self, *args, exists=None):
        from django.core.management import call_command
        out = io.StringIO()
        answer = exists or (lambda name, storage=None: name in self.present)
        with mock.patch(self.COMMAND, side_effect=answer):
            call_command('check_offline_files', *args, stdout=out)
        return out.getvalue()

    def _recorded(self):
        from emr.models import MissingStoredFile
        return dict(MissingStoredFile.objects.values_list('key', 'file_path'))

    def test_a_dry_run_reports_and_writes_nothing(self):
        self._document('documents/here.pdf', patient=self.patient)
        gone = self._image(self.patient, 'problem_images/gone.jpg')
        self.present = {'documents/here.pdf'}
        result = json.loads(self._run())
        self.assertFalse(result['applied'])
        self.assertEqual(result['missing'], ['image:%d' % gone.id])
        self.assertEqual(result['would_add'], ['image:%d' % gone.id])
        self.assertEqual(result['checked_total'], 2)
        self.assertEqual(self._recorded(), {})

    def test_apply_records_every_kind_on_every_logins_list(self):
        chart = self._document('documents/gone.pdf', patient=self.patient)
        theirs = self._document('documents/theirs.pdf', patient=self.stranger_patient)
        fax = self._document('documents/fax.pdf', team=self.stranger_doc)
        audit = self._document('documents/audit.pdf', team=self.attending)
        self._office(audit)
        photo = self._image(self.patient, 'problem_images/gone.jpg')
        self._portrait(self.patient, 'cover_image/gone.jpg')
        self._document('documents/here.pdf', patient=self.patient)
        self.present = {'documents/here.pdf'}
        result = json.loads(self._run('--apply'))
        self.assertEqual(self._recorded(), {
            'document:%d' % chart.id: 'documents/gone.pdf',
            'document:%d' % theirs.id: 'documents/theirs.pdf',
            'document:%d' % fax.id: 'documents/fax.pdf',
            'document:%d' % audit.id: 'documents/audit.pdf',
            'image:%d' % photo.id: 'problem_images/gone.jpg',
            'portrait:%d' % self.patient.id: 'cover_image/gone.jpg',
        })
        self.assertEqual(result['checked'], {'chart': 3, 'pool': 1, 'office': 1, 'image': 1, 'portrait': 1})
        self.assertEqual(len(result['added']), 6)

    def test_inactive_charts_and_documents_past_the_year_are_not_asked_about(self):
        self._document('documents/inactive.pdf', patient=self.inactive)
        self._document('documents/old.pdf', patient=self.patient,
                       created=self.now - datetime.timedelta(days=400))
        result = json.loads(self._run('--apply'))
        self.assertEqual(result['checked_total'], 0)
        self.assertEqual(self._recorded(), {})

    def test_a_file_found_again_or_replaced_moves_its_row(self):
        from emr.models import MissingStoredFile
        restored = self._image(self.patient, 'problem_images/restored.jpg')
        replaced = self._image(self.patient, 'problem_images/old.jpg')
        unasked = MissingStoredFile.objects.create(key='image:999999', file_path='problem_images/x.jpg')
        self._run('--apply')
        self.present = {'problem_images/restored.jpg'}
        PatientImage.objects.filter(id=replaced.id).update(image='problem_images/new.jpg')
        result = json.loads(self._run('--apply'))
        self.assertEqual(result['removed'], ['image:%d' % restored.id])
        self.assertEqual(result['added'], ['image:%d' % replaced.id])
        self.assertEqual(self._recorded(), {
            'image:%d' % replaced.id: 'problem_images/new.jpg',
            unasked.key: 'problem_images/x.jpg',
        })

    def test_any_other_storage_error_stops_the_run_with_nothing_written(self):
        self._image(self.patient, 'problem_images/gone.jpg')
        self._document('documents/flaky.pdf', patient=self.patient)

        def flaky(name, storage=None):
            if name == 'documents/flaky.pdf':
                raise ConnectionError('storage unreachable')
            return False
        with self.assertRaises(ConnectionError):
            self._run('--apply', exists=flaky)
        self.assertEqual(self._recorded(), {})

    def test_the_report_names_records_never_files(self):
        self._image(self.patient, 'problem_images/Jane_Doe_rash.jpg')
        out = self._run()
        self.assertIn('image:', out)
        self.assertNotIn('Jane_Doe', out)

    def test_it_asks_the_real_storage_of_each_record(self):
        """No stand-in: a file saved through the document field's storage is
        found, a name nothing was saved under is not."""
        import shutil
        import tempfile
        from django.core.files.base import ContentFile
        from django.core.management import call_command
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with override_settings(MEDIA_ROOT=media):
            storage = Document._meta.get_field('document').storage
            saved = storage.save('documents/real.pdf', ContentFile(b'%PDF-1.4 real'))
            here = self._document(saved, patient=self.patient)
            gone = self._document('documents/never_saved.pdf', patient=self.patient)
            out = io.StringIO()
            call_command('check_offline_files', '--apply', stdout=out)
        self.assertEqual(self._recorded(), {'document:%d' % gone.id: 'documents/never_saved.pdf'})
        self.assertNotIn('document:%d' % here.id, json.loads(out.getvalue())['missing'])


class OfflineCopyFileURLTests(_OfflineCopyTestBase):

    def _urls(self, keys, user=None, url='https://storage.example/signed'):
        sign = mock.Mock(return_value=url)
        with mock.patch('apps.mobile_api.views._media_url_signer', return_value=sign) as factory:
            response = self._get('file-urls', user, keys=','.join(keys))
        return response, sign, factory

    def test_signs_what_the_list_holds_with_one_signer(self):
        chart = self._document('documents/chart.pdf', patient=self.patient)
        pool = self._document('documents/pool.pdf', team=self.attending)
        office = self._document('documents/office.pdf')
        self._office(office)
        photo = self._image(self.patient)
        self._portrait(self.patient)
        keys = ['document:%d' % chart.id, 'document:%d' % pool.id, 'document:%d' % office.id,
                'image:%d' % photo.id, 'portrait:%d' % self.patient.id]
        response, sign, factory = self._urls(keys)
        body = response.json()
        self.assertEqual([u['key'] for u in body['urls']], keys)
        self.assertEqual(body['unavailable'], [])
        self.assertEqual(body['expires_in'], 900)
        self.assertEqual([u['file_path'] for u in body['urls'][:2]],
                         ['documents/chart.pdf', 'documents/pool.pdf'])
        self.assertEqual(factory.call_count, 1, 'one credential refresh for the batch')
        self.assertEqual(sign.call_count, len(keys))

    def test_every_listed_file_can_be_signed_and_nothing_else(self):
        mine = [
            self._document('documents/a.pdf', patient=self.patient),
            self._document('documents/b.pdf', team=self.attending),
        ]
        not_mine = [
            self._document('documents/c.pdf', patient=self.stranger_patient),
            self._document('documents/d.pdf', patient=self.inactive),
            self._document('documents/e.pdf', team=self.stranger_doc),
            self._document('documents/f.pdf'),
        ]
        stranger_photo = self._image(self.stranger_patient)
        self._portrait(self.stranger_patient)
        refused = (['document:%d' % d.id for d in not_mine]
                   + ['document:999999999', 'image:%d' % stranger_photo.id,
                      'portrait:%d' % self.stranger_patient.id, 'portrait:%d' % self.patient.id])
        allowed = ['document:%d' % d.id for d in mine]
        response, sign, _ = self._urls(allowed + refused)
        body = response.json()
        self.assertEqual([u['key'] for u in body['urls']], allowed)
        self.assertEqual(body['unavailable'], refused)
        self.assertEqual(sign.call_count, len(allowed), 'nothing else is signed')

    def test_a_signing_failure_is_null_and_never_bytes(self):
        chart = self._document('documents/chart.pdf', patient=self.patient)
        response, _, _ = self._urls(['document:%d' % chart.id], url=None)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')
        self.assertIsNone(response.json()['urls'][0]['url'])

    def test_bad_and_oversized_requests(self):
        for keys in ([], ['document:abc'], ['secret:1'], ['1'],
                     ['document:%d' % n for n in range(21)]):
            response, sign, _ = self._urls(keys)
            self.assertEqual(response.status_code, 400, keys)
            self.assertEqual(sign.call_count, 0)

    def test_a_signer_refreshes_credentials_once(self):
        from apps.mobile_api import views
        credentials = mock.Mock(service_account_email='run@example', token='t')
        storage = mock.Mock()
        storage.bucket.blob.return_value.generate_signed_url.return_value = 'https://x'
        with mock.patch('google.auth.default', return_value=(credentials, None)):
            sign = views._media_url_signer()
            self.assertEqual([sign(storage, 'a'), sign(storage, 'b')], ['https://x', 'https://x'])
        self.assertEqual(credentials.refresh.call_count, 1)

    def test_a_signer_never_raises(self):
        from apps.mobile_api import views
        self.assertIsNone(views._media_url_signer()(None, 'a'))


class OfflineCopyQueryPlanTests(_OfflineCopyTestBase):
    """The two reads that touch big tables, asked of MySQL as it runs them.
    2026-11-06 was a list query reading document rows with fax text inline."""

    def _plan(self, run):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        if connection.vendor != 'mysql':
            self.skipTest('query plans are checked on MySQL, which production runs')
        with CaptureQueriesContext(connection) as queries:
            run()
        [sql] = [q['sql'] for q in queries.captured_queries if q['sql'].startswith('SELECT')]
        with connection.cursor() as cursor:
            cursor.execute('EXPLAIN FORMAT=TREE ' + sql)
            return cursor.fetchone()[0]

    def test_chart_files_come_from_the_index_alone(self):
        from apps.mobile_api import offline_copy
        for n in range(12):
            self._document('documents/%d.pdf' % n, patient=self.patient,
                           created=self.now - datetime.timedelta(days=n * 60))
        since = offline_copy.files_since(self.now)
        plan = self._plan(lambda: list(offline_copy._chart_document_rows(since)))
        self.assertIn('Covering index', plan, plan)
        self.assertIn('emr_doc_created_file_idx', plan, plan)

    def test_latest_visit_comes_from_the_patient_index(self):
        from django.db.models import Max
        for _ in range(5):
            Encounter.objects.create(physician=self.attending, patient=self.patient,
                                     transcript='words ' * 2000)
        plan = self._plan(lambda: list(
            Encounter.objects.order_by().values('patient_id').annotate(latest=Max('id'))))
        self.assertIn('Covering index', plan, plan)


class OfflineCopyStampTests(_OfflineCopyTestBase):
    """Each Mac's copy learns of a change from the stamp alone, so these
    writes must move it (they did not before 2026-11-22)."""

    def _stamped(self):
        return set(PatientMutationStamp.objects.values_list('patient_id', flat=True))

    def test_a_my_story_entry_stamps_its_chart(self):
        tab = MyStoryTab.objects.create(name='Social', patient=self.patient, author=self.attending)
        component = MyStoryTextComponent.objects.create(
            name='Work', tab=tab, patient=self.patient, author=self.attending)
        self.client.force_login(self.attending)
        url = '/api/patient/%d/my-story/%d/entry' % (self.patient.id, component.id)
        response = self.client.post(url, json.dumps({'text': 'retired'}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._stamped(), {self.patient.id})

    def test_an_empty_my_story_entry_stamps_nothing(self):
        tab = MyStoryTab.objects.create(name='Social', patient=self.patient, author=self.attending)
        component = MyStoryTextComponent.objects.create(
            name='Work', tab=tab, patient=self.patient, author=self.attending)
        self.client.force_login(self.attending)
        url = '/api/patient/%d/my-story/%d/entry' % (self.patient.id, component.id)
        response = self.client.post(url, json.dumps({'text': ' '}), content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._stamped(), set())

    def _label_on_two_charts(self):
        label = Label.objects.create(name='Imaging', css_class='todo-label-purple', is_all=True)
        ToDo.objects.create(patient=self.patient, todo='mri').labels.add(label)
        self._document('documents/x.pdf', patient=self.stranger_patient).labels.add(label)
        self._document('documents/pool.pdf', team=self.attending).labels.add(label)
        return label

    def _patch_label(self, label, body):
        self.client.force_login(self.attending)
        return self.client.patch('/api/labels/%d' % label.id, json.dumps(body),
                                 content_type='application/json')

    def test_renaming_a_label_stamps_every_chart_carrying_it(self):
        label = self._label_on_two_charts()
        self.assertEqual(self._patch_label(label, {'name': 'Radiology'}).status_code, 200)
        self.assertEqual(self._stamped(), {self.patient.id, self.stranger_patient.id})

    def test_recolouring_a_label_stamps_too(self):
        label = self._label_on_two_charts()
        self._patch_label(label, {'css_class': 'todo-label-red'})
        self.assertEqual(self._stamped(), {self.patient.id, self.stranger_patient.id})

    def test_an_unchanged_label_stamps_nothing(self):
        label = self._label_on_two_charts()
        self._patch_label(label, {'name': 'Imaging', 'is_all': True})
        self.assertEqual(self._stamped(), set())

    def test_touching_many_updates_old_stamps_and_creates_missing_ones(self):
        from emr.mutation_stamp import touch_patient_stamps
        long_ago = self.now - datetime.timedelta(days=30)
        PatientMutationStamp.objects.create(patient=self.patient, last_mutation_at=long_ago)
        touch_patient_stamps([self.patient.id, self.stranger_patient.id, None, self.patient.id])
        stamps = dict(PatientMutationStamp.objects.values_list('patient_id', 'last_mutation_at'))
        self.assertEqual(set(stamps), {self.patient.id, self.stranger_patient.id})
        self.assertGreater(stamps[self.patient.id], long_ago)

    def test_consolidate_labels_stamps_the_charts_it_repoints(self):
        from django.core.management import call_command
        Label.objects.create(name='Imaging', css_class='todo-label-purple', is_all=True)
        duplicate = Label.objects.create(name='Imaging', css_class='', is_all=False)
        ToDo.objects.create(patient=self.patient, todo='mri').labels.add(duplicate)
        call_command('consolidate_labels', stdout=io.StringIO())
        self.assertEqual(self._stamped(), set(), 'a dry run writes nothing')
        call_command('consolidate_labels', '--apply', stdout=io.StringIO())
        self.assertEqual(self._stamped(), {self.patient.id})


class CommandStampSweepTests(TestCase):
    """Every management command is in exactly one bucket, so a new job that
    writes chart data cannot forget the stamp: without it, no Mac's copy
    learns of the change for up to 30 days."""

    STAMPS = {
        'apply_icd_decisions', 'backfill_icd10', 'backfill_todo_accomplished_at',
        'consolidate_labels', 'heal_freetext_problems', 'map_top_500',
        'remap_retired_concepts', 'repair_icd10_codes', 'smoking_from_screening_reasons',
    }

    STAMPS_THROUGH = {
        'apply_usual_vital_pins': 'apply_usual_vitals writes an activity row, which stamps',
        'make_screening_todos': 'each todo it makes gets an activity row (add_todo_activity), which stamps',
        'send_records_requests': 'the only chart write is a follow-up todo, whose activity rows (add_todo_activity) stamp',
    }

    NO_CHART_WRITES = {
        'audit_dob': 'read-only report',
        'audit_doc_files': 'read-only report',
        'audit_encounter_audio': 'read-only report',
        'audit_image_files': 'read-only report',
        'backfill_document_sizes': 'a file size the list serializer would fill by itself',
        'build_todo_suggestion_stats': 'the suggestion table, not a chart',
        'setup_common_problems': 'the common-problem lists, not a chart',
        'check_offline_files': 'the missing-file list the offline copy leaves out, not a chart',
        'purge_deleted_documents': 'deleted PDFs past their undo time; a held document is on no chart',
        'check_ringcentral_fax': 'read-only report',
        'check_ringcentral_inbound': 'read-only report',
        'debug_encounter_events': 'read-only report',
        'doc_stats': 'read-only report',
        'dump_encounter_family_subset': 'read-only export',
        'encounter_stats': 'read-only report',
        'import_colon_screening': 'screening rows, which no chart copy holds (the app reads the screening list)',
        'import_prostate_notes': 'screening rows, which no chart copy holds (the app reads the screening list)',
        'import_inbound_faxes': 'pool documents, on no chart until assign (which stamps)',
        'inactivate_dormant_patients': 'active flags, which every offline chart list carries',
        'list_encounter_ids': 'read-only report',
        'list_sbr1_encounter_ids': 'read-only report',
        'list_user_ids': 'read-only report',
        'load_icd10_map': 'the code map, not stored codes',
        'load_snomed': 'terminology tables',
        'move_parked_faxes_to_office': 'faxes on no chart',
        'obs_stats': 'read-only report',
        'preview_sbr1_encounter_wipe': 'read-only report',
        'problem_stats': 'read-only report',
        'replay_todo_suggestions': 'read-only report',
        'report_chart_access': 'read-only report',
        'report_check_in_times': 'read-only report',
        'report_coverage_filler': 'read-only report',
        'report_document_renames': 'read-only report',
        'report_search_list_timing': 'read-only report',
        'screening_from_check_ins': 'screening rows, which no chart copy holds (the app reads the screening list)',
        'sync_team': 'access, which every offline chart list carries',
        'sync_openemr_registration': 'sends to OpenEMR; only the outbox row changes, never a chart',
        'todo_stats': 'read-only report',
        'user_stats': 'read-only report',
    }

    #: The June 2026 move off the old VM. Never run against a live practice
    #: again; one that had to be would need stamps first.
    RETIRED_IMPORTS = {
        'import_doc_family', 'import_encounter_family', 'import_misc_family',
        'import_mystory_family', 'import_obs_family', 'import_problem_family',
        'import_team_tables', 'import_todo_family', 'import_user_delta',
    }

    def _commands(self):
        import os
        import emr.management.commands as package
        folder = os.path.dirname(package.__file__)
        return {
            name[:-3]: os.path.join(folder, name) for name in os.listdir(folder)
            if name.endswith('.py') and not name.startswith('_')
        }

    def test_every_command_has_exactly_one_decision(self):
        buckets = [self.STAMPS, set(self.STAMPS_THROUGH), set(self.NO_CHART_WRITES), self.RETIRED_IMPORTS]
        commands = set(self._commands())
        self.assertEqual(commands - set().union(*buckets), set(),
                         'decide whether the new command must stamp the charts it changes')
        self.assertEqual(set().union(*buckets) - commands, set(), 'listed, but no such command')
        self.assertEqual(sum(len(b) for b in buckets), len(commands), 'in two buckets')

    def test_the_stamping_commands_really_stamp(self):
        commands = self._commands()
        for name in self.STAMPS:
            with open(commands[name]) as source:
                self.assertRegex(source.read(), r'touch_patient_stamps?\(', name)


class MobileProblemOrderTests(TestCase):
    """The chart's problem order (2026-11-24; `mobile_problem_order`).

    Owner decisions this pins: one order per chart, set by a physician; a
    problem never placed (NULL) is shown at the top, newest first; reordering
    changes nothing else about the problems.
    """

    def setUp(self):
        self.physician = User.objects.create_user(
            username='order_doc', password='top_secret', email='order_doc@example.com')
        self.patient = User.objects.create_user(
            username='order_pt', password='unused', email='order_pt@example.com')
        self.other_patient = User.objects.create_user(
            username='order_pt2', password='unused', email='order_pt2@example.com')
        _give_chart(self.physician, self.patient, self.other_patient)
        self.a, self.b, self.c = [
            Problem.objects.create(patient=self.patient, problem_name=name)
            for name in ('Asthma', 'Back pain', 'Cough')
        ]
        self.theirs = Problem.objects.create(
            patient=self.other_patient, problem_name='Their problem', sort_order=7)
        self.client = Client()
        self.client.login(username='order_doc', password='top_secret')

    def _post(self, ids, patient=None, client=None):
        pid = (patient or self.patient).id
        return (client or self.client).post(
            f'/api/patient/{pid}/problem-order',
            json.dumps({'problem_ids': ids}), content_type='application/json')

    def _orders(self, *problems):
        return [Problem.objects.get(id=p.id).sort_order for p in problems]

    def test_new_problems_have_no_place(self):
        self.assertEqual(self._orders(self.a, self.b, self.c), [None, None, None])

    def test_positions_follow_the_list(self):
        resp = self._post([self.c.id, self.a.id, self.b.id])
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)
        self.assertEqual(body['order'], [self.c.id, self.a.id, self.b.id])
        self.assertEqual(body['ignored'], [])
        self.assertEqual(self._orders(self.c, self.a, self.b), [0, 1, 2])

    def test_a_problem_left_out_keeps_its_place(self):
        """A problem added on another Mac after this list was made stays at
        the top (NULL); an inactive one keeps the place it had."""
        self.b.sort_order = 5
        self.b.is_active = False
        self.b.save()
        self._post([self.c.id, self.a.id])
        self.assertEqual(self._orders(self.c, self.a, self.b), [0, 1, 5])
        d = Problem.objects.create(patient=self.patient, problem_name='Dizziness')
        self._post([self.a.id, self.c.id])
        self.assertEqual(self._orders(self.a, self.c, d), [0, 1, None])

    def test_another_charts_ids_change_nothing(self):
        resp = self._post([self.theirs.id, self.a.id])
        body = json.loads(resp.content)
        self.assertEqual(body['order'], [self.a.id])
        self.assertEqual(body['ignored'], [self.theirs.id])
        self.assertEqual(self._orders(self.theirs, self.a), [7, 0])

    def test_duplicates_count_once(self):
        self._post([self.b.id, self.b.id, self.a.id])
        self.assertEqual(self._orders(self.b, self.a), [0, 1])

    def test_only_a_physician_may_reorder(self):
        for role in ('nurse', 'secretary', 'mid-level', 'admin'):
            user = User.objects.create_user(username='order_' + role, password='pw-12345678')
            UserProfile.objects.create(user=user, role=role)
            PhysicianTeam.objects.get_or_create(physician=self.physician, member=user)
            client = Client()
            client.login(username=user.username, password='pw-12345678')
            resp = self._post([self.c.id, self.b.id, self.a.id], client=client)
            self.assertEqual(resp.status_code, 404, role)
            self.assertEqual(json.loads(resp.content)['error'], 'problem_order_forbidden', role)
        self.assertEqual(self._orders(self.a, self.b, self.c), [None, None, None])

    def test_a_refusal_moves_no_stamp(self):
        nurse = User.objects.create_user(username='order_nurse2', password='pw-12345678')
        UserProfile.objects.create(user=nurse, role='nurse')
        PhysicianTeam.objects.get_or_create(physician=self.physician, member=nurse)
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        client = Client()
        client.login(username='order_nurse2', password='pw-12345678')
        self._post([self.a.id], client=client)
        self.assertFalse(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_reordering_moves_the_stamp(self):
        """Other Macs learn of it through /changed, and the offline copy
        through the chart's stamp."""
        PatientMutationStamp.objects.filter(patient=self.patient).delete()
        self._post([self.b.id, self.a.id])
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_reordering_changes_nothing_else(self):
        before = list(Problem.objects.filter(patient=self.patient).order_by('id').values_list(
            'id', 'problem_name', 'is_active', 'is_controlled', 'authenticated', 'concept_id'))
        activity = ProblemActivity.objects.count()
        self._post([self.c.id, self.b.id, self.a.id])
        after = list(Problem.objects.filter(patient=self.patient).order_by('id').values_list(
            'id', 'problem_name', 'is_active', 'is_controlled', 'authenticated', 'concept_id'))
        self.assertEqual(before, after)
        self.assertEqual(ProblemActivity.objects.count(), activity)

    def test_a_bad_body_is_refused(self):
        for bad in ('x', None, [1, 'two'], [True], list(range(1001))):
            resp = self.client.post(
                f'/api/patient/{self.patient.id}/problem-order',
                json.dumps({'problem_ids': bad}), content_type='application/json')
            self.assertEqual(resp.status_code, 400, repr(bad)[:40])

    def test_only_post(self):
        resp = self.client.get(f'/api/patient/{self.patient.id}/problem-order')
        self.assertEqual(resp.status_code, 405)

    def test_the_chart_pull_carries_the_order(self):
        self._post([self.b.id, self.a.id])
        resp = self.client.get(f'/api/patient/{self.patient.id}/full')
        self.assertEqual(resp.status_code, 200)
        orders = {p['id']: p['sort_order'] for p in json.loads(resp.content)['problems']}
        self.assertEqual(orders, {self.a.id: 1, self.b.id: 0, self.c.id: None})


def _screening_dob(age, days_after_birthday=10):
    """A Detroit-midnight date of birth (the storage canon) for someone `age` today."""
    from emr.screening import add_years
    day = add_years(timezone.localdate(), -age) - datetime.timedelta(days=days_after_birthday)
    return timezone.make_aware(datetime.datetime(day.year, day.month, day.day), timezone.get_default_timezone())


@override_settings(SCREENING_ENABLED=True)
class MobileScreeningRouteTests(TestCase):
    """The screening module's routes (2026-11-30; apps.mobile_api.screening).

    Owner decisions this pins: staff read and record; only physicians and
    mid-levels mark "not appropriate" or set a next due date or high risk; a
    report must be this chart's document; the status is worked out on read.
    """

    PW = 'top_secret'

    def setUp(self):
        def user(name, role):
            person = User.objects.create_user(username=name, password=self.PW, email='%s@example.com' % name)
            UserProfile.objects.create(user=person, role=role)
            return person
        self.doctor = user('scr_doc', 'physician')
        self.nurse = user('scr_nurse', 'nurse')
        self.midlevel = user('scr_np', 'mid-level')
        self.secretary = user('scr_sec', 'secretary')
        self.admin = user('scr_admin', 'admin')
        self.patient = user('scr_pt', 'patient')
        self.second = user('scr_pt2', 'patient')
        for member in (self.nurse, self.midlevel, self.secretary):
            PhysicianTeam.objects.create(physician=self.doctor, member=member)
        for patient in (self.patient, self.second):
            PatientController.objects.create(physician=self.doctor, patient=patient)
        UserProfile.objects.filter(user=self.patient).update(sex='female', date_of_birth=_screening_dob(56))
        UserProfile.objects.filter(user=self.second).update(sex='male', date_of_birth=_screening_dob(70))
        self.report = Document.objects.create(patient=self.patient, author=self.doctor,
                                              document_name='Colonoscopy report')
        self.their_report = Document.objects.create(patient=self.second, author=self.doctor,
                                                    document_name='SECOND CHART colonoscopy')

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

    def record(self, user=None, screening='colon', **body):
        body.setdefault('test_type', 'colonoscopy')
        body.setdefault('performed_on', (timezone.localdate() - datetime.timedelta(days=400)).isoformat())
        return self.send(user or self.nurse, 'POST', self.url('screening/%s/event' % screening), body)

    def test_switched_off_the_list_is_empty_and_writes_refused(self):
        with override_settings(SCREENING_ENABLED=False):
            listed = self.send(self.doctor, 'GET', self.url('screenings'))
            self.assertEqual(listed.json(), {'success': True, 'enabled': False, 'screenings': []})
            refused = self.record(self.doctor)
            self.assertEqual((refused.status_code, refused.json()), (503, {'error': 'screening_disabled'}))
        self.assertFalse(ScreeningEvent.objects.exists())

    def test_the_list_has_the_six_screenings_worked_out_today(self):
        response = self.send(self.secretary, 'GET', self.url('screenings')).json()
        self.assertEqual(response['rule_version'], 4)
        self.assertEqual([r['screening'] for r in response['screenings']],
                         ['colon', 'breast', 'cervix', 'lung', 'bone_density', 'aaa'])
        rows = {r['screening']: r for r in response['screenings']}
        self.assertEqual({k: r['status'] for k, r in rows.items()},
                         {'colon': 'due', 'breast': 'due', 'cervix': 'due', 'lung': 'needs_info',
                          'bone_density': 'not_yet_due', 'aaa': 'does_not_apply'})
        self.assertEqual(rows['lung']['missing'], ['smoking history'])
        self.assertEqual(response['patient']['age'], 56)
        self.assertIn('USPSTF', rows['colon']['rule']['source'])
        self.assertIn('DIFFERS', rows['colon']['rule']['aafp'])
        self.assertEqual(rows['colon']['rule']['code'], 'Z12.11')
        self.assertGreater(rows['colon']['days_overdue'], 0)

    def test_staff_record_a_result_and_it_counts(self):
        response = self.record(self.nurse, result='normal', result_detail='no polyps')
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body['screening']['status'], 'up_to_date')
        self.assertEqual((body['event']['source'], body['event']['entered_by_name'], body['already']),
                         ('staff', 'scr_nurse', False))
        self.assertEqual(body['screening']['covering_event_id'], body['event']['id'])
        self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_with_a_chart_document_it_is_a_report(self):
        event = self.record(document_id=self.report.id).json()['event']
        self.assertEqual((event['source'], event['document_id'], event['document_name'], event['patient_reported']),
                         ('report', self.report.id, 'Colonoscopy report', False))

    def test_another_chart_s_document_is_refused(self):
        response = self.record(self.doctor, document_id=self.their_report.id)
        self.assertEqual((response.status_code, response.json()['error']), (404, 'document_not_on_chart'))
        self.assertFalse(ScreeningEvent.objects.exists())

    def test_what_is_not_a_screening_test_is_refused(self):
        cases = [
            (dict(screening='nose'), 404, 'unknown_screening'),
            (dict(test_type='mammogram'), 400, 'bad_test_type'),
            (dict(performed_on=(timezone.localdate() + datetime.timedelta(days=1)).isoformat()), 400, 'date_in_future'),
            (dict(performed_on='1950-01-01'), 400, 'before_birth'),
            (dict(performed_on='last spring'), 400, 'bad_date'),
            (dict(result='fine'), 400, 'bad_result'),
        ]
        for body, status, error in cases:
            response = self.record(**body)
            with self.subTest(body=body):
                self.assertEqual((response.status_code, response.json()['error']), (status, error))
        self.assertFalse(ScreeningEvent.objects.exists())
        self.assertFalse(PatientMutationStamp.objects.filter(patient=self.patient).exists())

    def test_a_retry_returns_the_first_row_and_another_chart_s_key_is_refused(self):
        key = '5c1e3a2b-8d4f-4c6a-9b7e-0f1a2b3c4d5e'
        first = self.record(client_uuid=key).json()
        again = self.record(client_uuid=key).json()
        self.assertEqual((again['already'], again['event']['id']), (True, first['event']['id']))
        self.assertEqual(ScreeningEvent.objects.count(), 1)
        response = self.send(self.doctor, 'POST', self.url('screening/colon/event', self.second),
                             {'test_type': 'fit', 'performed_on': '2025-01-02', 'client_uuid': key})
        self.assertEqual((response.status_code, response.json()['error']), (409, 'client_uuid_reused'))
        self.assertEqual(ScreeningEvent.objects.get().patient_id, self.patient.id)

    def test_declined_is_due_again_in_a_year_and_can_be_taken_back(self):
        body = self.send(self.secretary, 'POST', self.url('screening/breast/declined'), {}).json()
        row = body['screening']
        self.assertEqual((row['status'], row['plan']['declined_by_name']), ('declined', 'scr_sec'))
        from emr.screening import add_years
        self.assertEqual(row['due_on'], add_years(timezone.localdate(), 1).isoformat())
        back = self.send(self.secretary, 'POST', self.url('screening/breast/declined'), {'declined': False}).json()
        self.assertEqual((back['screening']['status'], back['screening']['plan']['declined_on']), ('due', None))

    def test_only_physicians_and_mid_levels_mark_not_appropriate(self):
        path = self.url('screening/cervix/not-appropriate')
        for user in (self.nurse, self.secretary, self.admin):
            response = self.send(user, 'POST', path, {'reason': 'Hysterectomy'})
            with self.subTest(user=user.username):
                self.assertEqual((response.status_code, response.json()['error']),
                                 (404, 'physicians_and_mid_levels_only'))
        self.assertFalse(ScreeningPlan.objects.exists())
        marked = self.send(self.midlevel, 'POST', path, {'reason': 'Hysterectomy'}).json()['screening']
        self.assertEqual((marked['status'], marked['plan']['not_appropriate_by_name'], marked['reason']),
                         ('not_appropriate', 'scr_np', 'Not appropriate: Hysterectomy.'))
        undone = self.send(self.doctor, 'POST', path, {'not_appropriate': False}).json()['screening']
        self.assertEqual((undone['status'], undone['plan']['not_appropriate']), ('due', False))

    def test_a_physician_sets_the_next_due_date_or_high_risk(self):
        path = self.url('screening/colon/plan')
        refused = self.send(self.nurse, 'POST', path, {'next_due': '2030-05-01'})
        self.assertEqual(refused.status_code, 404)
        row = self.send(self.doctor, 'POST', path, {'next_due': '2030-05-01'}).json()['screening']
        self.assertEqual((row['due_on'], row['due_basis'], row['plan']['next_due_set_by_name']),
                         ('2030-05-01', 'physician', 'scr_doc'))
        cleared = self.send(self.doctor, 'POST', path, {'next_due': None}).json()['screening']
        self.assertEqual((cleared['due_basis'], cleared['plan']['next_due']), ('start', None))
        self.assertEqual(self.send(self.doctor, 'POST', path, {}).json()['error'], 'nothing_to_change')
        risky = self.send(self.midlevel, 'POST', path, {'risk': 'high', 'risk_factors': 'Father, colon cancer at 52'})
        plan = risky.json()['screening']['plan']
        self.assertEqual((plan['risk'], plan['risk_set_by_name'], plan['risk_factors']),
                         ('high', 'scr_np', 'Father, colon cancer at 52'))

    def test_high_risk_screens_outside_the_group(self):
        aaa = self.screenings()['aaa']
        self.assertEqual(aaa['status'], 'does_not_apply')
        self.send(self.doctor, 'POST', self.url('screening/aaa/plan'), {'risk': 'high'})
        self.assertEqual(self.screenings()['aaa']['status'], 'due')

    def test_notes(self):
        key = '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d'
        body = self.send(self.secretary, 'POST', self.url('screening/colon/note'),
                         {'text': 'Wants to do Cologuard', 'client_uuid': key}).json()
        self.assertEqual((body['note']['text'], body['note']['author_name']), ('Wants to do Cologuard', 'scr_sec'))
        again = self.send(self.secretary, 'POST', self.url('screening/colon/note'),
                          {'text': 'Wants to do Cologuard', 'client_uuid': key}).json()
        self.assertTrue(again['already'])
        self.assertEqual(ScreeningNote.objects.count(), 1)
        empty = self.send(self.secretary, 'POST', self.url('screening/colon/note'), {'text': '  '})
        self.assertEqual(empty.json()['error'], 'text_required')
        self.assertEqual(len(self.screenings()['colon']['notes']), 1)

    def test_a_report_linked_to_what_the_patient_said(self):
        told = ScreeningEvent.objects.create(
            patient=self.patient, screening='colon', test_type='colonoscopy',
            performed_on=timezone.localdate() - datetime.timedelta(days=3 * 365),
            reported_range='1–3 years ago', source='patient')
        listed = self.screenings()['colon']['events'][0]
        self.assertTrue(listed['patient_reported'])
        path = self.url('screening-event/%d/document' % told.id)
        linked = self.send(self.nurse, 'POST', path, {'document_id': self.report.id,
                                                      'performed_on': '2024-02-03', 'result': 'normal'}).json()
        event = linked['event']
        self.assertEqual((event['source'], event['patient_reported'], event['document_id'],
                          event['performed_on'], event['reported_range']),
                         ('patient', False, self.report.id, '2024-02-03', ''))
        unlinked = self.send(self.nurse, 'DELETE', path).json()['event']
        self.assertEqual((unlinked['document_id'], unlinked['patient_reported']), (None, True))

    def test_a_link_never_crosses_charts(self):
        theirs = ScreeningEvent.objects.create(patient=self.second, screening='colon', test_type='fit',
                                               performed_on='2025-01-02', source='staff')
        mine = ScreeningEvent.objects.create(patient=self.patient, screening='colon', test_type='fit',
                                             performed_on='2025-01-02', source='staff')
        through_mine = self.send(self.doctor, 'POST', self.url('screening-event/%d/document' % theirs.id),
                                 {'document_id': self.report.id})
        self.assertEqual(through_mine.status_code, 404)
        their_document = self.send(self.doctor, 'POST', self.url('screening-event/%d/document' % mine.id),
                                   {'document_id': self.their_report.id})
        self.assertEqual((their_document.status_code, their_document.json()['error']),
                         (404, 'document_not_on_chart'))
        self.assertFalse(ScreeningEvent.objects.filter(document__isnull=False).exists())

    def test_a_report_moved_to_another_chart_is_no_longer_named(self):
        self.record(document_id=self.report.id)
        Document.objects.filter(pk=self.report.pk).update(patient=self.second, document_name='MOVED AWAY')
        response = self.send(self.nurse, 'GET', self.url('screenings'))
        event = {r['screening']: r for r in response.json()['screenings']}['colon']['events'][0]
        self.assertEqual((event['document_id'], event['document_moved'], event['document_name']), (None, True, ''))
        self.assertNotIn(b'MOVED AWAY', response.content)

    def test_patients_get_json_404_and_the_signed_out_the_sign_in_page(self):
        own = self.send(self.patient, 'GET', self.url('screenings'))
        self.assertEqual((own.status_code, own.json()), (404, {'error': 'not_found'}))
        self.assertEqual(self.send(self.patient, 'POST', self.url('screening/colon/note'), {'text': 'x'}).status_code, 404)
        signed_out = self.send(None, 'GET', self.url('screenings'))
        self.assertEqual(signed_out.status_code, 302)

    def test_staff_without_the_chart_are_refused_by_the_gate(self):
        outsider = User.objects.create_user(username='scr_out', password=self.PW)
        UserProfile.objects.create(user=outsider, role='nurse')
        response = self.send(outsider, 'GET', self.url('screenings'))
        self.assertEqual((response.status_code, response.json()), (404, {'error': 'patient_unavailable'}))

    def test_smoking_answers_on_the_wellness_form_decide_lung_screening(self):
        CheckInSession.objects.create(
            patient=self.second, form_key='awv', status='submitted', client_uuid='awv-smoke',
            submitted_at=timezone.now() - datetime.timedelta(days=3),
            answers=json.dumps({'tobacco': 'I used to, but I quit', 'pack_years': 30,
                                'quit_year': timezone.localdate().year - 5}))
        response = self.send(self.doctor, 'GET', self.url('screenings', self.second)).json()
        rows = {r['screening']: r for r in response['screenings']}
        self.assertEqual((rows['lung']['status'], rows['aaa']['status']), ('due', 'due'))
        self.assertEqual(response['patient']['smoking']['status'], 'former')
        self.assertIn('Medicare wellness form', response['patient']['smoking']['from'])

    # --- the check-off's "ordered", and the open orders (2026-12-02) ---

    def test_any_staff_role_records_an_order_and_the_screening_shows_ordered(self):
        response = self.send(self.secretary, 'POST', self.url('screening/colon/ordered'), {})
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()['screening']
        self.assertEqual(row['status'], 'ordered')
        self.assertEqual(row['plan']['ordered_on'], timezone.localdate().isoformat())
        self.assertEqual(row['plan']['ordered_by_name'], self.secretary.username)
        undone = self.send(self.nurse, 'POST', self.url('screening/colon/ordered'), {'ordered': False}).json()
        self.assertEqual((undone['changed'], undone['screening']['status']), (True, 'due'))
        self.assertIsNone(ScreeningPlan.objects.get(patient=self.patient, screening='colon').ordered_on)

    def test_an_order_date_cannot_be_in_the_future_and_undoing_nothing_changes_nothing(self):
        later = (timezone.localdate() + datetime.timedelta(days=1)).isoformat()
        refused = self.send(self.nurse, 'POST', self.url('screening/colon/ordered'), {'ordered_on': later})
        self.assertEqual((refused.status_code, refused.json()['error']), (400, 'date_in_future'))
        nothing = self.send(self.nurse, 'POST', self.url('screening/breast/ordered'), {'ordered': False}).json()
        self.assertEqual(nothing['changed'], False)
        self.assertFalse(ScreeningPlan.objects.exists())

    def test_ordered_is_refused_when_switched_off_and_for_a_patient(self):
        with override_settings(SCREENING_ENABLED=False):
            off = self.send(self.nurse, 'POST', self.url('screening/colon/ordered'), {})
            self.assertEqual(off.status_code, 503)
        own = self.send(self.patient, 'POST', self.url('screening/colon/ordered'), {})
        self.assertEqual(own.status_code, 404)

    def test_each_screening_lists_its_open_orders(self):
        from emr.models import ScreeningTodo
        fit = Problem.objects.create(patient=self.patient, problem_name='Fit and well', concept_id='102499006')
        fresh = ToDo.objects.create(patient=self.patient, problem=fit, todo='Screening mammogram')
        stale = ToDo.objects.create(patient=self.patient, problem=fit, todo='Mammogram')
        ToDo.objects.filter(id=stale.id).update(created_on=timezone.now() - datetime.timedelta(days=500))
        made = ToDo.objects.create(patient=self.patient, problem=fit, todo='Renamed by someone')
        ScreeningTodo.objects.create(patient=self.patient, screening='colon', cycle='x', due_on=timezone.localdate(),
                                     todo=made)
        ToDo.objects.create(patient=self.patient, problem=fit, todo='Colonoscopy', accomplished=True)
        ToDo.objects.create(patient=self.second, problem=fit, todo='Colonoscopy')
        rows = self.screenings()
        self.assertEqual([(o['id'], o['kind'], o['blocks']) for o in rows['breast']['open_todos']],
                         [(fresh.id, 'matched', True), (stale.id, 'matched', False)])
        self.assertEqual([(o['id'], o['kind'], o['title']) for o in rows['colon']['open_todos']],
                         [(made.id, 'automatic', 'Renamed by someone')])
        self.assertEqual(rows['cervix']['open_todos'], [])

    def test_the_list_says_when_the_module_was_launched(self):
        with override_settings(SCREENING_LAUNCHED_ON='2027-01-05'):
            self.assertEqual(self.send(self.nurse, 'GET', self.url('screenings')).json()['launched_on'], '2027-01-05')
        with override_settings(SCREENING_LAUNCHED_ON=''):
            self.assertIsNone(self.send(self.nurse, 'GET', self.url('screenings')).json()['launched_on'])


class CheckInScreeningHistoryTests(_HandOffBase):
    """Screening history the patient gives on a wellness form becomes
    patient-reported screening events (2026-11-30; emr.screening_check_in).

    The questions themselves are segment A's; here the wellness form is
    given fixture questions under the keys the module reads.
    """

    SCREENING_PAGE = {'title': 'Screenings', 'fields': [
        {'key': 'colon_screened', 'type': 'yesno', 'required': False,
         'label': 'Have you had a colonoscopy or a stool test for colon cancer?'},
        {'key': 'colon_test', 'type': 'choice', 'required': False,
         'show_if': {'key': 'colon_screened', 'equals': True}, 'label': 'Which one?',
         'options': ['A colonoscopy', 'A stool test, such as FIT or Cologuard', 'A CT colonography', 'Not sure']},
        {'key': 'colon_when', 'type': 'choice', 'required': False,
         'show_if': {'key': 'colon_screened', 'equals': True}, 'label': 'When?',
         'options': ['In the past year', '1–3 years ago', '3–5 years ago', '5–10 years ago',
                     'More than 10 years ago']},
        {'key': 'mammogram_last', 'type': 'choice', 'required': False, 'label': 'Your last mammogram',
         'options': ['In the past year', '1–2 years ago', 'More than 2 years ago', 'Never', 'Not sure']},
        {'key': 'hysterectomy', 'type': 'yesno', 'required': False,
         'label': 'Have you had a hysterectomy that removed your cervix?'},
        {'key': 'pack_years', 'type': 'number', 'required': False, 'min': 0, 'max': 200, 'label': 'Pack-years'},
    ]}
    SCREENING_ANSWERS = {'colon_screened': True, 'colon_test': 'A colonoscopy', 'colon_when': '5–10 years ago',
                         'mammogram_last': '1–2 years ago', 'hysterectomy': True, 'pack_years': 30}

    def setUp(self):
        super().setUp()
        import copy
        from emr import check_in_forms
        awv = copy.deepcopy(check_in_forms.FORMS['awv'])
        awv['pages'].append(copy.deepcopy(self.SCREENING_PAGE))
        patcher = mock.patch.dict(check_in_forms.FORMS, {'awv': awv})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _submitted_awv(self, client_uuid='awv-scr'):
        sid = self._sent_ids(['awv'], client_uuid=client_uuid, meds=CheckInAwvTests.MEDS, medicare=True)[0]
        self.assertEqual(self._verify(sid).status_code, 200)
        answers = dict(CheckInAwvTests.STEADI_ALL, **CheckInAwvTests.ANSWERS)
        answers.update(self.SCREENING_ANSWERS)
        response = self._submit(sid, answers=answers)
        self.assertEqual(response.status_code, 200, response.content)
        return sid

    @override_settings(SCREENING_ENABLED=True)
    def test_submitting_records_what_the_patient_said(self):
        sid = self._submitted_awv()
        events = {e.screening: e for e in ScreeningEvent.objects.filter(patient=self.patient)}
        self.assertEqual(set(events), {'colon', 'breast'})
        from emr.screening import add_years
        today = timezone.localdate()
        self.assertEqual((events['colon'].test_type, events['colon'].performed_on, events['colon'].reported_range),
                         ('colonoscopy', add_years(today, -10), '5–10 years ago'))
        self.assertEqual((events['breast'].performed_on, events['breast'].source), (add_years(today, -2), 'patient'))
        self.assertEqual({e.check_in_session_id for e in events.values()}, {sid})
        note = ScreeningNote.objects.get(patient=self.patient)
        self.assertIn('hysterectomy', note.text)
        # The form itself is filed as always.
        self.assertIsNotNone(CheckInSession.objects.get(pk=sid).document_id)

    def test_with_the_module_off_nothing_is_recorded_until_the_catch_up(self):
        sid = self._submitted_awv()
        self.assertFalse(ScreeningEvent.objects.exists())
        from django.core.management import call_command
        out = io.StringIO()
        call_command('screening_from_check_ins', stdout=out)
        self.assertIn('%-30s: 2' % 'events to record', out.getvalue())
        self.assertFalse(ScreeningEvent.objects.exists())
        call_command('screening_from_check_ins', '--apply', stdout=io.StringIO())
        self.assertEqual(ScreeningEvent.objects.filter(check_in_session_id=sid).count(), 2)
        call_command('screening_from_check_ins', '--apply', stdout=out)
        self.assertEqual(ScreeningEvent.objects.count(), 2)

    @override_settings(SCREENING_ENABLED=True)
    def test_a_failure_here_never_costs_the_patient_the_form(self):
        with mock.patch('emr.screening_check_in.record', side_effect=RuntimeError('broken')):
            sid = self._submitted_awv()
        session = CheckInSession.objects.get(pk=sid)
        self.assertEqual(session.status, 'submitted')
        self.assertIsNotNone(session.document_id)
        self.assertFalse(ScreeningEvent.objects.exists())
