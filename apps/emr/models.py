"""
Copyright (c) Small Brain Records 2014-2018 Kevin Perdue, James Ryan with contributors Timothy Clemens and Dinh Ngoc Anh

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <http://www.gnu.org/licenses/>
"""
import ast
import mimetypes
import os

import reversion
from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone
from mptt.models import MPTTModel, TreeForeignKey

from emr.managers import AOneCManager, ProblemManager, ProblemNoteManager, EncounterManager, \
    TodoManager, ColonCancerScreeningManager, ColonCancerStudyManager

# DATA
ROLE_CHOICES = (
    ('patient', 'Patient'),
    ('physician', 'Physician'),
    ('mid-level', 'Mid Level PA/NP'),
    ('nurse', 'Nurse'),
    ('secretary', 'Secretary'),
    ('admin', 'Admin'),)

SEX_CHOICES = (
    ('male', 'Male'),
    ('female', 'Female'),)

BY_CHOICES = (
    ('patient', 'patient'),
    ('physician', 'physician'),)

NOTE_TYPE_CHOICES = (
    ('wiki', 'Wiki'),
    ('history', 'History'),)

COMMON_PROBLEM_TYPE_CHOICES = (
    ('acute', 'Acute'),
    ('chronic', 'Chronic'),)

RISK_CHOICES = (
    ('normal', 'Normal'),
    ('high', 'High'),)

# Patient target INR goal(used within INR widget)
TARGET_CHOICES = (
    (1, '2-3'),
    (0, '2.5-3.5')
)

# Place where the item(Todo, Note, Value...) is generated
BELONG_TO = (
    (0, ''),
    (1, 'inr_widget')
)

# Observation type
OBSERVATION_TYPES = [
    {
        'name': 'a1c',
        'loinc_code': '4548-4',
    },
    {
        'name': 'heart rate',
        'unit': [
            'bpm',
        ],
        'loinc_code': '8867-4',
    },
    {
        'name': 'blood pressure',
        'unit': [
            'mmHg',
        ],
        'loinc_code': '85354-9',
        'components': [
            {
                'name': 'systolic',
                'loinc_code': '8480-6',
            },
            {
                'name': 'diastolic',
                'loinc_code': '8462-4',
            },
        ],
    },
    {
        'name': 'respiratory rate',
        'unit': [
            'breaths/min',
        ],
        'loinc_code': '9279-1',
    },
    {
        'name': 'body temperature',
        'unit': [
            'F',
            'C',
        ],
        'loinc_code': '8310-5',
    },
    {
        'name': 'height',
        'unit': [
            'in',
            'ft',
            'cm',
        ],
        'loinc_code': '8302-2',
    },
    {
        'name': 'weight',
        'unit': [
            'lb',
            'kg',
        ],
        'loinc_code': '3141-9',
    },
    {
        'name': 'body mass index',
        'unit': [
            'bmi',
        ],
        'loinc_code': '39156-5',
    },
    {
        'name': 'oxygen saturation',
        'unit': [
            '%',
        ],
        'loinc_code': '59408-5',
    },
    {
        'name': 'PHQ-2',
        'loinc_code': '55757-9',
        'unit': [],
        'color': '#FFFF00'
    }
]

VIEW_STATUS = (
    (0, 'New'),
    (1, 'Seen'),
    (2, 'Viewed')
)

RECORDER_STATUS = (
    (0, 'isRecording'),
    (1, 'isPaused'),
    (2, 'isStopped')
)
# Medication concept id set used on INR related problem
MEDICATION_BLEEDING_RISK = {375383004, 375379004, 375378007, 319735007, 375374009,
                            319734006, 375380001, 375375005, 319733000, 319736008}


# UTILITIES
def get_path(instance, filename):
    try:
        return '%s/%s/%s' % (
            instance.patient.id, instance.problem.id, filename)
    except:
        return '%s/%s' % (instance.patient.id, filename)


def set_problem_image_path(instance, filename):
    """PHI-safe upload path generator for PatientImage rows uploaded via the
    mobile API (PR-2, 2026-06-08). Replaces the legacy `get_path` which
    encoded patient and problem IDs into the GCS object key — those IDs
    appear in raw Cloud Storage audit logs and constitute a PHI leak.
    New uploads land at `images/<uuid>.jpg`; pre-PR-2 rows keep their old
    patient-keyed paths in-place since `upload_to` only runs at write time.
    """
    import uuid as _uuid
    return 'images/{0}.jpg'.format(_uuid.uuid4())


def set_document_path(instance, filename):
    if instance.patient is not None:
        return "{0}/documents/{1}".format(instance.patient.id, filename)
    else:
        return "documents/{0}".format(filename)


def set_document_path_uuid(instance, filename):
    """PHI-safe upload path for Document.document used by the PR-4 mobile
    upload endpoint (2026-06-08). Replaces the original "documents/<filename>"
    pattern (which embeds the user-supplied filename in the GCS object key —
    that name often carries patient identifiers from the source camera /
    scanner). The extension is preserved so downstream renderers (PDF.js,
    image viewers, Office tools) get the right MIME and handle the file
    correctly. Pre-PR-4 rows retain their original paths in-place.
    """
    import os as _os
    import uuid as _uuid
    ext = _os.path.splitext(filename)[1].lower() or '.bin'
    return 'documents/{0}{1}'.format(_uuid.uuid4(), ext)


class ListField(models.TextField):
    description = "Stores a python list"

    def __init__(self, *args, **kwargs):
        super(ListField, self).__init__(*args, **kwargs)

    def from_db_value(self, value, expression, connection, context):
        if not value:
            value = []

        if isinstance(value, list):
            return value

        return ast.literal_eval(value)

    def to_python(self, value):
        if not value:
            value = []

        if isinstance(value, list):
            return value

        return ast.literal_eval(value)

    def get_prep_value(self, value):
        if value is None:
            return value

        return unicode(value)

    def value_to_string(self, obj):
        value = self._get_val_from_obj(obj)
        return self.get_db_prep_value(value)


# Resources https://www.hl7.org/fhir/resourcelist.html

class MaritalStatus(models.Model):
    code = models.CharField(max_length=1, null=True, blank=True)
    display = models.CharField(max_length=20, null=True, blank=True)
    definition = models.CharField(max_length=64, null=True, blank=True)


class UserProfile(models.Model):
    user = models.OneToOneField(User, related_name="profile", on_delete=models.CASCADE)
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='patient')
    data = models.TextField(blank=True)
    cover_image = models.ImageField(upload_to='cover_image/', default='/static/images/cover.png')
    portrait_image = models.ImageField(upload_to='cover_image/', default='/static/images/avatar.png')
    summary = models.TextField(blank=True)
    sex = models.CharField(max_length=6, choices=SEX_CHOICES, blank=True)
    date_of_birth = models.DateTimeField(null=True, blank=True)
    deceased_date = models.DateTimeField(null=True, blank=True)
    marital_status = models.ForeignKey(
    MaritalStatus,
    null=True,
    blank=True,
    on_delete=models.SET_NULL,
)
    phone_number = models.CharField(max_length=20, blank=True)
    note = models.TextField(null=True, blank=True)
    active_reason = models.TextField(null=True, blank=True)
    inr_target = models.PositiveIntegerField(choices=TARGET_CHOICES, default=1)
    last_access_tagged_todo = models.DateTimeField(null=True, blank=True)
    insurance_medicare = models.BooleanField(default=False)
    insurance_note = models.TextField(blank=True)

    # Client-stamped UUID for idempotent registration retries (mobile Add
    # User flow). Same contract as Encounter/ObservationValue.client_uuid:
    # a retried create whose first response was lost returns the existing
    # row instead of 409ing (2026-07-22, PLAN_PATIENT_ACCESS_AND_DECODE).
    client_uuid = models.UUIDField(null=True, blank=True, unique=True, db_index=True)

    # Provider (physician) identity fields. Used by the mobile print pipeline
    # so any team member can produce documents signed by their physician.
    credentials = models.CharField(max_length=20, blank=True)
    npi_number = models.CharField(max_length=20, blank=True)
    signature_image = models.ImageField(upload_to='signatures/', blank=True, null=True)

    # Practice info — flat denormalized fields on the physician's profile.
    # Team members printing on behalf of a physician resolve these via the
    # PatientController/PhysicianTeam chain in the iOS OrderRequisitionView.
    practice_name = models.CharField(max_length=200, blank=True)
    practice_street_address = models.CharField(max_length=200, blank=True)
    practice_city = models.CharField(max_length=100, blank=True)
    practice_state = models.CharField(max_length=50, blank=True)
    practice_zip = models.CharField(max_length=20, blank=True)
    practice_phone = models.CharField(max_length=20, blank=True)
    practice_fax = models.CharField(max_length=20, blank=True)

    # auto_now bumps on any save — used as the cache-bust version param
    # appended to signature_url so iOS image caches invalidate when the
    # physician redraws their signature (or changes any profile field —
    # cheap to over-bust: signature PNGs are ~5–30 KB).
    updated_at = models.DateTimeField(auto_now=True, null=True, blank=True)

    def __unicode__(self):
        return '%s' % (self.user.get_full_name())

    def save(self, *args, **kwargs):
        # A photo this save replaces is copied into PortraitHistory FIRST,
        # whoever is saving (2026-11-20, see emr.portrait_history). Raises,
        # and so saves nothing, if the old photo could not be kept.
        update_fields = kwargs.get('update_fields')
        if self.pk and (update_fields is None or 'portrait_image' in update_fields):
            from emr.portrait_history import keep_replaced_portrait
            keep_replaced_portrait(self)
        super().save(*args, **kwargs)


# Many To Many Relation
class PatientController(models.Model):
    patient = models.ForeignKey(User, related_name='patient_physicians', on_delete=models.CASCADE)
    physician = models.ForeignKey(User, related_name='physician_patients', on_delete=models.CASCADE)
    author = models.BooleanField(default=False)


class PhysicianTeam(models.Model):
    # Need to add  save_admin to check if member is physician
    physician = models.ForeignKey(User, related_name='physician_helpers', on_delete=models.CASCADE)
    member = models.ForeignKey(User, related_name='user_leaders', on_delete=models.CASCADE)


class AccessLog(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    datetime = models.DateTimeField(auto_now_add=True)
    summary = models.TextField()

    def __unicode__(self):
        return '%s %s %s' % (self.user.username, self.datetime, self.summary)


class Encounter(models.Model):
    physician = models.ForeignKey(User, related_name="physician_encounters", on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name="patient_encounters", on_delete=models.CASCADE)
    starttime = models.DateTimeField(auto_now_add=True)
    stoptime = models.DateTimeField(null=True, blank=True)
    audio = models.FileField(upload_to=get_path, blank=True)
    audio_played_count = models.IntegerField(default=0)
    recorder_status = models.IntegerField(choices=RECORDER_STATUS, default=0)
    video = models.FileField(upload_to=get_path, blank=True)
    note = models.TextField(blank=True)
    transcript = models.TextField(blank=True, default='')
    # Client-stamped UUID for idempotent retry. iOS sends the local SwiftData
    # syncID here; server does update_or_create(client_uuid=...) so a retried
    # POST after a network blip can't create a duplicate row.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True, db_index=True)
    # Logical end of the recording, in seconds from the start of the audio.
    # Set when a physician forgot to stop and the tail of the file is not part
    # of the visit. NULL = no mark = the whole file is the encounter. The audio
    # file itself is never altered; every client clamps playback, waveform,
    # duration display, transcript and audio export to this offset. Only the
    # recording physician may change it (see mobile_update_encounter).
    audio_end_offset = models.FloatField(null=True, blank=True)
    # deprecated should be loaded dynamically instead of storing in specific table
    encounter_document = models.ManyToManyField('ObservationValue', through='EncounterObservationValue')

    objects = EncounterManager()

    def __unicode__(self):
        return 'Patient: %s Time: %s' % (
            self.patient.get_full_name(), self.physician.get_full_name())

    def is_active(self):
        if self.stoptime:
            return False
        else:
            return True

    def duration(self):
        if self.stoptime:
            # Ignore microsecond part, min to seond
            return str(self.stoptime.replace(microsecond=0) - self.starttime.replace(microsecond=0))
        else:
            return 0


class EncounterEvent(models.Model):
    encounter = models.ForeignKey(Encounter, related_name='encounter_events', null=True, blank=True, on_delete=models.SET_NULL)

    datetime = models.DateTimeField(auto_now_add=True)
    summary = models.TextField(default='')

    is_favorite = models.BooleanField(default=False)
    name_favorite = models.TextField(null=True, blank=True)

    timestamp = models.DateTimeField(null=True, blank=True)
    # Client-stamped UUID for idempotent retry — see Encounter.client_uuid.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True, db_index=True)

    def __unicode__(self):
        return unicode(self.summary)

    def video_seconds(self):
        if self.timestamp:
            time_diff = self.timestamp - self.encounter.starttime
        else:
            time_diff = self.datetime - self.encounter.starttime
        x = int(time_diff.total_seconds())
        return x

    def video_timestamp(self):
        seconds = self.video_seconds()
        h = seconds // 60
        s = seconds % 60
        if s < 10:
            s = '0' + str(s)
        return '%s:%s' % (h, s)


class EncounterTranscriptTiming(models.Model):
    """When each word of an encounter's transcript was spoken.

    One row per encounter, written by the recording physician's Mac after it
    re-transcribes the visit asking Apple's recogniser for per-word timing
    (Settings -> Transcribe). The app is the only producer and the only
    reader; nothing on the server interprets the words.

    **A side table, not columns on Encounter.** `mobile_patient_full` selects
    whole Encounter rows on every chart open, so a large column there would
    be read from MySQL for a serializer that never uses it. A one-to-one
    reverse relation costs a chart open nothing.

    **The row carries the words themselves, not offsets into
    `Encounter.transcript`.** Several writers set the transcript knowing
    nothing about timing (the end-mark flow, another Mac's transcript push,
    the ordinary encounter PATCH), and one differing character would shift
    every later word. So the two are kept equal by rule instead:

      * `mobile_encounter_transcript_timing` writes the transcript and this
        row together, and refuses unless `' '.join(words) == transcript`;
      * any other write that CHANGES the transcript, the end mark or the
        audio deletes this row (see `_drop_transcript_timing`), which puts
        the visit back on the untimed list.

    `transcript_sha256` lets a client check its own copy of the transcript
    against the timing it holds without comparing the text.

    `outcome` also records the two ways a visit is finished WITHOUT timing,
    so the pass stops meeting it: `silent` (transcribed cleanly to no words)
    and `no_audio` (the stored object is missing, verified server-side).
    Without these the "remaining" count could never reach zero.

    `payload` (outcome `timed` only) is compact JSON with four parallel
    arrays, one entry per word:
        words         the word, exactly as it appears in the transcript
        starts_ms     start, milliseconds from the start of the audio (-1 unknown)
        durations_ms  length in milliseconds (-1 unknown)
        confidences   recogniser confidence 0-100 (-1 unknown)
    """
    OUTCOME_TIMED = 'timed'
    OUTCOME_SILENT = 'silent'
    OUTCOME_NO_AUDIO = 'no_audio'
    OUTCOME_CHOICES = (
        (OUTCOME_TIMED, 'Timed'),
        (OUTCOME_SILENT, 'Silent'),
        (OUTCOME_NO_AUDIO, 'No audio'),
    )

    encounter = models.OneToOneField(
        Encounter, related_name='transcript_timing', on_delete=models.CASCADE)
    outcome = models.CharField(
        max_length=16, choices=OUTCOME_CHOICES, default=OUTCOME_TIMED)
    format_version = models.PositiveSmallIntegerField(default=1)
    transcript_sha256 = models.CharField(max_length=64, blank=True, default='')
    word_count = models.PositiveIntegerField(default=0)
    payload = models.TextField(blank=True, default='')
    # Length of the audio file the client actually opened, which the
    # start/stop timestamps only approximate (pauses, a forgotten stop).
    audio_duration_ms = models.PositiveIntegerField(null=True, blank=True)
    # What produced this, e.g. "apple-speech;macOS 27.0;en_US".
    engine = models.CharField(max_length=120, blank=True, default='')
    created_by = models.ForeignKey(
        User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)


# @Deprecated
class TextNote(models.Model):
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    by = models.CharField(max_length=20, choices=BY_CHOICES)
    note = models.TextField()
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s %s" % (self.by, self.note)


class ProblemLabel(models.Model):
    name = models.TextField(null=True, blank=True)
    css_class = models.TextField(null=True, blank=True)
    author = models.ForeignKey(User, null=True, blank=True, related_name="problem_label_author", on_delete=models.SET_NULL)
    patient = models.ForeignKey(User, null=True, blank=True, related_name="problem_label_patient", on_delete=models.SET_NULL)

    def __unicode__(self):
        return '%s' % (unicode(self.name))


class Problem(MPTTModel):
    patient = models.ForeignKey(User, on_delete=models.CASCADE)
    parent = TreeForeignKey('self', null=True, blank=True, related_name='children', on_delete=models.SET_NULL)
    problem_name = models.CharField(max_length=200)
    concept_id = models.CharField(max_length=20, blank=True, null=True)
    is_controlled = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    authenticated = models.BooleanField(default=False)
    start_date = models.DateTimeField(auto_now_add=True)
    start_time = models.TimeField(auto_now_add=True, null=True, blank=True)
    old_problem_name = models.CharField(max_length=200, blank=True, null=True)
    icd10_code = models.CharField(max_length=15, blank=True, null=True)
    # The chart's problem order, set by its physician dragging the app's
    # Active list (2026-11-24; `mobile_problem_order`). One order per chart,
    # shared by everyone. NULL = never placed: such problems are listed ABOVE
    # the placed ones, newest first, so a new problem starts at the top and a
    # chart nobody arranged reads newest first. Placed problems follow in
    # ascending order. The legacy web's per-user `ProblemOrder` is not read.
    sort_order = models.IntegerField(null=True, blank=True)

    labels = models.ManyToManyField(ProblemLabel, blank=True)
    medications = models.ManyToManyField('Medication', through='MedicationPinToProblem')
    observations = models.ManyToManyField('Observation', through='ObservationPinToProblem')

    objects = ProblemManager()

    def __unicode__(self):
        return '%s %s' % (self.patient, self.problem_name)


class SharingPatient(models.Model):
    sharing = models.ForeignKey(User, related_name='patient_sharing', on_delete=models.CASCADE)
    shared = models.ForeignKey(User, related_name='patient_shared', on_delete=models.CASCADE)
    problems = models.ManyToManyField(Problem, blank=True, related_name="sharing_problems")
    is_my_story_shared = models.BooleanField(default=True)


class ProblemOrder(models.Model):
    patient = models.ForeignKey(User, null=True, blank=True, related_name="patient_problem_order", on_delete=models.SET_NULL)
    user = models.ForeignKey(User, null=True, blank=True, related_name="user_problem_order", on_delete=models.SET_NULL)
    order = ListField(null=True, blank=True)

    def __unicode__(self):
        return '%s' % (unicode(self.user.username))


class ProblemSegment(models.Model):
    problem = models.ForeignKey(Problem, related_name='problem_segment', on_delete=models.CASCADE)
    is_controlled = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    authenticated = models.BooleanField(default=False)
    event_id = models.BigIntegerField(null=True, blank=True)
    start_date = models.DateTimeField()
    start_time = models.TimeField(null=True, blank=True)

    class Meta:
        ordering = ('start_date', 'start_time',)

    def __unicode__(self):
        return '%s segment %s' % (self.problem.problem_name, self.start_date)


class ProblemActivity(models.Model):
    # Nullable as of PR-3 (2026-06-08): observation-value / observation-note
    # mutations emit one ProblemActivity row per pinned problem, OR a single
    # row with problem=None if the observation has no pins (the patient-scope
    # legal trail). All historical and problem-CRUD rows keep a non-null FK;
    # the null case is exclusive to the unpinned-observation audit path.
    problem = models.ForeignKey(Problem, null=True, blank=True, on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    activity = models.TextField()
    is_input_type = models.BooleanField(default=False)
    is_output_type = models.BooleanField(default=False)
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_on']


class ProblemNote(models.Model):
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    problem = models.ForeignKey(Problem, null=True, blank=True, on_delete=models.SET_NULL)
    note = models.TextField()
    note_type = models.CharField(choices=NOTE_TYPE_CHOICES, max_length=50)
    client_uuid = models.UUIDField(null=True, blank=True)
    created_on = models.DateTimeField(auto_now_add=True)

    objects = ProblemNoteManager()

    def __unicode__(self):
        return "%s %s" % (self.author, self.note)


class LabeledProblemList(models.Model):
    user = models.ForeignKey(User, null=True, blank=True, related_name="label_problem_list_user", on_delete=models.SET_NULL)
    patient = models.ForeignKey(User, null=True, blank=True, related_name="label_problem_list_patient", on_delete=models.SET_NULL)
    labels = models.ManyToManyField(ProblemLabel, blank=True)
    name = models.TextField()
    problem_list = ListField(null=True, blank=True)
    note = models.TextField(null=True, blank=True)

    def __unicode__(self):
        return '%s' % (unicode(self.name))


class Goal(models.Model):
    patient = models.ForeignKey(User, on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, null=True, blank=True, on_delete=models.SET_NULL)
    goal = models.TextField()
    is_controlled = models.BooleanField(default=False)
    accomplished = models.BooleanField(default=False)
    notes = models.ManyToManyField(TextNote, blank=True)
    start_date = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return '%s %s' % (unicode(self.patient), unicode(self.problem))


class Label(models.Model):
    """Shared category vocabulary for documents AND todos.

    Note the usage asymmetry: documents carry ~58k label links, todos ~2.3k, so
    this is primarily a document taxonomy that todos borrow (a label reaches a
    todo when a labelled PDF is linked to it). Problems use a different table
    (`ProblemLabel`) and are unaffected by changes here.
    """
    name = models.TextField(null=True, blank=True)
    css_class = models.TextField(null=True, blank=True)
    author = models.ForeignKey(User, null=True, blank=True, related_name="label_author", on_delete=models.SET_NULL)
    is_all = models.BooleanField(default=False)
    # SNOMED CT concept for this category, so a future FHIR export is a lookup
    # rather than a re-derivation. Set on the canonical global labels by
    # `manage.py consolidate_labels`; blank on user-created ad-hoc labels.
    # These map to ServiceRequest.category for the order types — except
    # "screening" (360156006 Screening intent), which is a PURPOSE rather than
    # an action type and belongs on reasonCode, and "Medication"
    # (33633005 Prescription of drug), which is a MedicationRequest rather
    # than a ServiceRequest at all.
    snomed_category_code = models.CharField(max_length=18, blank=True, null=True)

    def __unicode__(self):
        return '%s' % (unicode(self.name))


class ToDo(models.Model):
    """
    CORE MODELS \n
    The task or 'todo' is a functional unit of care.
    Tasks are typically more discrete or focused than goals:
    changing a medication, getting some blood-work, starting physical therapy, checking blood pressure at home ...
    Tasks can be associated with a problem but are not required to have this association.
    Tasks are accomplished or not (true or false).
    Tasks have the capacity to be commented on by users.
    Tasks can be assigned to clinical staff of the care team.
    Tasks can have a due date.
    Tasks can have media files attached to them.
    Tasks that are associated with a problem are part of that problem's activity log.
    Tasks that are added or accomplished during an encounter are timestamped for that encounter and create annotations for that encounters media file.
    """
    todo = models.TextField()
    accomplished = models.BooleanField(default=False)
    # Timestamp of the most recent transition from accomplished=False -> True.
    # Cleared when accomplished flips back to False. Source of truth for
    # mobile's "Accomplished (most recent first)" UI on the patient overview.
    # Managed by ToDo.save() so any code path (mobile API, web frontend,
    # admin) stays consistent without per-call wiring. Bulk .update() bypasses
    # save() — backfilled once via migration 0177; new bulk writers must set
    # the field explicitly.
    accomplished_at = models.DateTimeField(blank=True, null=True, db_index=True)
    due_date = models.DateTimeField(blank=True, null=True)
    order = models.BigIntegerField(null=True, blank=True)  # Position in normal todo list

    user = models.ForeignKey(User, null=True, blank=True, related_name="todo_owner", on_delete=models.SET_NULL)  # Author
    patient = models.ForeignKey(User, null=True, blank=True, related_name="todo_patient", on_delete=models.SET_NULL)
    labels = models.ManyToManyField(Label, blank=True)
    a1c = models.ForeignKey("AOneC", null=True, blank=True, related_name="a1c_todos", on_delete=models.SET_NULL)
    problem = models.ForeignKey(Problem, null=True, blank=True, on_delete=models.SET_NULL)
    colon_cancer = models.ForeignKey("ColonCancerScreening", null=True, blank=True, related_name="colon_cancer_todos", on_delete=models.SET_NULL)
    notes = models.ManyToManyField(TextNote, blank=True)  # aka comment should 1-n relation
    members = models.ManyToManyField(User, through="TaggedToDoOrder")
    medication = models.ForeignKey("Medication", null=True, on_delete=models.SET_NULL)

    created_at = models.PositiveIntegerField(choices=BELONG_TO, default=0)  # Place where todo is generated -> removed
    created_on = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    objects = TodoManager()

    def save(self, *args, **kwargs):
        # Stamp/clear accomplished_at on every save where the accomplished
        # flag transitions. Centralized here so mobile_update_todo,
        # web frontend toggles, and any future writer all behave the same.
        if self.pk:
            try:
                prior = ToDo.objects.only('accomplished').get(pk=self.pk)
            except ToDo.DoesNotExist:
                prior = None
            if prior is not None:
                if self.accomplished and not prior.accomplished:
                    self.accomplished_at = timezone.now()
                elif not self.accomplished and prior.accomplished:
                    self.accomplished_at = None
        elif self.accomplished and self.accomplished_at is None:
            # Brand-new todo created in the accomplished state.
            self.accomplished_at = timezone.now()
        super().save(*args, **kwargs)

    def __unicode__(self):
        return '%s' % (unicode(self.todo))


class TaggedToDoOrder(models.Model):
    order = models.BigIntegerField(null=True, blank=True)
    status = models.IntegerField(choices=VIEW_STATUS, default=0)
    todo = models.ForeignKey(ToDo, null=True, blank=True, on_delete=models.SET_NULL)
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    def __unicode__(self):
        return '%s' % (unicode(self.todo.todo))


class TodoProblem(models.Model):
    """One EXTRA problem a todo is also for (2026-10-16).

    A todo keeps exactly one home problem — `ToDo.problem`, which every
    reader of "the todo's problem" still means. An order that serves several
    problems (one lab draw for diabetes, hypertension and cholesterol) says
    so with these rows, and the app's requisition prints each extra
    problem's diagnosis after the home one.

    Owner decisions, each pinned by a test:
    - an extra is a passive tag: the todo is listed under its home problem
      only, its events go to the home problem's Activity only, and adding or
      removing a link writes no activity row anywhere;
    - adding or removing a link never changes any problem's `authenticated`,
      the home problem's included;
    - the home problem is never also an extra: linking it is a no-op, and
      moving a todo onto one of its extras removes that link.

    Written only by `mobile_todo_problem_link` (and pruned by
    `mobile_update_todo` on a move). Unique on (todo, problem) from day one,
    so the idempotent POST can never mint a second row.
    """
    todo = models.ForeignKey(ToDo, related_name='extra_problem_links', on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, related_name='extra_todo_links', on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['todo', 'problem'], name='uniq_todo_problem_todo_problem'),
        ]


class LabeledToDoList(models.Model):
    name = models.TextField()
    user = models.ForeignKey(User, on_delete=models.CASCADE)  # author
    labels = models.ManyToManyField(Label, blank=True)
    private = models.BooleanField(default=1)  # 1 is save just for me, 0: is save for all user
    todo_list = ListField(null=True, blank=True)
    expanded = ListField(null=True, blank=True)

    def __unicode__(self):
        return '%s' % (unicode(self.name))


class Guideline(models.Model):
    concept_id = models.CharField(max_length=20, blank=True)
    guideline = models.TextField()
    reference_url = models.CharField(max_length=400, blank=True)

    def __unicode__(self):
        return '%s %s' % (self.concept_id, self.guideline)

    def get_form(self):
        try:
            return GuidelineForm.objects.get(guideline=self).form
        except:
            return "[]"


class GuidelineForm(models.Model):
    guideline = models.OneToOneField(Guideline, on_delete=models.CASCADE)
    form = models.TextField()

    def __unicode__(self):
        return self.guideline.__unicode__()


class PatientImage(models.Model):
    patient = models.ForeignKey(User, on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, null=True, blank=True, on_delete=models.SET_NULL)
    # `upload_to=set_problem_image_path` for PR-2 mobile uploads — keys the GCS
    # object by UUID so patient/problem IDs don't appear in raw infra logs.
    # Legacy AngularJS-uploaded rows retain their patient-keyed paths (Django
    # only invokes upload_to on write).
    image = models.ImageField(upload_to=set_problem_image_path)
    datetime = models.DateTimeField(auto_now_add=True)
    # PR-2 columns. All nullable so SwiftData-style 134110 migration risk
    # doesn't bite on existing rows. `client_uuid` indexed because the upload
    # endpoint does `get_or_create(client_uuid=...)` on every POST for
    # idempotent retry — without an index this scans the table per upload.
    caption = models.TextField(null=True, blank=True)
    file_name = models.CharField(max_length=255, null=True, blank=True)
    image_width = models.IntegerField(null=True, blank=True)
    image_height = models.IntegerField(null=True, blank=True)
    client_uuid = models.UUIDField(null=True, blank=True, unique=True, db_index=True)
    author = models.ForeignKey(
        User, null=True, blank=True,
        related_name='authored_patient_images',
        on_delete=models.SET_NULL,
    )

    def __unicode__(self):
        return '%s' % (unicode(self.patient))


class Sharing(models.Model):
    patient = models.ForeignKey(User, related_name='target_patient', on_delete=models.CASCADE)
    other_patient = models.ForeignKey(User, related_name='other_patient', on_delete=models.CASCADE)
    all = models.BooleanField(default=True)

    def __unicode__(self):
        return '%s %s' % (unicode(self.patient), unicode(self.other_patient))


class Viewer(models.Model):
    patient = models.ForeignKey(User, related_name='viewed_patient', on_delete=models.CASCADE)
    viewer = models.ForeignKey(User, related_name='viewer', on_delete=models.CASCADE)
    datetime = models.DateTimeField(auto_now=True)
    # for tracking open browser instances e.g. multiple tabs
    tracking_id = models.CharField(max_length=20, blank=True)
    # user agent is type of browser/OS/version
    user_agent = models.CharField(max_length=200, blank=True)


class ViewStatus(models.Model):
    patient = models.ForeignKey(User, on_delete=models.CASCADE)
    status = models.TextField()


class ProblemRelationship(models.Model):
    source = models.ForeignKey(Problem, related_name="source", on_delete=models.CASCADE)
    target = models.ForeignKey(Problem, related_name="target", on_delete=models.CASCADE)

    def __unicode__(self):
        return "%s %s" % (unicode(self.source), unicode(self.target))


class EncounterProblemRecord(models.Model):
    encounter = models.ForeignKey(
        Encounter, related_name='encounter_problem_records',
        on_delete=models.CASCADE,
    )
    problem = models.ForeignKey(
        Problem, related_name='problem_encounter_records',
        on_delete=models.CASCADE,
    )

    def __unicode__(self):
        return "%s %s" % (unicode(self.encounter), unicode(self.problem))


class ToDoComment(models.Model):
    todo = models.ForeignKey(ToDo, related_name="comments", on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    comment = models.TextField(null=True, blank=True)
    datetime = models.DateTimeField(auto_now=True)

    def __unicode__(self):
        return '%s' % (unicode(self.todo.todo))


class ToDoAttachment(models.Model):
    todo = models.ForeignKey(ToDo, related_name="attachments", on_delete=models.CASCADE)
    attachment = models.FileField(upload_to='attachments/', blank=True)
    datetime = models.DateTimeField(auto_now=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    def __unicode__(self):
        return '%s' % (unicode(self.attachment.path))

    def filename(self):
        return os.path.basename(self.attachment.name)

    def file_extension(self):
        name, extension = os.path.splitext(self.attachment.name)
        extension = extension.replace('.', '')
        return extension.upper()

    def file_extension_lower(self):
        name, extension = os.path.splitext(self.attachment.name)
        extension = extension.replace('.', '')
        return extension

    def is_image(self):
        extensions = ['jpg', 'png', 'jpeg']
        if self.file_extension_lower() in extensions:
            return True
        return False


class EncounterTodoRecord(models.Model):
    encounter = models.ForeignKey(
        Encounter, related_name='encounter_todo_records',
        on_delete=models.CASCADE,
    )
    todo = models.ForeignKey(
        ToDo, related_name='todo_encounter_records',
        on_delete=models.CASCADE,
    )

    def __unicode__(self):
        return "%s %s" % (unicode(self.encounter), unicode(self.todo))


class TodoActivity(models.Model):
    todo = models.ForeignKey(ToDo, on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    comment = models.ForeignKey(ToDoComment, null=True, blank=True, on_delete=models.SET_NULL)
    attachment = models.ForeignKey(ToDoAttachment, null=True, blank=True, on_delete=models.SET_NULL)
    activity = models.TextField()
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_on']


class Observation(models.Model):
    """
    https://www.hl7.org/fhir/observation.html
    """
    name = models.CharField(max_length=255, null=True, blank=True)
    # TODO: Check for deprecation
    status = models.CharField(max_length=16, null=True, blank=True)
    # TODO: Check for deprecation
    category = models.CharField(max_length=45, null=True, blank=True)
    # TODO: Check for deprecation
    code = models.CharField(max_length=10, null=True, blank=True)
    effective_datetime = models.DateTimeField(null=True, blank=True)
    # TODO: Check for deprecation
    comments = models.TextField(null=True, blank=True)
    color = models.CharField(max_length=7, null=True, blank=True)
    graph = models.TextField(default='Line')
    subject = models.ForeignKey(User, null=True, blank=True, related_name='observation_subjects', on_delete=models.SET_NULL)
    # TODO: Check for deprecation
    encounter = models.ForeignKey(User, null=True, blank=True, related_name='observation_encounters', on_delete=models.SET_NULL)
    # TODO: Check for deprecation
    performer = models.ForeignKey(User, null=True, blank=True, related_name='observation_performers', on_delete=models.SET_NULL)
    author = models.ForeignKey(User, null=True, blank=True, related_name='observation_authors', on_delete=models.SET_NULL)
    # Wave-2 idempotent-retry column (mirrors Encounter/Document/ProblemNote
    # client_uuid). iOS sends ClinicalObservation.syncID; the get-or-create
    # endpoint collapses retried creates onto the same row — load-bearing for
    # CUSTOM observations, which have no LOINC code to resolve by.
    client_uuid = models.UUIDField(null=True, blank=True, db_index=True, unique=True)
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_on']

    def __unicode__(self):
        return '%s' % (unicode(self.name))


class ObservationComponent(models.Model):
    """
    Some observations have multiple component observations. These component observations are expressed as separate code
    value pairs that share the same attributes. Examples include systolic and diastolic component observations for
    blood pressure measurement and multiple component observations for genetics observations.
    """
    name = models.CharField(max_length=255, null=True, blank=True)
    status = models.CharField(max_length=16, null=True, blank=True)
    component_code = models.CharField(max_length=10, null=True, blank=True)
    value_quantity = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    value_codeableconcept = models.CharField(max_length=40, null=True, blank=True)
    value_string = models.TextField(null=True, blank=True)
    value_unit = models.CharField(max_length=45, null=True, blank=True)
    comments = models.TextField(null=True, blank=True)
    effective_datetime = models.DateTimeField(null=True, blank=True)

    observation = models.ForeignKey(Observation, related_name='observation_components', on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, related_name='observation_component_authors', on_delete=models.SET_NULL)

    created_on = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    class Meta:
        ordering = ['effective_datetime', 'created_on']

    def __unicode__(self):
        return '%s' % (unicode(self.name))


class ObservationUnit(models.Model):
    observation = models.ForeignKey(Observation, related_name='observation_units', on_delete=models.CASCADE)
    value_unit = models.CharField(max_length=45, null=True, blank=True)
    is_used = models.BooleanField(default=False)


class ObservationValue(models.Model):
    status = models.CharField(max_length=16, null=True, blank=True)
    value_quantity = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    #  TODO: Refactor this field name
    value_codeableconcept = models.CharField(max_length=40, null=True, blank=True)
    value_string = models.TextField(null=True, blank=True)
    value_unit = models.CharField(max_length=45, null=True, blank=True)
    effective_datetime = models.DateTimeField(null=True, blank=True)
    component = models.ForeignKey(ObservationComponent, related_name='observation_component_values', on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, related_name='observation_value_authors', on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    # Client-stamped UUID for idempotent retry (iOS ObservationValue.syncID,
    # sent as client_uuid since build 37): a create whose response was lost
    # can be resent without minting a duplicate clinical reading. See
    # Encounter.client_uuid for the pattern. Nullable so pre-37 clients and
    # every existing row are untouched.
    client_uuid = models.UUIDField(null=True, blank=True, unique=True, db_index=True)

    class Meta:
        ordering = ['effective_datetime', 'created_on']


class ObservationOrder(models.Model):
    patient = models.ForeignKey(User, null=True, blank=True, related_name="patient_observation_order", on_delete=models.SET_NULL)
    user = models.ForeignKey(User, null=True, blank=True, related_name="user_observation_order", on_delete=models.SET_NULL)
    order = ListField(null=True, blank=True)

    def __unicode__(self):
        return '%s' % (unicode(self.user.username))


class ObservationPinToProblem(models.Model):
    author = models.ForeignKey(User, null=True, blank=True, related_name='pin_authors', on_delete=models.SET_NULL)
    observation = models.ForeignKey(Observation, null=True, blank=True, related_name='pin_observations', on_delete=models.SET_NULL)
    problem = models.ForeignKey(Problem, null=True, blank=True, related_name='pin_problems', on_delete=models.SET_NULL)


class ObservationPinOptOut(models.Model):
    """A vital someone deliberately unpinned from one problem.

    `emr.usual_vitals` pins a problem's usual vitals automatically; without
    this row it would put back a pin a clinician had just taken off. Keyed by
    LOINC code rather than by observation, so the opt-out survives the
    chart's record being merged or recreated. Written by the unpin endpoint,
    cleared when someone pins that vital to the problem again by hand.
    """
    problem = models.ForeignKey(Problem, related_name='pin_opt_outs', on_delete=models.CASCADE)
    code = models.CharField(max_length=10)
    author = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['problem', 'code'], name='uniq_pin_opt_out_problem_code'),
        ]


class TodoSuggestionStat(models.Model):
    """How often one physician orders one todo title on one kind of problem.

    The table behind the app's suggested todos (`emr.todo_suggestions` has the
    rule and the owner's decisions). It is DERIVED: nothing writes a row here
    except `build_todo_suggestion_stats`, which replaces the whole table, so
    a row never needs repairing and losing the table costs one rebuild.

    Only titles that pass the evidence floor are stored at all (ordered at
    least `MIN_ORDERS` times, for at least `MIN_PATIENTS` different patients).
    A todo title is free text and can name a patient or their family; a title
    typed once never reaches this table, so it can never be offered on someone
    else's chart.

    `physician_user_id` is a plain integer, not a foreign key, on purpose. On
    MySQL the table is replaced by `CREATE TABLE ... LIKE` and one `RENAME
    TABLE` (the db-f1-micro rule), and `LIKE` does not copy foreign keys: a
    real FK would be silently dropped by the first rebuild and the table would
    stop matching its migration.

    `problem_key` is `c:<SNOMED concept id>` or, for a problem with no
    concept, `n:<lower-cased name>`. `title_key` is the title with case,
    spacing and trailing punctuation removed; `title` is the spelling the
    physician used most often.
    """
    physician_user_id = models.PositiveIntegerField()
    problem_key = models.CharField(max_length=255)
    title_key = models.CharField(max_length=255)
    title = models.CharField(max_length=255)
    # Visits in which this title was ordered on a problem with this key.
    n_orders = models.PositiveIntegerField()
    # Visits in which a problem with this key was opened (the same number on
    # every row sharing a physician and key).
    n_opens = models.PositiveIntegerField()
    n_patients = models.PositiveIntegerField()
    built_on = models.DateTimeField()
    # How many calendar months after the visit this physician usually makes
    # this title due, or NULL when their due dates for it are not consistent
    # enough to suggest one (`emr.todo_suggestions.usual_due_months`). The app
    # turns it into the 1st of the month that many months from today.
    usual_due_months = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['physician_user_id', 'problem_key'], name='todo_suggest_lookup'),
        ]


class Country(models.Model):
    iso3 = models.CharField(max_length=3)
    iso_num = models.CharField(max_length=3)
    name = models.CharField(max_length=50)

    def __unicode__(self):
        return "%s" % (self.name)


class State(models.Model):
    country = models.ForeignKey(Country, related_name='country_states', on_delete=models.CASCADE)
    code = models.CharField(max_length=2)
    name = models.CharField(max_length=50)

    def __unicode__(self):
        return "%s" % (self.name)


class City(models.Model):
    state = models.ForeignKey(State, related_name='state_cities', on_delete=models.CASCADE)
    name = models.CharField(max_length=50)

    def __unicode__(self):
        return "%s" % (self.name)


class Address(models.Model):
    line1 = models.CharField(max_length=50)
    line2 = models.CharField(max_length=50)
    city = models.ForeignKey(City, related_name='city_addresses', on_delete=models.CASCADE)
    zip = models.CharField(max_length=6)
    zip4 = models.CharField(max_length=4, null=True, blank=True)
    lat = models.DecimalField(max_digits=10, decimal_places=8, null=True, blank=True)
    lon = models.DecimalField(max_digits=11, decimal_places=4, null=True, blank=True)
    county = models.CharField(max_length=30, null=True, blank=True)


class TelecomSystem(models.Model):
    code = models.CharField(max_length=5, primary_key=True)
    display = models.CharField(max_length=50)
    definition = models.TextField()

    def __unicode__(self):
        return "%s" % (self.code)


class Telecom(models.Model):
    system_code = models.CharField(max_length=5)
    value = models.TextField()

    def __unicode__(self):
        return "%s" % (self.system_code)


class AddressType(models.Model):
    code = models.CharField(max_length=8, primary_key=True)
    display = models.CharField(max_length=17)
    definition = models.CharField(max_length=51)

    def __unicode__(self):
        return "%s" % (self.code)


class AddressUse(models.Model):
    code = models.CharField(max_length=4, primary_key=True)
    display = models.CharField(max_length=15)
    definition = models.CharField(max_length=90)

    def __unicode__(self):
        return "%s" % (self.code)


class UserTelecom(models.Model):
    user = models.ForeignKey(User, related_name='user_telecoms', on_delete=models.CASCADE)
    telecom = models.ForeignKey(Telecom, related_name='telecom_users', on_delete=models.CASCADE)
    use_code = models.CharField(max_length=6)
    rank = models.PositiveIntegerField(null=True, blank=True)
    start = models.DateTimeField(null=True, blank=True)
    end = models.DateTimeField(null=True, blank=True)


class UserAddress(models.Model):
    user = models.ForeignKey(User, related_name='user_addresses', on_delete=models.CASCADE)
    address = models.ForeignKey(Address, related_name='address_users', on_delete=models.CASCADE)
    type_code = models.ForeignKey(AddressType, related_name='type_code_user_address', on_delete=models.CASCADE)
    use_code = models.ForeignKey(AddressUse, related_name='use_code_user_address', on_delete=models.CASCADE)
    start = models.DateTimeField(null=True, blank=True)
    end = models.DateTimeField(null=True, blank=True)


class AOneC(models.Model):
    problem = models.OneToOneField(Problem, related_name='problem_aonecs', on_delete=models.CASCADE)
    todo_past_six_months = models.BooleanField(default=False)
    patient_refused_A1C = models.BooleanField(default=False)
    observation = models.OneToOneField(Observation, related_name='observation_aonecs', on_delete=models.CASCADE)

    objects = AOneCManager()


class AOneCTextNote(models.Model):
    note = models.TextField()
    a1c = models.ForeignKey(AOneC, related_name='a1c_notes', on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    # TODO: Should be renamed to created_on
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.note)


class ObservationValueTextNote(models.Model):
    note = models.TextField()
    observation_value = models.ForeignKey(ObservationValue, related_name='observation_value_notes', on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)

    # TODO: Should be renamed to created_on
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.note)


class ObservationValueAudit(models.Model):
    """One row per EDIT or DELETE of an ObservationValue through the mobile
    API (2026-09-17). The value row itself stays HARD-deleted: nineteen
    modules read ObservationValue, so a soft-delete flag that every queryset
    must remember to filter is the wrong primitive. This row is the durable
    record of what changed, and the source of `deleted_observation_value_ids`
    in patient_full — which is how a delete made on one Mac reaches the
    others (the client's pull was insert-only, so a deleted reading lived on
    in every other store).

    Denormalised on purpose: patient, observation, component and value ids
    are copied as plain integers. A per-patient query must never join through
    a row that no longer exists, and the observation itself may be deleted
    later. Written inside the endpoint's transaction, so a delete without its
    audit row cannot be committed.
    """
    ACTION_EDITED = 'edited'
    ACTION_DELETED = 'deleted'
    ACTION_CHOICES = ((ACTION_EDITED, 'Edited'), (ACTION_DELETED, 'Deleted'))

    patient = models.ForeignKey(User, related_name='observation_value_audits', on_delete=models.CASCADE)
    observation_id_snapshot = models.IntegerField()
    observation_code = models.CharField(max_length=10, blank=True, default='')
    observation_name = models.CharField(max_length=255, blank=True, default='')
    component_id_snapshot = models.IntegerField(null=True, blank=True)
    value_id_snapshot = models.IntegerField(db_index=True)
    client_uuid = models.UUIDField(null=True, blank=True)
    action = models.CharField(max_length=8, choices=ACTION_CHOICES)
    old_quantity = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    new_quantity = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    old_unit = models.CharField(max_length=45, blank=True, default='')
    new_unit = models.CharField(max_length=45, blank=True, default='')
    old_effective_datetime = models.DateTimeField(null=True, blank=True)
    new_effective_datetime = models.DateTimeField(null=True, blank=True)
    original_author = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    original_author_name = models.CharField(max_length=255, blank=True, default='')
    actor = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    actor_name = models.CharField(max_length=255, blank=True, default='')
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_on']
        indexes = [
            models.Index(fields=['patient', 'action'], name='emr_ovaudit_patient_action'),
            models.Index(fields=['patient', 'observation_code'], name='emr_ovaudit_patient_code'),
        ]


class CommonProblem(models.Model):
    """A diagnosis offered for quick adding, as acute or chronic.

    The retired web app kept one list per physician. From 2026-12-15 the app
    reads and edits the same rows (`apps/mobile_api/common_problems.py`), so
    every Mac shows the same list. `icd10_code` is the code a physician chose
    for it in Settings; empty means the concept's usual code
    (`emr.icd_codes.assignable_icd10_for`).
    """
    problem_name = models.CharField(max_length=200)
    concept_id = models.CharField(max_length=20, unique=True, null=True, blank=True)
    problem_type = models.CharField(max_length=10, choices=COMMON_PROBLEM_TYPE_CHOICES, default='acute')
    author = models.ForeignKey(User, null=True, blank=True, related_name="common_problem_author", on_delete=models.SET_NULL)
    icd10_code = models.CharField(max_length=15, blank=True, default='')


class ColonCancerScreening(models.Model):
    patient_refused = models.BooleanField(default=False)
    not_appropriate = models.BooleanField(default=False)
    risk = models.CharField(max_length=10, choices=RISK_CHOICES, default='normal')
    last_risk_updated_date = models.DateTimeField(null=True, blank=True)
    todo_past_five_years = models.BooleanField(default=False)
    patient_refused_on = models.DateTimeField(null=True, blank=True)
    not_appropriate_on = models.DateTimeField(null=True, blank=True)
    problem = models.ForeignKey(Problem, related_name='problem_colon_cancer', on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name='patient_colon_cancer', on_delete=models.CASCADE)
    last_risk_updated_user = models.ForeignKey(User, related_name='last_risk_updated_user_colons', null=True,
                                               blank=True,
        on_delete=models.SET_NULL,
    )
    created_on = models.DateTimeField(auto_now_add=True)

    objects = ColonCancerScreeningManager()

    class Meta:
        ordering = ['-created_on']


class ColonCancerStudy(models.Model):
    study_date = models.DateTimeField(null=True, blank=True)
    finding = models.CharField(max_length=100, null=True, blank=True)
    result = models.CharField(max_length=100, null=True, blank=True)
    note = models.TextField(null=True, blank=True)

    colon = models.ForeignKey(ColonCancerScreening, related_name='colon_studies', on_delete=models.CASCADE)
    author = models.ForeignKey(User, related_name='author_studies', on_delete=models.CASCADE)
    last_updated_user = models.ForeignKey(User, related_name='last_updated_user_studies', null=True, blank=True, on_delete=models.SET_NULL)

    last_updated_date = models.DateTimeField(auto_now=True)
    created_on = models.DateTimeField(auto_now_add=True)

    objects = ColonCancerStudyManager()

    class Meta:
        ordering = ['-study_date']


class ColonCancerStudyImage(models.Model):
    image = models.ImageField(upload_to='studies/', blank=True)
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    study = models.ForeignKey(ColonCancerStudy, null=True, blank=True, related_name="study_images", on_delete=models.SET_NULL)
    datetime = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    def __unicode__(self):
        return '%s' % (unicode(self.patient))

    def filename(self):
        return os.path.basename(self.image.name)


class RiskFactor(models.Model):
    colon = models.ForeignKey(ColonCancerScreening, related_name='colon_risk_factors', on_delete=models.CASCADE)
    factor = models.CharField(max_length=100, null=True, blank=True)


class ColonCancerTextNote(models.Model):
    note = models.TextField()
    colon = models.ForeignKey(ColonCancerScreening, related_name='colon_notes', on_delete=models.CASCADE)
    author = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    # TODO: Should be renamed to created_at
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.note)


class MyStoryTab(models.Model):
    name = models.TextField()
    # TODO: Why need both private & is_all. This should merged into one
    private = models.BooleanField(default=True)  # Only applied if author is Patient
    is_all = models.BooleanField(default=False)  # Only applied if author is Staff

    patient = models.ForeignKey(User, related_name="patient_story_tabs", on_delete=models.CASCADE)
    author = models.ForeignKey(User, related_name="author_story_tabs", null=True,
                               blank=True,
        on_delete=models.SET_NULL,
    )  # Patient, Patient who has accessed to the patient, Physician, Admin

    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.name)


class MyStoryTextComponent(models.Model):
    name = models.TextField(null=True, blank=True)
    concept_id = models.CharField(max_length=20, blank=True, null=True)
    # TODO: Why need both private & is_all
    private = models.BooleanField(default=True)
    is_all = models.BooleanField(default=False)
    tab = models.ForeignKey(MyStoryTab, null=True, blank=True, related_name="my_story_tab_components", on_delete=models.SET_NULL)
    patient = models.ForeignKey(User, related_name="patient_story_texts", on_delete=models.CASCADE)
    author = models.ForeignKey(User, related_name="author_story_texts", null=True, blank=True, on_delete=models.SET_NULL)
    # TODO: Should rename to created_at
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.name)


class MyStoryTextComponentEntry(models.Model):
    text = models.TextField(null=True, blank=True)
    component = models.ForeignKey(MyStoryTextComponent, null=True, blank=True, related_name="text_component_entries", on_delete=models.SET_NULL)
    patient = models.ForeignKey(User, related_name="patient_story_text_entries", null=True, blank=True, on_delete=models.SET_NULL)
    author = models.ForeignKey(User, related_name="author_story_text_entries", null=True, blank=True, on_delete=models.SET_NULL)
    datetime = models.DateTimeField(auto_now_add=True, blank=True, null=True)

    class Meta:
        ordering = ['-datetime']

    def __unicode__(self):
        return "%s" % self.text


class Inr(models.Model):
    """
    Medication dosage for each observation value. Can be extended later
    One data point(ObservationValue) that can be entered and viewed in more than one way.
    This is a common function for widgets and will need to be included in public API.
    """
    current_dose = models.TextField(null=True, blank=True)
    new_dosage = models.TextField(null=True, blank=True)
    next_inr = models.DateTimeField(null=True, blank=True)

    # Measured date & value is referred to observation data
    observation_value = models.OneToOneField(ObservationValue, related_name="inr", null=True, on_delete=models.SET_NULL)

    # Medication dosage author
    author = models.ForeignKey(User, related_name='author_inr', blank=True, null=True, on_delete=models.SET_NULL)
    # Can be in duplication with patient in observation value becuz this in one-2-on relationship
    patient = models.ForeignKey(User, related_name="patient_inr", null=True, on_delete=models.SET_NULL)

    created_on = models.DateTimeField(auto_now_add=True)  # Medication dosage created

    class Meta:
        ordering = ['-created_on']

    def __str__(self):
        return "%s" % self.observation


class InrTextNote(models.Model):
    note = models.TextField()
    author = models.ForeignKey(User, related_name="author_note", on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name="patient_note", on_delete=models.CASCADE)
    # TODO: Should be rename to created_at / created_on
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.note)


@reversion.register()
class Medication(models.Model):
    name = models.TextField()
    concept_id = models.CharField(max_length=20, blank=True, null=True)
    current = models.BooleanField(default=True)
    # Store original medication search string for change dosage function
    search_str = models.TextField(null=True, blank=True)
    author = models.ForeignKey(User, related_name='author_medications', on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name="patient_medications", blank=True, null=True, on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_on']

    def __str__(self):
        return "%s" % (self.name)


class MedicationPinToProblem(models.Model):
    author = models.ForeignKey(User, null=True, blank=True, related_name='author_pin_medications', on_delete=models.SET_NULL)
    medication = models.ForeignKey(Medication, related_name='medication_pin_medications', on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, related_name='problem_pin_medications', on_delete=models.CASCADE)


class MedicationTextNote(models.Model):
    note = models.TextField()
    medication = models.ForeignKey(Medication, related_name='medication_notes', on_delete=models.CASCADE)
    author = models.ForeignKey(User, on_delete=models.CASCADE)
    datetime = models.DateTimeField(auto_now_add=True)

    def __unicode__(self):
        return "%s" % (self.note)


# Merge class Document and ToDoAttachment
class Document(models.Model):
    # `upload_to=set_document_path_uuid` for PR-4 mobile uploads (2026-06-08)
    # — UUID-keyed GCS object so patient ids and user-supplied filenames
    # don't appear in raw Cloud Storage audit logs. Pre-PR-4 rows retain
    # their original paths (Django only invokes upload_to on write).
    document = models.FileField(upload_to=set_document_path_uuid, null=True)
    document_name = models.TextField(blank=True)
    labels = models.ManyToManyField(Label, blank=True)
    # TODO: These should being migrated to using reverse relationship
    todos = models.ManyToManyField(ToDo, blank=True, through="DocumentTodo")
    # TODO: These should being migrated to using reverse relationship
    problems = models.ManyToManyField(Problem, blank=True, through="DocumentProblem")
    # This should be always be the user who sent the request by using request object instead of pass uid directly
    author = models.ForeignKey(User, related_name='author_document', on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name='patient_pinned', null=True, blank=True, on_delete=models.SET_NULL)

    created_on = models.DateTimeField(auto_now_add=True)
    # PR-4 idempotent-retry column (mirrors PatientImage.client_uuid from PR-2,
    # Encounter.client_uuid from earlier work). iOS sends `Document.syncID`
    # here; `get_or_create(client_uuid=...)` collapses retried POSTs onto the
    # same row without re-saving the GCS object.
    client_uuid = models.UUIDField(null=True, blank=True, db_index=True, unique=True)

    # PR-5 (2026-06-11) shared unassigned pool. When `patient` is NULL and
    # `team` is set, the row is in the per-team unassigned pool — visible to
    # any staff user who is a member of the team via `PhysicianTeam`. On
    # assign, `patient` is set, `team` is cleared back to NULL, and the
    # claim columns are wiped in the same UPDATE. The `team` FK references
    # a physician User (the PhysicianTeam's "physician_id" identifier).
    # `claimed_by` + `claimed_at` implement soft-claim concurrency with a
    # server-side expiry of 5 minutes — see `mobile_unassigned_documents_list`.
    team = models.ForeignKey(
        User, related_name='team_unassigned_documents',
        null=True, blank=True, on_delete=models.SET_NULL,
    )
    claimed_by = models.ForeignKey(
        User, related_name='claimed_documents',
        null=True, blank=True, on_delete=models.SET_NULL,
    )
    claimed_at = models.DateTimeField(null=True, blank=True)

    # Stored byte size of `document`, written at upload (2026-07-23). List
    # serializers MUST read this via `mobile_api._document_file_size` rather
    # than `doc.document.size` — with GCS storage, `.size` is a live metadata
    # round-trip PER ROW, which made the unassigned-pool list and the
    # patient_full documents section scale linearly with document count
    # (~24ms/row observed in prod). NULL means "not yet backfilled"; the
    # serializer helper falls back to one stat and self-heals the column.
    # `backfill_document_sizes` fills legacy rows. The download proxy's
    # Content-Length deliberately still reads live storage (a stale length
    # there would corrupt the response body framing).
    file_size = models.BigIntegerField(null=True, blank=True)

    # Full-text index backing document search (2026-08-17). Extraction runs
    # CLIENT-side at import: the PDFKit text layer where a page has one,
    # Vision OCR where it doesn't. That per-PAGE choice matters — ~90% of
    # this corpus is image-only fax (RingCentral rasterizes; fax is a raster
    # protocol, so no text layer ever survives transmission), and the
    # ScanSnap subset carries a text layer on page 1 ONLY, so a
    # whole-document "does it have text?" test would accept page 1 and skip
    # the other 64.
    #
    # Pages are joined by FORM FEED (\f), the conventional page separator in
    # extracted PDF text. One column stays FULLTEXT-indexable later (form
    # feed is whitespace to the tokenizer) while clients can still split on
    # it for the page attribution that snippets and jump-to-page need.
    #
    # Deliberately NOT serialized into patient_full: at ~5.4 KB/document
    # median, a 264-document chart would add ~1.4 MB to the heaviest payload
    # in the API. Clients read this via `mobile_patient_document_texts` only
    # when a search actually runs.
    #
    # NULL = never attempted. Empty string = attempted and genuinely blank
    # (an unreadable fax); the two must stay distinguishable or every blank
    # page gets re-OCR'd forever.
    extracted_text = models.TextField(null=True, blank=True)
    extracted_text_at = models.DateTimeField(null=True, blank=True)
    # Extractor generation, so a later, better pass can find rows worth
    # re-running without guessing which client build produced them.
    extracted_text_version = models.PositiveSmallIntegerField(null=True, blank=True)

    # The file name the document arrived under, as the uploading client sent
    # it (2026-09-28). Nothing else keeps it: `set_document_path_uuid` writes
    # the object under a random key, and the client's own copy of the name is
    # overwritten by the next pool poll. Without it an auto-generated name
    # (the client's DocumentAutoNamer, applied before upload) cannot be told
    # apart from the name the file came in with, on any machine, ever.
    # Written once at upload and never updated. NULL = uploaded before the
    # column existed, or by a path that doesn't record it.
    original_file_name = models.TextField(null=True, blank=True)

    class Meta:
        ordering = ['-created_on']
        indexes = [
            # The chart-search list (`mobile_search_charts` ->
            # `_search_changed_at`) asks every few minutes, from every Mac,
            # for each chart's newest `extracted_text_at`. Without this index
            # MySQL answers it by reading every document ROW, and since the
            # 2026-11 text backfill nearly every row carries several KB of
            # `extracted_text` inline. On production's db-f1-micro that call
            # went 8 -> 14 -> 22 s in three days for the clinic logins; on
            # 2026-11-06 it passed the app's 60 s request timeout, the app
            # re-asked while the server was still working, and the abandoned
            # queries filled gunicorn's 4 slots — chart loads took up to
            # 190 s. With the index the aggregate reads the index alone
            # ("Covering index lookup"; 160 -> 13 ms on a padded local copy).
            # Spec: ChartSearchListTests.test_changed_at_reads_an_index_not_the_documents.
            models.Index(fields=['patient', 'extracted_text_at'],
                         name='emr_doc_patient_text_at'),
            # The offline copy's file list (`offline_copy._chart_document_rows`,
            # every few minutes from every Mac): the past year's documents
            # with patient, stored name and size, from the index alone, so
            # the same never happens to it. `created_on` first, for the
            # range. Spec: OfflineCopyQueryPlanTests.
            models.Index(fields=['created_on', 'patient', 'document', 'file_size'],
                         name='emr_doc_created_file_idx'),
        ]

    def __unicode__(self):
        return "%s" % self.document.path

    def filename(self):
        return os.path.basename(self.document.name)

    def file_extension(self):
        name, extension = os.path.splitext(self.document.name)
        extension = extension.replace('.', '')
        return extension.upper()

    def file_extension_lower(self):
        name, extension = os.path.splitext(self.document.name)
        extension = extension.replace('.', '')
        return extension

    def file_mime_type(self):
        mime, _ = mimetypes.guess_type(self.document.name)
        return mime or ''


class DocumentTodo(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE)
    todo = models.ForeignKey(ToDo, on_delete=models.CASCADE)
    author = models.ForeignKey(User, on_delete=models.CASCADE)  # User who attach document to the todo
    created_on = models.DateTimeField(auto_now_add=True)


class DocumentProblem(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE)
    problem = models.ForeignKey(Problem, on_delete=models.CASCADE)
    author = models.ForeignKey(User, on_delete=models.CASCADE)  # User who attach document to the problem
    created_on = models.DateTimeField(auto_now_add=True)


class GeneralSetting(models.Model):
    """
    Site settings
    setting_key is fixed & unique:
    browser_audio_recording - true/false
    todo_popup_confirm - array of affected roles
    """
    setting_key = models.TextField()
    setting_value = models.TextField()
    created_on = models.DateTimeField(auto_now_add=True)


class EncounterObservationValue(models.Model):
    encounter = models.ForeignKey(Encounter, null=False, on_delete=models.CASCADE)
    observation_value = models.ForeignKey(ObservationValue, null=False, on_delete=models.CASCADE)
    created_on = models.DateTimeField(auto_now_add=True)


class Narrative(models.Model):
    """

    """
    description = models.TextField()
    patient = models.ForeignKey(User, related_name="patient_narratives", on_delete=models.CASCADE)
    author = models.ForeignKey(User, related_name="owned_narratives", on_delete=models.CASCADE)
    parent = models.ForeignKey("Narrative", related_name="child", null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)


class VWMedications(models.Model):
    effectivetime = models.TextField()
    active = models.TextField()
    moduleid = models.TextField()
    conceptid = models.TextField()
    languagecode = models.TextField()
    typeid = models.TextField()
    term = models.TextField()
    casesignificanceid = models.TextField()

    class Meta:
        managed = False
        db_table = "vw_medications"


class VWProblems(models.Model):
    effectivetime = models.TextField()
    active = models.TextField()
    moduleid = models.TextField()
    conceptid = models.TextField()
    languagecode = models.TextField()
    typeid = models.TextField()
    term = models.TextField()
    casesignificanceid = models.TextField()

    class Meta:
        managed = False
        db_table = "vw_problems_full"


class VWTopPatients(models.Model):
    id = models.IntegerField(primary_key=True)
    username = models.TextField()
    name = models.TextField()
    user_profile_id = models.IntegerField()
    todo_count = models.IntegerField()
    problem_count = models.IntegerField()
    encounter_count = models.IntegerField()
    document_count = models.IntegerField()

    class Meta:
        managed = False
        db_table = "vw_top_patients"


class EncounterMedication(models.Model):
    encounter = models.ForeignKey(to=Encounter, related_name='medications', on_delete=models.CASCADE)
    medication = models.ForeignKey(to=Medication, related_name='encounters', on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'emr_encounter_medication'

from django.db.models.signals import post_save
from django.dispatch import receiver

@receiver(post_save, sender=Encounter)
def sync_encounter_to_openemr(sender, instance, created, **kwargs):
    """
    Hook to push Encounter data to OpenEMR via FHIR when it concludes.
    """
    return # Disabled for now to prevent connection refused errors
    
    # Sync if the encounter is finished (stoptime is set)
    if not instance.is_active() and instance.stoptime:
        try:
            from .fhir_client import OpenEMRFHIRClient
            client = OpenEMRFHIRClient()
            # Assuming 1:1 internal PK to FHIR ID mapping for the shared project
            client.sync_encounter(
                patient_fhir_id=instance.patient.id,
                status='finished',
                encounter_class='AMB', # default ambulatory
                start_time=instance.starttime.isoformat()
            )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error("FHIR Encounter Sync Failed", exc_info=True)

class SnomedConcept(models.Model):
    concept_id = models.CharField(max_length=18, primary_key=True)
    active = models.BooleanField(default=True)

class SnomedRelationship(models.Model):
    id = models.CharField(max_length=18, primary_key=True)
    active = models.BooleanField(default=True)
    source = models.ForeignKey(SnomedConcept, on_delete=models.CASCADE, related_name='outgoing_relationships')
    destination = models.ForeignKey(SnomedConcept, on_delete=models.CASCADE, related_name='incoming_relationships')
    type_id = models.CharField(max_length=18)


class SnomedIcd10Map(models.Model):
    snomed_concept_id = models.CharField(max_length=18, db_index=True)
    icd10_code = models.CharField(max_length=15)
    map_advice = models.TextField(blank=True, null=True)
    map_group = models.IntegerField(default=1)
    map_priority = models.IntegerField(default=1)

    class Meta:
        ordering = ['map_group', 'map_priority']
        unique_together = ('snomed_concept_id', 'icd10_code', 'map_group', 'map_priority')

    @classmethod
    def best_icd10_for(cls, concept_id):
        """Preferred ICD-10 code for a SNOMED concept, or None if unmapped.

        This is the NLM SNOMED CT -> ICD-10-CM Extended Map, whose targets are
        gated by map rules carried in `map_advice`: rows beginning ``IF `` are
        CONDITIONAL (apply only in a specific patient context, e.g.
        "IF AGE ... BEFORE 29.0 DAYS" or "IF QUADRICEPS WEAKNESS"), while
        ``ALWAYS ...`` rows are the unconditional default. A context-free
        assignment (we have no patient context here) must prefer the
        unconditional target, so conditional rows are deprioritized *before*
        the group/priority/id order. Without this, e.g. hypertension
        (38341003) picks the neonatal gate P29.2 over the correct default I10.

        The ordering — ``conditional(IF ) ASC, map_group, map_priority, id`` —
        must stay byte-identical to ``scripts/generate_icd_map.py`` in the SBR1
        app repo, which bakes the same pick into the app's bundled offline map.
        If the two diverge, a locally-stamped code and the server-healed code
        disagree, reintroducing the mismatch class this whole change removes.
        """
        row = (
            cls.objects
            .filter(snomed_concept_id=concept_id)
            .annotate(_conditional=models.Case(
                models.When(map_advice__startswith='IF ', then=models.Value(1)),
                default=models.Value(0),
                output_field=models.IntegerField(),
            ))
            .order_by('_conditional', 'map_group', 'map_priority', 'id')
            .first()
        )
        return row.icd10_code if row else None


class PatientMutationStamp(models.Model):
    """One row per patient: wall-clock time of the most recent chart mutation.

    Written by `emr.mutation_stamp.touch_patient_stamp` — via the mobile_api
    `touches_patient_stamp` view decorator on every patient-scoped write
    endpoint, and via the shared add_problem_activity / add_todo_activity
    helpers for web-originated writes. Read by the mobile check-mode poll
    (`GET /api/patient/<pid>/changed`) to answer "did anything change since
    <cursor>" with a single indexed point read.

    Deliberately NOT inferred from the activity tables: ProblemActivity has a
    nullable problem FK (problem=None audit rows are patient-unattributable)
    and both activity tables CASCADE away with their parent, so deletions
    would be invisible to any MAX(created_on) scheme.
    """
    patient = models.OneToOneField(User, on_delete=models.CASCADE, related_name='mutation_stamp')
    last_mutation_at = models.DateTimeField(db_index=True)


class OpenEMRPatientLink(models.Model):
    """Which OpenEMR chart is this Small Brain patient (2026-11-03).

    The two systems share no patient identifier: OpenEMR's chart number
    (`pubpid`) holds Practice Fusion GUIDs, and matching by name and date of
    birth is not acceptable for a clinical record. So the link is explicit,
    and a person confirms it: the first time ⌃O runs on an unlinked chart,
    the app searches OpenEMR, shows the candidates, and saves the one the
    clinician picks here. ⌃O then reads that chart's medication list and
    allergies through OpenEMR's FHIR API.

    `openemr_patient_uuid` is OpenEMR's FHIR Patient id (`patient_data.uuid`),
    not its `pid`: the uuid is what the FHIR API addresses, and it is stable.

    One-to-one both ways from day one. A second Small Brain patient can never
    claim the same OpenEMR chart, because a wrong link puts another person's
    medications into a de-identified paste where nothing reveals the mistake.

    Written only by `mobile_openemr_patient_link`, which logs every set and
    remove to `smallbrain.openemr_links`.
    """
    patient = models.OneToOneField(User, on_delete=models.CASCADE, related_name='openemr_link')
    openemr_patient_uuid = models.CharField(max_length=36, unique=True)
    confirmed_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    confirmed_at = models.DateTimeField()


class FaxRecipient(models.Model):
    """One place the practice faxes orders to (2026-11-12).

    A practice-wide directory any staff member can maintain. A fax goes only
    to a number picked from here, never to one typed at send time: a wrong
    number sends a patient's order to a stranger.

    `fax_number` is digits with the country code ("15865551234"), the form
    RingCentral takes. One row per number.

    `delivered_count` is how many faxes to this entry RingCentral has
    reported delivered. Zero means the number has never been proven, and the
    app says so before sending.

    Entries are retired (`is_active = False`), never deleted, so an old
    transmission still names where it went. Written only by the
    `mobile_fax_recipients` / `mobile_fax_recipient` endpoints, which log
    every change to `smallbrain.fax`.
    """
    name = models.CharField(max_length=255)
    fax_number = models.CharField(max_length=16, unique=True)
    note = models.CharField(max_length=255, blank=True, default='')
    is_active = models.BooleanField(default=True)
    delivered_count = models.IntegerField(default=0)
    created_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    updated_on = models.DateTimeField(auto_now=True)
    # Where a request for this place's reports goes (2026-12-03, SBR1
    # PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md): a hospital's medical records
    # desk usually has its own fax, not the scheduling number orders go to.
    # Null: not known, so no automatic request goes there; this entry itself:
    # the same number takes records requests; another entry: that one. Set
    # from the app's "Request report" sheet. `emr.records_requests` reads it.
    records_recipient = models.ForeignKey('self', null=True, blank=True, related_name='+',
                                          on_delete=models.SET_NULL)

    class Meta:
        ordering = ['name']


class FaxSet(models.Model):
    """A named group of directory entries that one fax can go to at once
    (2026-11-25), e.g. "Corewell lab" with its three fax numbers.

    Shared by the whole practice, like the directory, and maintained by any
    staff member. A set holds entries, never numbers: each number is its
    entry's, typed twice when it was added. An entry joins a set only after
    a fax to it has been delivered (`delivered_count > 0`), so a typo can
    never be saved into a set and reused. A member retired or reset after it
    joined stays listed, and the app skips it.

    Sets are retired (`is_active = False`), never deleted. Written only by
    the `mobile_fax_sets` / `mobile_fax_set` endpoints, which log every
    change to `smallbrain.fax`. Sending is unchanged: the app sends one fax
    per member through the ordinary send routes.
    """
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_on = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']


class FaxSetMember(models.Model):
    """One directory entry in a fax set (2026-11-25).

    Its own table rather than a ManyToManyField on `FaxSet`, so that each
    migration creates exactly one table: MySQL DDL is not transactional, and
    a boot that died between a set table and its join table would strand
    the migration.
    """
    fax_set = models.ForeignKey(FaxSet, related_name='members', on_delete=models.CASCADE)
    recipient = models.ForeignKey(FaxRecipient, related_name='set_memberships', on_delete=models.PROTECT)
    added_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    added_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['fax_set', 'recipient'], name='uniq_fax_set_member'),
        ]


class FaxTransmission(models.Model):
    """One fax the practice sent, and what became of it (2026-11-12).

    The record of what left the building: who sent it, for which patient,
    to whom, at which number, which orders were on it, and whether
    RingCentral delivered it. The recipient's name and number are copied
    here, so the row stays true after the directory entry is edited.

    `client_uuid` makes the send idempotent: the app retrying a request
    whose answer it lost gets this row back and nothing is faxed twice.

    States: `sending` (row written, RingCentral not yet answered), `queued`
    (RingCentral accepted it), `delivered`, `failed`. `todo_ids` is a JSON
    list of the orders on the requisition, kept as plain integers so the
    row survives a todo's deletion.
    """
    SENDING = 'sending'
    QUEUED = 'queued'
    DELIVERED = 'delivered'
    FAILED = 'failed'

    client_uuid = models.CharField(max_length=36, unique=True)
    patient = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    sender = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    provider_name = models.CharField(max_length=255, blank=True, default='')
    recipient = models.ForeignKey(FaxRecipient, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    recipient_name = models.CharField(max_length=255)
    fax_number = models.CharField(max_length=16)
    todo_ids = models.TextField(default='[]')
    # An Office document faxed out (2026-11-18): the document sent, with no
    # patient and no orders. Kept when the document is deleted (SET_NULL) so
    # the record of what left the building stays.
    document = models.ForeignKey(Document, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    # Chart documents faxed out together (2026-11-18, apps.mobile_api.chart_fax):
    # their ids, JSON, and the PDF as sent (cover included), kept as the
    # record of what left the practice and as the copy a failed fax hands
    # back to its sender in Office.
    document_ids = models.TextField(default='[]')
    file_path = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=16, default=SENDING)
    rc_message_id = models.CharField(max_length=64, blank=True, default='')
    rc_status = models.CharField(max_length=64, blank=True, default='')
    error = models.TextField(blank=True, default='')
    page_count = models.IntegerField(null=True, blank=True)
    created_on = models.DateTimeField(auto_now_add=True)
    checked_on = models.DateTimeField(null=True, blank=True)
    settled_on = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_on']
        indexes = [models.Index(fields=['sender', 'created_on'], name='emr_fax_sender_created')]
class InboundFax(models.Model):
    """One fax the clinic line received, as Small Brain imported it from
    RingCentral (2026-11-16, inbound-fax plan phase 1).

    `emr.inbound_fax.import_new_faxes` reads the clinic line's mailbox and,
    for each fax received after `INBOUND_FAX_START`, downloads the PDF and
    files it as a Document in the configured team's unassigned pool. One row
    per RingCentral message id (unique), so a fax is never imported twice,
    whichever Mac or scheduled job asks.

    `document` is NULL until the PDF has been stored; a fetch that fails
    records `last_error` and counts an attempt, and the importer stops
    trying after a few. RingCentral keeps only about a week of received
    faxes on this account (measured 2026-11-16), so once a fax is imported
    the Document is the only lasting copy.

    The sender's number and name are kept for the senders report and for
    naming senders later; `page_count` is RingCentral's.
    """
    rc_message_id = models.CharField(max_length=64, unique=True)
    received_at = models.DateTimeField()
    from_number = models.CharField(max_length=32, blank=True, default='')
    from_name = models.CharField(max_length=255, blank=True, default='')
    page_count = models.IntegerField(null=True, blank=True)
    document = models.OneToOneField(
        'Document', null=True, blank=True, related_name='inbound_fax', on_delete=models.SET_NULL)
    attempts = models.IntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    created_on = models.DateTimeField(auto_now_add=True)
    imported_on = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-received_at']


class FaxScan(models.Model):
    """A pool document read by a staff Mac in the background (2026-11-18,
    waiting faxes on the chart; apps.mobile_api.waiting_faxes).

    The server cannot read pages (OCR runs on the Macs), so a Mac asks for
    the next unread pool document, holds a lease on it for ten minutes,
    reads it, matches it against its roster and reports back. One row per
    document; `scanned_at` set means read. A read that fails counts an
    attempt; after three the document is no longer handed out.
    """
    document = models.OneToOneField(Document, related_name='fax_scan', on_delete=models.CASCADE)
    leased_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    leased_until = models.DateTimeField(null=True, blank=True)
    scanned_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    scanned_at = models.DateTimeField(null=True, blank=True)
    attempts = models.IntegerField(default=0)
    last_error = models.CharField(max_length=255, blank=True, default='')


class FaxPatientMatch(models.Model):
    """A patient a waiting pool document is probably for (2026-11-18).

    Written when a Mac reads the document (`FaxScan`): `strong` = a name and
    the birth date on the pages, `possible` = the full name alone or the
    last name with the birth date. `reasons` is a JSON list of `name`,
    `full_name`, `last_name`, `dob`. "Not this patient" sets `dismissed_*`
    for this patient only; a later read keeps the dismissal.
    """
    STRONG = 'strong'
    POSSIBLE = 'possible'

    document = models.ForeignKey(Document, related_name='patient_matches', on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name='+', on_delete=models.CASCADE)
    strength = models.CharField(max_length=16, default=POSSIBLE)
    reasons = models.TextField(default='[]')
    found_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    found_at = models.DateTimeField()
    dismissed_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    dismissed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [('document', 'patient')]
        indexes = [models.Index(fields=['patient', 'dismissed_at'], name='emr_faxmatch_patient_dismiss')]




class DocumentReview(models.Model):
    """Where one document stands between arriving and the physician's
    sign-off (2026-11-17, inbound-fax plan phase 2 — SBR1
    PLAN_INBOUND_FAX_2026-11.md).

    Staff prepare a fax from the unassigned pool (patient, name, label, the
    open order it answers, problems, a note) and mark it ready; the physician
    whose pool it arrived in approves it with one click, sends it back with a
    note, or sets it aside. One row per document, made the first time
    anything about its review is recorded; a document with no row was filed
    the old way and has no review.

    States:
      new        — in the pool, nothing decided (a row exists only because a
                   page was removed, or the document came back from Office)
      later      — RETIRED 2026-11-18: "do it later" was replaced by the
                   Office list (`OfficeDocument`). No row is written in this
                   state; `move_parked_faxes_to_office` moved the old ones
      ready      — filed to the chart by staff, waiting for the physician
      filed      — filed to the chart by staff with no review (staff decide,
                   fax by fax; `FAX_STAFF_FILE_ENABLED`); never in the
                   physician's queue
      returned   — sent back to staff with `returned_note`; still on the chart
      approved   — reviewed; `next_step` says what happens with the patient
      set_aside  — RETIRED 2026-11-18, replaced by the Office list like
                   `later`; the old rows were moved there too

    `team` is the physician whose pool the document came in on, kept here
    because assigning a document clears `Document.team`. That physician is
    the approver.

    Pages: `original_file` is the storage name of the file as it arrived,
    kept the first time a page is removed and never deleted or rewritten, so
    the fax as received can always be served and a removed page put back.
    `removed_pages` is a JSON list of {page, by, by_name, at, reason} with
    `page` numbered in the file as received.

    `changes` is a JSON list of what the physician changed from what staff
    prepared, [{field, from, to}], so preparers can see what gets corrected.

    Written only by `apps.mobile_api.fax_review`.
    """
    NEW = 'new'
    LATER = 'later'
    READY = 'ready'
    FILED = 'filed'
    RETURNED = 'returned'
    APPROVED = 'approved'
    SET_ASIDE = 'set_aside'

    # The physician's four keys. There is no letter step: Return means
    # nothing to tell, results included (owner decision 2026-11-17).
    STAFF_CALL = 'staff_call'
    PHYSICIAN_CALL = 'physician_call'
    TELL_PATIENT = 'tell_patient'
    NOTHING_TO_TELL = 'nothing_to_tell'
    NEXT_STEPS = (STAFF_CALL, PHYSICIAN_CALL, TELL_PATIENT, NOTHING_TO_TELL)

    document = models.OneToOneField(Document, related_name='review', on_delete=models.CASCADE)
    state = models.CharField(max_length=16, default=NEW)
    team = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)

    prepared_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    prepared_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True, default='')
    flagged = models.BooleanField(default=False)
    order_todo = models.ForeignKey(ToDo, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)

    returned_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    returned_at = models.DateTimeField(null=True, blank=True)
    returned_note = models.TextField(blank=True, default='')

    approved_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    approved_at = models.DateTimeField(null=True, blank=True)
    next_step = models.CharField(max_length=32, blank=True, default='')
    message = models.TextField(blank=True, default='')
    order_marked_done = models.BooleanField(default=False)
    changes = models.TextField(default='[]')

    set_aside_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    set_aside_at = models.DateTimeField(null=True, blank=True)

    later_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    later_at = models.DateTimeField(null=True, blank=True)

    original_file = models.CharField(max_length=255, blank=True, default='')
    removed_pages = models.TextField(default='[]')

    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['state', 'team'], name='emr_docreview_state_team')]


class DocumentEdit(models.Model):
    """One change to a chart document's file made in the app (2026-11-17).

    `kind`:
      * 'edit' — text and/or a signature burned into a new PDF on the Mac.
        `signed` says a signature was placed and `signature_of` whose it is:
        the editor's own, or (owner decision 2026-11-17, "staff can add my
        sig without my approval") a physician the editor works for;
        `edited_by` is always who placed it. `text_count` and `pages` say what
        else was added and where.
      * 'pages' — pages taken out on the Mac; `removed_pages` are their
        numbers in the file the change was made on.
      * 'restore' — an earlier version brought back: the file as it was
        before `restored_edit`.

    Every version stays: `previous_file` is the file before the change and is
    never deleted, so the earliest change's `previous_file` is the document
    as it was filed. `client_uuid` makes a retried request return the first
    one instead of writing a second version.

    Written only by `apps.mobile_api.document_edit`.
    """
    document = models.ForeignKey(Document, related_name='edits', on_delete=models.CASCADE)
    edited_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    edited_at = models.DateTimeField(auto_now_add=True)
    kind = models.CharField(max_length=16, default='edit')
    signed = models.BooleanField(default=False)
    signature_of = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    text_count = models.PositiveIntegerField(default=0)
    pages = models.TextField(default='[]')
    removed_pages = models.TextField(default='[]')
    restored_edit = models.ForeignKey('self', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    previous_file = models.CharField(max_length=255)
    new_file = models.CharField(max_length=255)
    client_uuid = models.CharField(max_length=64, unique=True)

    class Meta:
        indexes = [models.Index(fields=['document', 'edited_at'], name='emr_docedit_doc_at')]


def set_check_in_photo_path(instance, filename):
    """Random object key for a check-in photo (2026-11-17). The patient's
    name never goes into the key; the photo is re-encoded as JPEG on arrival,
    so the extension is always .jpg."""
    import uuid as _uuid
    return 'check_in_photos/{0}.jpg'.format(_uuid.uuid4())


class CheckInDevice(models.Model):
    """An iPad the clinic hands to patients at check-in (2026-11-17).

    The iPad never holds a staff login. It is paired once with a short code
    a staff member makes on a Mac, and from then on it signs every request
    with a long random token. Only the token's SHA-256 is stored here, as
    with the pairing code. A token opens the `checkin/kiosk/...` routes and
    nothing else: every other route in the API authenticates by session
    cookie, which the iPad never has.

    `revoked_at` set = the iPad can do nothing more; a new pairing code
    brings it back with a new token (the old one stays dead).

    Written only by `apps.mobile_api.check_in`.
    """
    name = models.CharField(max_length=80)
    created_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    pairing_code_hash = models.CharField(max_length=64, blank=True, db_index=True)
    pairing_expires_at = models.DateTimeField(null=True, blank=True)
    token_hash = models.CharField(max_length=64, blank=True, db_index=True)
    paired_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # The Small Brain Check-In build this iPad last reported in its
    # User-Agent (2026-11-26): a form or a several-form send that needs a
    # newer app is refused rather than shown as text boxes.
    app_build = models.PositiveIntegerField(null=True, blank=True)


class CheckInSession(models.Model):
    """One form sent from a Mac to a check-in iPad for one patient
    (2026-11-17).

    `status`:
      * 'waiting'   — sent; the iPad shows it and asks for the date of birth.
      * 'verified'  — the patient proved who they are; the form is open.
      * 'submitted' — answers (and the photo, when taken) are in; the form
        was filed to the chart as a document (`document`). Staff still have
        to look at it: the photo and any new phone or email reach the chart
        only when someone applies them (`reviewed_at`).
      * 'reviewed'  — a staff member looked at it and applied what they chose.
      * 'cancelled' — staff took it back, or a newer form was sent to the
        same iPad.
      * 'locked'    — the date of birth was wrong three times.
      * 'abandoned' — nobody touched the iPad for too long mid-form.
      * 'expired'   — nobody started it in time.
      * 'paused'    — set aside to finish later (2026-12-11), from the Mac,
        the iPad's Pause button, or because the patient walked away. Not on
        any iPad; resumed on either one, date of birth first; ends
        ('expired') at the close of the clinic day.

    `answers` is JSON keyed by the form's field keys. `submit_client_uuid`
    makes a retried submit return the first one instead of filing the form
    twice.

    Written only by `apps.mobile_api.check_in`.
    """
    device = models.ForeignKey(CheckInDevice, null=True, blank=True, related_name='sessions', on_delete=models.SET_NULL)
    patient = models.ForeignKey(User, related_name='check_in_sessions', on_delete=models.CASCADE)
    sent_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    form_key = models.CharField(max_length=40)
    form_version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, default='waiting', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    verify_attempts = models.PositiveSmallIntegerField(default=0)
    answers = models.TextField(default='{}')
    photo = models.FileField(upload_to=set_check_in_photo_path, null=True, blank=True)
    document = models.ForeignKey(Document, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    applied = models.TextField(default='[]')
    client_uuid = models.CharField(max_length=64, unique=True)
    submit_client_uuid = models.CharField(max_length=64, null=True, blank=True, unique=True)
    # Several forms handed over at once (2026-11-26): every session of one
    # send carries the send's client_uuid; they open one after another, in
    # creation order, after one date-of-birth check.
    batch = models.CharField(max_length=64, blank=True, default='', db_index=True)
    # What the Mac sends with the form and the iPad receives only after the
    # date-of-birth check, plus what the iPad uploads while filling it in
    # (2026-11-26): {"context": {...}, "meds": [...], "minicog_list": n,
    # "drawings": {field: {...}}, "draft_at": iso}. JSON.
    kiosk_data = models.TextField(default='{}')
    # Where the patient is in the form (2026-12-03): what the iPad last said
    # on its poll, so the Mac can show "Question 23 of 60 · Your medicines"
    # and that nobody has touched the iPad for two minutes. JSON, or ''
    # before the iPad has said. Never an answer. Its own column so the poll
    # writes it with a plain UPDATE and can't overwrite a draft being saved.
    place = models.TextField(default='', blank=True)

    class Meta:
        indexes = [models.Index(fields=['patient', 'created_at'], name='emr_checkin_patient_at')]


class CheckInPlaceStep(models.Model):
    """Every change in where an iPad said the patient was (2026-12-11, form
    metrics step 1, SBR1 PLAN_CHECKIN_IPAD_FLOW_2026-12.md section 5).

    The iPad reports its place on every poll (every 10 seconds while a form
    is open); `CheckInSession.place` keeps only the latest. A row is written
    when the screen, the question on screen, its n of m, or the iPad's state
    changes: `moving`, `quiet` (untouched a minute or more) or `asking`
    ("Are you still there?"). Time on a question is the gap to the next row
    of the same session, to about 10 seconds. Never an answer, never a name:
    the screen, a question key the form itself has, numbers.

    Written only by `apps.mobile_api.check_in._note_place`; read by the
    `report_check_in_times` command.
    """
    session = models.ForeignKey(CheckInSession, related_name='place_steps', on_delete=models.CASCADE)
    form_key = models.CharField(max_length=40)
    screen = models.CharField(max_length=16)
    key = models.CharField(max_length=80, blank=True, default='')
    number = models.PositiveSmallIntegerField(null=True, blank=True)
    count = models.PositiveSmallIntegerField(null=True, blank=True)
    state = models.CharField(max_length=8, default='moving')
    at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=['form_key', 'at'], name='emr_checkin_step_form_at')]


class CheckInResult(models.Model):
    """One coded result from a check-in form (2026-11-26, SBR1
    PLAN_MEDICARE_AWV_QUESTIONNAIRE_2026-11.md): a score (PHQ-9 total,
    AUDIT-C, STEADI), a screen with its finding (CMS2's depression screening
    assessment, positive or negative), a coded answer (tobacco status,
    advance directive), or something staff enter on review (the Mini-Cog's
    clock and words, a follow-up plan).

    **The table the quality feed will send to OpenEMR**; nothing sends it
    yet. Rows are never edited: a correction is a new row, and the old one
    points at it (`superseded_by`). `entered_by` is null for what the
    patient (or `respondent`) answered on the iPad, and the staff member for
    review entries. `effective_at` is when it happened (the form's submit
    time), which is what a measure's look-back counts.

    Written only by `apps.mobile_api.check_in`.
    """
    session = models.ForeignKey(CheckInSession, related_name='results', on_delete=models.CASCADE)
    patient = models.ForeignKey(User, related_name='check_in_results', on_delete=models.CASCADE)
    key = models.CharField(max_length=60)
    code_system = models.CharField(max_length=20, blank=True)
    code = models.CharField(max_length=40, blank=True)
    value = models.CharField(max_length=255, blank=True)
    value_system = models.CharField(max_length=20, blank=True)
    value_code = models.CharField(max_length=40, blank=True)
    unit = models.CharField(max_length=40, blank=True)
    effective_at = models.DateTimeField()
    respondent = models.CharField(max_length=20, default='patient')
    entered_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    superseded_by = models.ForeignKey('self', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)

    class Meta:
        indexes = [models.Index(fields=['patient', 'key', 'effective_at'], name='emr_checkinres_pat_key')]


class OfficeDocument(models.Model):
    """A document in the practice's Office list (2026-11-18): office business
    that belongs on no chart — audit requests, forms to fill in and fax back.

    Owner decisions, same day: it replaces the fax review's "set aside" and
    "do it later"; every staff member sees the list (patients never); a
    document stays until someone deletes it, files it to a chart, or sends
    it back to the unassigned pool; it can be handed to several people at
    once (`OfficeHandoff`) and faxed out with a cover page.

    The `Document` row keeps its file, its versions (`DocumentEdit`) and,
    when it came from a pool, its `team`, which is where "back to
    unassigned" returns it. A document is in Office exactly when this row
    exists; the pool list leaves such documents out.

    `source` says where it came from: `pool`, `queue` (taken off a chart
    from the physician's queue), `returned` (taken off a chart after being
    sent back), `upload` (added straight to Office), `later` / `set_aside`
    (moved from the retired fax review states), or `chart` (a copy of a
    chart document, or the pages of a chart fax that failed; the chart is
    `source_patient`, 2026-11-18).

    Written only by `apps.mobile_api.office` (and the fax review's
    compatibility routes, which call it).
    """
    POOL = 'pool'
    QUEUE = 'queue'
    RETURNED = 'returned'
    UPLOAD = 'upload'
    LATER = 'later'
    SET_ASIDE = 'set_aside'
    CHART = 'chart'

    document = models.OneToOneField(Document, related_name='office', on_delete=models.CASCADE)
    moved_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    moved_at = models.DateTimeField()
    source = models.CharField(max_length=16, default=POOL)
    note = models.TextField(blank=True, default='')
    source_patient = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)


class DeletedDocument(models.Model):
    """A deleted PDF that can still be brought back (owner ask 2026-12-05;
    `emr.document_trash`). The document row and its files are kept, in
    limbo: no patient, no team, no Office row, so no list shows it.
    `snapshot` (JSON) says where it was and what it was linked to. Each
    person holds at most one; it is purged when they delete another, or
    after `document_trash.HOLD_HOURS`."""
    CHART = 'chart'
    POOL = 'pool'
    OFFICE = 'office'

    document = models.OneToOneField(Document, related_name='trash', on_delete=models.CASCADE)
    deleted_by = models.ForeignKey(User, related_name='+', on_delete=models.CASCADE)
    deleted_at = models.DateTimeField()
    origin = models.CharField(max_length=16)
    snapshot = models.TextField(default='{}')

    class Meta:
        app_label = 'emr'
        indexes = [models.Index(fields=['deleted_by', 'deleted_at'], name='emr_deleteddoc_by_at')]


class OfficeHandoff(models.Model):
    """One person an Office document was handed to (2026-11-18).

    One row per (document, person). Handing it to someone again reopens the
    row: the new note replaces the old, `seen_at` and `done_at` are cleared.
    `done_at` is that person saying their part is finished; the document
    stays in Office either way. A fax out of Office that fails is handed
    back to its sender this way, so the failure reaches them.

    Written only by `apps.mobile_api.office` (and `_settle_fax`).
    """
    document = models.ForeignKey(Document, related_name='office_handoffs', on_delete=models.CASCADE)
    user = models.ForeignKey(User, related_name='+', on_delete=models.CASCADE)
    handed_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    handed_at = models.DateTimeField()
    note = models.TextField(blank=True, default='')
    seen_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = [('document', 'user')]
        indexes = [models.Index(fields=['user', 'done_at'], name='emr_officehandoff_user_done')]


def set_portrait_history_path(instance, filename):
    """Random object key for a kept copy of a replaced chart photo
    (2026-11-20). The name never carries the patient's; the extension of
    the photo it copies is kept."""
    import uuid as _uuid
    ext = os.path.splitext(filename or '')[1].lower()
    if not ext or len(ext) > 6:
        ext = '.jpg'
    return 'portrait_history/{0}{1}'.format(_uuid.uuid4(), ext)


class PortraitHistory(models.Model):
    """A profile photo that was replaced, kept (2026-11-20).

    One row per replaced photo, written by `UserProfile.save()` through
    `emr.portrait_history.keep_replaced_portrait` BEFORE the new photo is
    saved, so every writer is covered: the check-in iPad's apply, the
    Django admin, the retired web forms. `image` is a
    COPY of the old file under its own random key, so nothing a profile
    later writes can reach it (legacy uploads were named after the user's
    file, and GCS overwrites by default). Empty `image` = the old file was
    already missing from storage when it was replaced; `original_name`
    still says what the profile held. Rows are never deleted by app code.
    """
    SOURCE_CHECK_IN = 'check_in'
    SOURCE_APP = 'app'          # Settings → Edit Profile in the app (2026-11-21)
    SOURCE_UNKNOWN = 'unknown'

    user = models.ForeignKey(User, related_name='portrait_history', on_delete=models.CASCADE)
    image = models.FileField(upload_to=set_portrait_history_path, max_length=255, blank=True)
    original_name = models.CharField(max_length=255)
    replaced_at = models.DateTimeField(default=timezone.now)
    replaced_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    source = models.CharField(max_length=16, default=SOURCE_UNKNOWN)

    class Meta:
        indexes = [models.Index(fields=['user', 'replaced_at'], name='emr_portraithist_user_at')]


class MissingStoredFile(models.Model):
    """A file a record names that storage does not have (2026-11-24).

    The offline copy's file list is built from the database alone: nothing
    asks storage while a list is built (thousands of files, every few
    minutes, from every Mac). A record whose file is gone can then never be
    copied, and every Mac that lists it says "Not complete" for good. The
    first real fill (2026-11-23) met 17: eight problem photos from 2022 and
    nine chart photos, all 404 in the bucket.

    `check_offline_files` asks storage once for every file the list could
    offer and keeps one row per record whose file it found missing; the list
    leaves those out. `key` is the list's own key ('image:531'). `file_path`
    is the stored name storage didn't have, so a record that later gets a
    new file (a new name) is listed again. A row only leaves a file out of
    the list; nothing about the record itself changes.
    """
    key = models.CharField(max_length=40, unique=True)
    file_path = models.TextField()
    checked_on = models.DateTimeField(default=timezone.now)


# ---------------------------------------------------------------------------
# The screening module on Fit and well (2026-11-30; SBR1
# PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B): colon, breast, cervix,
# lung, bone density and the one-time aortic aneurysm ultrasound. The rules
# and the status are `emr.screening`; the routes `apps.mobile_api.screening`.
# A screening is named by its key in `emr.screening.SCREENINGS` ('colon',
# 'breast', 'cervix', 'lung', 'bone_density', 'aaa'), never by a choice list
# here: the rule table is the one place the keys and test types live.
# ---------------------------------------------------------------------------

class ScreeningPlan(models.Model):
    """What the practice decided about one screening for one patient
    (2026-11-30). One row per (patient, screening), made the first time
    anything is decided; a screening with no row follows the routine rules.

    **The status is never stored.** It moves with the calendar (a screening
    comes due on a day nobody writes anything), so `emr.screening.status`
    works it out on every read from this row, the patient's
    `ScreeningEvent`s, age, sex and today. These fields are its inputs:

      * `risk` 'high' (a physician or mid-level): screen this patient even
        outside the routine group (colon before 45, a woman under 65 for
        bone density). `risk_set_*` says who and when; the old colon module's
        risk assessment comes over the same way.
      * `next_due`: a date a physician or mid-level set (after an abnormal
        result, or a repeat interval of their choosing). It holds until a
        test performed after the day it was set.
      * `declined_on`: the patient declined; due again 12 months later.
      * `not_appropriate_at`: stops the screening until someone undoes it
        (a hysterectomy, limited life expectancy). Physicians and mid-levels
        only; `not_appropriate_reason` says why.
      * `ordered_on`: an order is out; no new reminder until a result
        arrives or 90 days pass. Written by the `ordered` route, which the
        app calls when a screening todo is checked off as "ordered" (SBR1
        plan, "Todos", 2026-12-02).
      * `risk_factors`: text, one factor a line (the old module's factors).
        Physicians and mid-levels change it, with the risk (owner,
        2026-11-30).
      * `rule_version`: the rules in force when the row was last written.
    """
    patient = models.ForeignKey(User, related_name='screening_plans', on_delete=models.CASCADE)
    screening = models.CharField(max_length=20)
    risk = models.CharField(max_length=10, default='normal')
    risk_set_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    risk_set_at = models.DateTimeField(null=True, blank=True)
    risk_factors = models.TextField(blank=True, default='')
    # High risk's schedule (2026-12-15, emr.screening_risk): the reason's key,
    # and a start age / interval only where a person set one by hand.
    # `db_default`: an older revision (a rollback, or the minutes of a deploy)
    # inserts rows without this column.
    risk_reason = models.CharField(max_length=20, blank=True, default='', db_default='')
    risk_start_age = models.PositiveSmallIntegerField(null=True, blank=True)
    risk_interval_years = models.PositiveSmallIntegerField(null=True, blank=True)
    next_due = models.DateField(null=True, blank=True)
    next_due_set_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    next_due_set_at = models.DateTimeField(null=True, blank=True)
    declined_on = models.DateField(null=True, blank=True)
    declined_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    not_appropriate_at = models.DateTimeField(null=True, blank=True)
    not_appropriate_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    not_appropriate_reason = models.CharField(max_length=255, blank=True, default='')
    ordered_on = models.DateField(null=True, blank=True)
    ordered_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    rule_version = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['patient', 'screening'], name='emr_screeningplan_one')]


class ScreeningRiskChange(models.Model):
    """Every change of a screening's risk, and every yearly review of it
    (2026-12-15). Never deleted; one person's choices within ten minutes are
    one 'set' row, since the app saves each as it is made.

    `kind` is 'set' (high risk set or its schedule changed), 'lowered' (back
    to average, with the reason the owner requires in `note`) or 'reviewed'
    (a physician or mid-level looked at it and left it as it is). The risk
    fields are the plan's after the change. One row per screening, so each
    organ carries its own time.
    """
    patient = models.ForeignKey(User, related_name='screening_risk_changes', on_delete=models.CASCADE)
    screening = models.CharField(max_length=20)
    kind = models.CharField(max_length=10)
    risk = models.CharField(max_length=10)
    risk_reason = models.CharField(max_length=20, blank=True, default='')
    risk_factors = models.TextField(blank=True, default='')
    start_age = models.PositiveSmallIntegerField(null=True, blank=True)
    interval_years = models.PositiveSmallIntegerField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True, default='')
    changed_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['patient', 'screening', 'changed_at'], name='emr_screenrisk_pat')]


class ScreeningEvent(models.Model):
    """One screening test for a patient (2026-11-30): a colonoscopy, a FIT,
    a mammogram, dated the day it was done.

    `source` says who entered it:
      * 'report'  — from a filed report (recorded with a chart document);
      * 'patient' — the patient's answer on the check-in iPad (a Yearly
        physical or Medicare wellness form). A range ("1–3 years ago")
        counts as its older end, so a reminder is never late; the patient's
        words stay in `reported_range`. It stops the reminder (owner
        decision 7) but shows as patient-reported until a report is linked;
      * 'staff'   — "record a result" or "done elsewhere" on Fit and well;
      * 'legacy'  — imported from the old colon module.
    `document` is the linked report, whatever the source. `test_type` ''
    means not stated (the patient was not sure which test); it counts with
    the shortest interval of its screening. `result` is 'normal',
    'abnormal' or 'not_stated'; `result_detail` keeps the words ("adenomatous
    polyps", "BI-RADS 2"). `client_uuid` makes a retried write return the
    first row: the app's key, or one derived from the check-in session or the
    old module's row. `check_in_session` is the form a patient answer came
    from.
    """
    patient = models.ForeignKey(User, related_name='screening_events', on_delete=models.CASCADE)
    screening = models.CharField(max_length=20)
    test_type = models.CharField(max_length=30, blank=True, default='')
    performed_on = models.DateField()
    reported_range = models.CharField(max_length=60, blank=True, default='')
    # Where the patient said the test was done (a check-in form's "Where was
    # it done?" or "Who is your eye doctor?"), as they said it; '' when not
    # said. `emr.records_requests.lookup` asks there first.
    reported_place = models.CharField(max_length=120, blank=True, default='')
    result = models.CharField(max_length=12, default='not_stated')
    result_detail = models.CharField(max_length=255, blank=True, default='')
    note = models.TextField(blank=True, default='')
    source = models.CharField(max_length=10)
    document = models.ForeignKey('Document', null=True, blank=True, related_name='screening_events',
                                 on_delete=models.SET_NULL)
    check_in_session = models.ForeignKey('CheckInSession', null=True, blank=True, related_name='+',
                                         on_delete=models.SET_NULL)
    entered_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    entered_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    client_uuid = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        indexes = [models.Index(fields=['patient', 'screening', 'performed_on'], name='emr_screenevent_pat')]


class ScreeningNote(models.Model):
    """A note on one screening for one patient (2026-11-30): staff's "add a
    note" ('staff'), the old colon module's notes ('legacy'), or something a
    check-in form said that a person must act on ('patient': a reported
    hysterectomy, which only a physician or mid-level may turn into "not
    appropriate"). Notes are never edited; `client_uuid` as on events."""
    patient = models.ForeignKey(User, related_name='screening_notes', on_delete=models.CASCADE)
    screening = models.CharField(max_length=20)
    text = models.TextField()
    source = models.CharField(max_length=10, default='staff')
    author = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)
    client_uuid = models.UUIDField(null=True, blank=True, unique=True)

    class Meta:
        indexes = [models.Index(fields=['patient', 'screening', 'created_at'], name='emr_screennote_pat')]


class SmokingHistory(models.Model):
    """The patient's smoking history as a staff member set it (2026-12-07):
    'never', 'former' or 'current', with pack-years and the year quit where
    known. One row per patient; setting it again replaces it.

    The lung and aortic aneurysm screenings read it beside the tobacco
    answers of the check-in forms, whichever is newer
    (`emr.screening_check_in.smoking_history`), so "never smoked" is said
    once and not typed as a reason on each screening. Any staff role may set
    it (owner, 2026-12-07). `emr.smoking` is the one writer; it also puts a
    "Tobacco" line in My Story's Behaviors section, which people read and
    nothing reads back.
    """
    patient = models.OneToOneField(User, related_name='smoking_history', on_delete=models.CASCADE)
    status = models.CharField(max_length=10)
    pack_years = models.FloatField(null=True, blank=True)
    quit_year = models.IntegerField(null=True, blank=True)
    set_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    set_at = models.DateTimeField(default=timezone.now)


class ScreeningTodo(models.Model):
    """A todo that stands for one screening: made by the nightly job
    (2026-12-02; SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B,
    "Todos"), or by a person pressing Add Todo on the screening's row
    (2026-12-15). `due_on` is the date the screening gave it: while the
    todo's own date still equals it, the todo follows the screening
    (`screening_todos.follow`); once a person dates it, it is theirs.

    One row per screening per due cycle, made in the same transaction as the
    todo, so the job never makes a second todo for one cycle, whatever
    becomes of the first: checked off on an older app that doesn't ask what
    happened, deleted, renamed, moved. The unique constraint holds that even
    for two runs at once.

    `cycle` is the due date the todo was made for and the order date in force
    then ('2027-03-01|' or '2027-03-01|2026-11-30'): an order that lapses
    after 90 days with no result is a new cycle on the same due date (the
    plan: "no new todo is made until a result arrives or 90 days pass").
    `todo` empties if the todo is deleted; the row stays, so the cycle is
    still marked as done.
    """
    patient = models.ForeignKey(User, related_name='screening_todos', on_delete=models.CASCADE)
    screening = models.CharField(max_length=20)
    cycle = models.CharField(max_length=32)
    due_on = models.DateField()
    todo = models.OneToOneField(ToDo, null=True, blank=True, related_name='screening_todo',
                                on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['patient', 'screening', 'cycle'],
                                               name='emr_screeningtodo_one')]


class ScreeningRecordsRequest(models.Model):
    """A fax asking another facility for the report of a study done there
    (2026-12-03; SBR1 PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md, build step 1).

    One row per request: a staff member's "Request report" on Fit and well,
    or the nightly job (`send_records_requests`, `requested_by` null). It
    asks for the report behind one `ScreeningEvent` the chart holds with no
    document (the patient's word, staff's "done elsewhere", the old colon
    module's record), so the test can be confirmed and kept as a report.

    The test and the place are copied here, so the row stays true if the
    event or the directory entry changes. `transmission` is the latest fax
    (a resend after 14 days replaces it; `sent_count` counts them).

    States: `sending` (row written, RingCentral not yet answered), `sent`,
    `failed` (RingCentral refused it, or the fax failed), `answered` (a
    report for this screening was linked on the chart), `no_record` (the
    facility said it has none; a person marked it), `no_answer` (30 days
    with no report; a todo asks a person to call). `basis` says what the
    request rested on: 'treatment' (HIPAA lets a facility send records to a
    treating physician) or, once the release consent exists, 'consent'.
    """
    SENDING = 'sending'
    SENT = 'sent'
    FAILED = 'failed'
    ANSWERED = 'answered'
    NO_RECORD = 'no_record'
    NO_ANSWER = 'no_answer'

    patient = models.ForeignKey(User, related_name='screening_records_requests', on_delete=models.CASCADE)
    screening = models.CharField(max_length=20)
    event = models.ForeignKey(ScreeningEvent, null=True, blank=True, related_name='records_requests',
                              on_delete=models.SET_NULL)
    test_type = models.CharField(max_length=30, blank=True, default='')
    performed_on = models.DateField(null=True, blank=True)
    reported_range = models.CharField(max_length=60, blank=True, default='')
    recipient = models.ForeignKey(FaxRecipient, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    recipient_name = models.CharField(max_length=255)
    fax_number = models.CharField(max_length=16)
    transmission = models.ForeignKey(FaxTransmission, null=True, blank=True, related_name='+',
                                     on_delete=models.SET_NULL)
    sent_count = models.PositiveSmallIntegerField(default=0)
    basis = models.CharField(max_length=10, default='treatment')
    status = models.CharField(max_length=12, default=SENDING)
    requested_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    physician = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)
    resent_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    answered_document = models.ForeignKey('Document', null=True, blank=True, related_name='+',
                                          on_delete=models.SET_NULL)
    follow_up_todo = models.ForeignKey(ToDo, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    error = models.TextField(blank=True, default='')
    client_uuid = models.UUIDField(null=True, blank=True, unique=True)
    # The patient's signed "Get my records from my other doctors" form sent
    # with the last fax of this request (2026-12-04), or None when there was
    # none on file (requests go either way: HIPAA treatment, 164.506(c)).
    release = models.ForeignKey('ConsentRecord', null=True, blank=True, related_name='+',
                                on_delete=models.SET_NULL)

    class Meta:
        indexes = [models.Index(fields=['patient', 'screening', 'created_at'], name='emr_recordsreq_pat'),
                   models.Index(fields=['status', 'sent_at'], name='emr_recordsreq_status')]


# ---------------------------------------------------------------------------
# Registration (2026-12-03; SBR1 PLAN_REGISTRATION_FORMS_2026-12.md).
#
# What the check-in iPad's registration forms collect and what staff keep on
# a chart: address, insurance, a minor's parents, a patient advocate, contact
# preferences, signed consents, the people the practice may talk with,
# records releases, the adults a parent lets bring a child, photo ID, and the
# queue of changes for OpenEMR once it is live. Written only by
# `apps.mobile_api.registration` (and the check-in submit it is called from).
# Rows are never deleted by app code: a revoked, replaced or expired row
# stays, marked, with who and when.
# ---------------------------------------------------------------------------

REGISTRATION_SOURCES = ('openemr', 'check_in', 'staff', 'paper')


class PatientAddress(models.Model):
    """One address of a patient: 'home', 'home2' (a child who lives in two
    homes) or 'mailing'.

    `source` says where the value came from. A value imported from OpenEMR
    and not yet confirmed has `confirmed_at` null. `openemr_fingerprint` is
    the hash of what OpenEMR said at the last import, so the next import can
    tell "OpenEMR still says what it said when the patient confirmed" (keep
    the patient's value) from "OpenEMR changed since" (show OpenEMR's).
    """
    patient = models.ForeignKey(User, related_name='registration_addresses', on_delete=models.CASCADE)
    kind = models.CharField(max_length=10, default='home')
    line1 = models.CharField(max_length=200, blank=True, default='')
    line2 = models.CharField(max_length=200, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=2, blank=True, default='')
    zip_code = models.CharField(max_length=10, blank=True, default='')
    source = models.CharField(max_length=10, default='check_in')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    openemr_fingerprint = models.CharField(max_length=64, blank=True, default='')
    updated_at = models.DateTimeField(default=timezone.now)
    updated_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)

    class Meta:
        unique_together = [('patient', 'kind')]


class PatientPharmacy(models.Model):
    """The pharmacy a patient uses (owner 2026-12-08): kind 'local' (a store
    from the area list `emr.pharmacies`, by NPI, or one the patient typed
    when it wasn't there, with no NPI) or 'mail' (a mail-order pharmacy, by
    name). Check-in asks once, then asks the patient to confirm it at each
    visit; `confirmed_at` is the last time they did. `active` false = the
    patient said they no longer use one (the row stays). `source` is
    'check_in' or 'staff'."""
    patient = models.ForeignKey(User, related_name='registration_pharmacies', on_delete=models.CASCADE)
    kind = models.CharField(max_length=10, default='local')
    npi = models.CharField(max_length=10, blank=True, default='')
    name = models.CharField(max_length=200, blank=True, default='')
    address = models.CharField(max_length=200, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    zip_code = models.CharField(max_length=10, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    active = models.BooleanField(default=True)
    source = models.CharField(max_length=10, default='check_in')
    session = models.ForeignKey('CheckInSession', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(default=timezone.now)
    updated_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)

    class Meta:
        unique_together = [('patient', 'kind')]


class PatientValue(models.Model):
    """What matters most to a patient, in one line (owner 2026-12-10).
    Check-in asks adults once a year and shows it back at every other visit
    for a one-tap "still true?". `text` is what is shown back: the choice
    they tapped, or their own words. `asked_on` is the clinic day of the last
    full answer (the yearly clock); `confirmed_on` the last day they answered
    or said it is still true. Written when the form is sent in, with no
    staff step. The chart's own copy is the "What matters to me" line in
    "Who I am" and the Values section of My Story."""
    patient = models.OneToOneField(User, related_name='personal_value', on_delete=models.CASCADE)
    text = models.CharField(max_length=300, blank=True, default='')
    asked_on = models.DateField(null=True, blank=True)
    confirmed_on = models.DateField(null=True, blank=True)
    session = models.ForeignKey('CheckInSession', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    updated_at = models.DateTimeField(default=timezone.now)


class PatientCoverage(models.Model):
    """One insurance card of a patient. `kind` says which card it is
    (2026-12-05): 'medicare' (the red, white and blue card), 'advantage',
    'rx', 'supplement', 'medicaid', 'other', or '' for a row from before
    cards were told apart (OpenEMR imports, older forms). `rank` is the
    billing order worked out from the kinds (`emr.registration.rerank`):
    'primary', 'secondary', 'third', 'fourth'; 'reference' for a Medicare
    card kept beside the Advantage plan that is billed instead; 'rx' for a
    prescription card; 'x:…' for a card the patient no longer has. `active`
    false = the patient said they no longer have it. The card's photos are a
    chart document (`card_document`, Registration label). Fingerprint rule as
    `PatientAddress`."""
    patient = models.ForeignKey(User, related_name='registration_coverages', on_delete=models.CASCADE)
    rank = models.CharField(max_length=10, default='primary')
    kind = models.CharField(max_length=12, blank=True, default='')
    active = models.BooleanField(default=True)
    payer = models.CharField(max_length=200, blank=True, default='')
    plan = models.CharField(max_length=200, blank=True, default='')
    member_id = models.CharField(max_length=60, blank=True, default='')
    group_number = models.CharField(max_length=60, blank=True, default='')
    subscriber_name = models.CharField(max_length=200, blank=True, default='')
    subscriber_dob = models.DateField(null=True, blank=True)
    subscriber_relationship = models.CharField(max_length=40, blank=True, default='')
    rx_bin = models.CharField(max_length=20, blank=True, default='')
    rx_pcn = models.CharField(max_length=20, blank=True, default='')
    rx_group = models.CharField(max_length=40, blank=True, default='')
    card_document = models.ForeignKey('Document', null=True, blank=True, related_name='+',
                                      on_delete=models.SET_NULL)
    card_photographed_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=10, default='check_in')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    openemr_fingerprint = models.CharField(max_length=64, blank=True, default='')
    updated_at = models.DateTimeField(default=timezone.now)
    updated_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)

    class Meta:
        unique_together = [('patient', 'rank')]


class PatientParent(models.Model):
    """One of a minor's parents, step-parents included (owner 2026-12-03).
    `legal` is "a legal parent or court-appointed guardian": a step-parent by
    marriage alone is not (counsel, 2026-12-03). `ended_at` is set when the
    list is replaced or the patient turns 18; the row stays as history."""
    patient = models.ForeignKey(User, related_name='registration_parents', on_delete=models.CASCADE)
    position = models.PositiveSmallIntegerField(default=1)
    name = models.CharField(max_length=200)
    relationship = models.CharField(max_length=40, blank=True, default='')
    legal = models.BooleanField(default=False)
    lives_with = models.CharField(max_length=10, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    email = models.CharField(max_length=254, blank=True, default='')
    address = models.CharField(max_length=300, blank=True, default='')
    carries_insurance = models.BooleanField(default=False)
    pays_bills = models.BooleanField(default=False)
    linked_user = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    court_order = models.BooleanField(default=False)
    court_order_document = models.ForeignKey('Document', null=True, blank=True, related_name='+',
                                             on_delete=models.SET_NULL)
    foster_card_document = models.ForeignKey('Document', null=True, blank=True, related_name='+',
                                             on_delete=models.SET_NULL)
    source = models.CharField(max_length=10, default='check_in')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_reason = models.CharField(max_length=20, blank=True, default='')


class PatientAdvocate(models.Model):
    """The patient advocate (health care power of attorney) a patient named.
    Their authority takes effect only as MCL 700.5508 says; this row records
    who, not that it is in effect. `document` is the scanned designation."""
    patient = models.OneToOneField(User, related_name='registration_advocate', on_delete=models.CASCADE)
    has_advocate = models.CharField(max_length=10, default='unknown')
    name = models.CharField(max_length=200, blank=True, default='')
    relationship = models.CharField(max_length=40, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    wants_information = models.BooleanField(default=False)
    document = models.ForeignKey('Document', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    source = models.CharField(max_length=10, default='check_in')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The successor advocate (2026-12-05), JSON {name, relationship, phone};
    # empty when none was named.
    successor = models.TextField(blank=True, default='')


class ContactPreference(models.Model):
    """How the patient wants to be contacted ("How we contact you"), and the
    emergency contact. An emergency contact alone may not hear about care;
    that is `SharingContact`."""
    patient = models.OneToOneField(User, related_name='registration_contact', on_delete=models.CASCADE)
    detailed_voicemail = models.BooleanField(default=False)
    texts = models.BooleanField(default=False)
    email_ok = models.BooleanField(default=False)
    emergency_name = models.CharField(max_length=200, blank=True, default='')
    emergency_relationship = models.CharField(max_length=40, blank=True, default='')
    emergency_phone = models.CharField(max_length=20, blank=True, default='')
    guarantor_name = models.CharField(max_length=200, blank=True, default='')
    guarantor_relationship = models.CharField(max_length=40, blank=True, default='')
    guarantor_phone = models.CharField(max_length=20, blank=True, default='')
    guarantor_address = models.CharField(max_length=300, blank=True, default='')
    source = models.CharField(max_length=10, default='check_in')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # The emergency contacts list (2026-12-05), JSON {contacts: [{name,
    # relationship, phone}], confirmed_at, source}. The first contact is
    # also kept in the three emergency_* columns, which older Mac builds read.
    emergency_list = models.TextField(blank=True, default='')


class ConsentRecord(models.Model):
    """One signed document: 'registration' (care, payment, privacy notice,
    contact), 'sharing_people', 'records_release', 'minor_parents',
    'minor_adults'. Keeps the form version and the SHA-256 of the exact text
    shown, the signer and their authority, and the filed PDF. A revoked or
    expired consent stays, marked. `paper` = signed on paper and scanned."""
    patient = models.ForeignKey(User, related_name='registration_consents', on_delete=models.CASCADE)
    kind = models.CharField(max_length=20)
    form_key = models.CharField(max_length=40, blank=True, default='')
    form_version = models.PositiveIntegerField(default=1)
    text_sha256 = models.CharField(max_length=64, blank=True, default='')
    signer_name = models.CharField(max_length=200, blank=True, default='')
    signer_relationship = models.CharField(max_length=40, blank=True, default='')
    paper = models.BooleanField(default=False)
    session = models.ForeignKey('CheckInSession', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    document = models.ForeignKey('Document', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    device_name = models.CharField(max_length=100, blank=True, default='')
    signed_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    revoke_note = models.CharField(max_length=300, blank=True, default='')
    recorded_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)


class SharingContact(models.Model):
    """A person the practice may talk with about the patient's care (HIPAA
    164.510(b)), from a signed 'sharing_people' consent. `hears`:
    'everything' or 'appointments_billing'."""
    patient = models.ForeignKey(User, related_name='registration_sharing', on_delete=models.CASCADE)
    consent = models.ForeignKey(ConsentRecord, null=True, blank=True, related_name='contacts',
                                on_delete=models.SET_NULL)
    name = models.CharField(max_length=200)
    relationship = models.CharField(max_length=40, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    hears = models.CharField(max_length=24, default='everything')
    voicemail = models.BooleanField(default=False)
    pickup = models.BooleanField(default=False)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    revoke_note = models.CharField(max_length=300, blank=True, default='')


class RecordRelease(models.Model):
    """A HIPAA authorization to send records to one recipient who is not
    treating the patient (45 CFR 164.508), from a signed 'records_release'
    consent. `parts` and `sensitive` are JSON lists."""
    patient = models.ForeignKey(User, related_name='registration_releases', on_delete=models.CASCADE)
    consent = models.ForeignKey(ConsentRecord, null=True, blank=True, related_name='releases',
                                on_delete=models.SET_NULL)
    fax_recipient = models.ForeignKey('FaxRecipient', null=True, blank=True, related_name='+',
                                      on_delete=models.SET_NULL)
    recipient_name = models.CharField(max_length=255)
    recipient_detail = models.CharField(max_length=300, blank=True, default='')
    scope = models.CharField(max_length=10, default='whole')
    date_from = models.DateField(null=True, blank=True)
    date_to = models.DateField(null=True, blank=True)
    parts = models.TextField(default='[]')
    purpose = models.CharField(max_length=100, blank=True, default='')
    sensitive = models.TextField(default='[]')
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    revoke_note = models.CharField(max_length=300, blank=True, default='')


class MinorCareAdult(models.Model):
    """An adult a minor's legal parent or guardian lets bring the child and
    agree to the care marked (`may_agree_to`, JSON list), from a signed
    'minor_adults' consent. Lasts 180 days (MCL 700.5103); counsel agreed
    2026-12-03 that it may be signed on the iPad."""
    patient = models.ForeignKey(User, related_name='registration_minor_adults', on_delete=models.CASCADE)
    consent = models.ForeignKey(ConsentRecord, null=True, blank=True, related_name='adults',
                                on_delete=models.SET_NULL)
    name = models.CharField(max_length=200)
    relationship = models.CharField(max_length=40, blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    may_agree_to = models.TextField(default='[]')
    id_document = models.ForeignKey('Document', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(User, null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    revoke_note = models.CharField(max_length=300, blank=True, default='')


class PhotoIdRecord(models.Model):
    """A photographed photo ID: the patient's, or for a minor the signing
    parent's or a listed adult's (`whose`, `whose_name`). The license number
    is never stored as data; it is only in the filed image. The name and
    date of birth read from the barcode are compared with the chart and the
    results kept (`name_matches`, `dob_matches`; null when not read)."""
    patient = models.ForeignKey(User, related_name='registration_photo_ids', on_delete=models.CASCADE)
    whose = models.CharField(max_length=10, default='patient')
    whose_name = models.CharField(max_length=200, blank=True, default='')
    kind = models.CharField(max_length=12, default='license')
    issuing_state = models.CharField(max_length=2, blank=True, default='')
    expires_on = models.DateField(null=True, blank=True)
    name_matches = models.BooleanField(null=True, blank=True)
    dob_matches = models.BooleanField(null=True, blank=True)
    document = models.ForeignKey('Document', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    session = models.ForeignKey('CheckInSession', null=True, blank=True, related_name='+', on_delete=models.SET_NULL)
    photographed_at = models.DateTimeField(default=timezone.now)


class OpenEMRSyncItem(models.Model):
    """One change waiting to be written to OpenEMR once it is live (owner
    2026-12-03: synchronize after the migration). `kind`: 'address',
    'coverage', 'contact', 'parents', 'document'. `payload` is JSON of the
    values to write; `fields` the field names (the log names fields, never
    values). `status`: 'queued', 'sent', 'refused', 'conflict'. Nothing is
    queued while OPENEMR_SYNC_ENABLED is off."""
    patient = models.ForeignKey(User, related_name='openemr_sync_items', on_delete=models.CASCADE)
    kind = models.CharField(max_length=12)
    payload = models.TextField(default='{}')
    fields = models.TextField(default='[]')
    status = models.CharField(max_length=10, default='queued', db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)
