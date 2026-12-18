"""Check-in on an iPad (2026-11-17, SBR1 PLAN_IPAD_CHECK_IN_2026-11.md).

When a patient arrives, a staff member sends a form from the Mac to one of
the clinic's iPads, hands the iPad over, and gets it back with the answers
(and, when asked, a photo for the chart) on the server. Rules, each
load-bearing:

  * **The iPad never holds a staff login.** It is paired once with a short
    code made on a Mac, then signs every request with a random token whose
    SHA-256 is all the server keeps. The token opens the `checkin/kiosk/...`
    routes below and nothing else: every other route authenticates by
    session cookie, which the iPad never has. These routes ignore any
    session cookie too, so a staff login can't act as a device.
  * **The iPad sees one patient at a time, and only after they prove who
    they are.** Until the date of birth matches (or the last name, for a
    chart with no date of birth), the iPad knows only that a form is
    waiting: no name, no form, no prefilled phone. Three wrong tries lock
    the form (`locked`) and the Mac says so.
  * **One hand-off per iPad at a time.** A send may carry several forms
    (2026-11-26): they share a `batch`, open one after another in the
    server's form order after one date-of-birth check, and each is filed and
    reviewed on its own. Sending again cancels whatever was waiting or open
    on that iPad. A form queued behind an open one doesn't expire while it
    waits; its time starts when it opens.
  * **An iPad too old for what is sent is refused** (`update_ipad`): the
    iPad reports its build in its User-Agent, and an old build would show a
    new kind of question as a text box, or say "hand it back" after the
    first of several forms.
  * **Submitting files the form to the chart at once**, as a PDF document
    written here, with its text stored as the document's text so chart
    search finds it without OCR. The staff member who sent it is the
    document's author. The chart's stamp moves.
  * **The photo and any new phone or email reach the chart only when a staff
    member applies them** (`apply`). A wrong patient's face must never
    become a chart photo by itself. Applying writes the profile and moves
    the chart's stamp; nothing is applied twice.
  * **So do the patient's values** (2026-11-30, the Yearly physical and the
    Medicare wellness form): what matters most to them goes into a shared
    My Story section "Values" and one dated line of "Who I am", which a
    newer form replaces rather than adds to.
  * **A retried submit files nothing twice** (`submit_client_uuid`), and a
    retried send creates nothing twice (`client_uuid`).
  * **Staff only, on charts they can open.** Patients and strangers get a
    JSON 404, so the app can tell a refusal from a server without these
    routes (an HTML 404).
  * **The photo is re-encoded as JPEG here** (at most 1200 px, EXIF gone,
    turned upright), so nothing from the iPad's camera metadata is kept.

`CHECK_IN_ENABLED=false` switches it off: the device list answers
`enabled: false`, and every other route answers 503 `check_in_disabled`.
"""
import datetime
import hashlib
import io
import json
import logging
import re
import secrets
import uuid

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from emr import check_in_form_help as form_help
from emr import check_in_forms as forms
from emr import code_status
from emr import registration
from emr import screening_check_in
from emr import simple_pdf
from emr.models import (CheckInDevice, CheckInPlaceStep, CheckInResult, CheckInSession, Document, FaxRecipient,
                        MyStoryTab,
                        MyStoryTextComponent,
                        MyStoryTextComponentEntry, PatientController, PatientValue, PortraitHistory,
                        UserProfile)
from emr.mutation_stamp import touch_patient_stamp
from emr.portrait_history import set_new_portrait
from emr.storable import storable_text
from problems_app.operations import add_problem_activity

from . import views as api

LOGGER = logging.getLogger('smallbrain.checkin')

PAIRING_MINUTES = 15
WAIT_MINUTES = 30          # sent, nobody has started it
FILL_MINUTES = 60          # started, not yet submitted
VERIFY_ATTEMPTS = 3
PHOTO_MAX_BYTES = 15 * 1024 * 1024
PHOTO_MAX_SIDE = 1200
LATE_SAVE_SECONDS = 120    # a closed form still takes the iPad's last save
RECENT_HOURS = 12          # closed sessions still listed, so the Mac can say what happened
_CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'  # no 0/O, 1/I/L
OPEN = ('waiting', 'verified')
# Closed without being filed: the patient walked away (the iPad's idle
# timer), staff took it back or a newer form replaced it, or its time ran
# out. Answers saved on such a form are offered to the next one of the same
# kind sent the same day (`_stopped_answers`).
STOPPED = ('abandoned', 'cancelled', 'expired')
# A hand-off set aside to finish later (2026-12-11, SBR1
# PLAN_CHECKIN_IPAD_FLOW_2026-12.md 4b): staff pressed Pause on the Mac,
# someone pressed Pause on the iPad, or the patient walked away. Its iPad is
# free for other patients at once; its answers and the question the patient
# was on are kept; it opens again on either iPad, date of birth first
# (`_resume_hand_off`). It ends at the close of the clinic day (`_deadline`).
PAUSED = 'paused'
# The iPad screens that mean a form is open on it (its place report).
FORM_SCREENS = ('intro', 'photo', 'page', 'question', 'review')
# Never carried into another form: a memory test is taken in one sitting,
# with a word list chosen for that send, and a drawing belongs to the form
# that stored it.
_NOT_RESUMED = ('word_registration', 'word_recall', 'drawing', 'signature', 'card_photo')
MAX_FORMS_PER_SEND = 8      # registration (2026-12-03) can add up to five short forms
# The first Small Brain Check-In build with the between-forms screen and the
# AWV's answer types. Both clinic iPads must run it before either is used.
MULTI_FORM_MIN_APP_BUILD = 92
DRAWING_MAX_BYTES = 5 * 1024 * 1024
STROKES_MAX_BYTES = 2 * 1024 * 1024
_UA_BUILD = re.compile(r'SBRCheckIn(?:-debug)?/(\d+)')

RESPONDENTS = {'Me, the patient': 'patient', 'A family member': 'family',
               'A caregiver': 'caregiver', 'Someone else': 'other'}
# What the physician records beside a positive screen (review sheet). The
# measures' value sets are confirmed in VSAC before the quality feed codes
# these; until then they are kept by key.
FOLLOW_UP_TOPICS = ('depression', 'anxiety', 'falls', 'tobacco', 'alcohol', 'drugs', 'bmi',
                    'blood_pressure', 'social_needs', 'elder_safety', 'urinary', 'cognition',
                    'advance_care_planning')
FOLLOW_UP_CHOICES = ('referral', 'counselling', 'medicine', 'education', 'recheck', 'declined',
                     'none_needed')


def minicog_enabled():
    """The AWV's memory topic (the iPad gives the Mini-Cog). On by default
    since the author's written permission for giving it on a tablet arrived
    (owner, 2026-11-26); `CHECK_IN_MINICOG_ENABLED=false` switches it off."""
    return bool(getattr(settings, 'CHECK_IN_MINICOG_ENABLED', True))


def awv_enabled():
    return bool(getattr(settings, 'AWV_FORM_ENABLED', True))


def physical_enabled():
    """The Yearly physical (2026-11-30); `PHYSICAL_FORM_ENABLED=false` hides
    it from the Mac's list and refuses a send of it."""
    return bool(getattr(settings, 'PHYSICAL_FORM_ENABLED', True))


def dob_one_day_off_enabled():
    """A birth date one day from the chart's is let in and flagged for
    staff (2026-12-10); `CHECK_IN_DOB_ONE_DAY_OFF=false` refuses it again."""
    return bool(getattr(settings, 'CHECK_IN_DOB_ONE_DAY_OFF', True))


def value_enabled():
    """What matters most to the patient, asked on Check-in (2026-12-10);
    `CHECK_IN_VALUE_ENABLED=false` takes the page off and stops the
    wellness forms' own answers filing themselves (staff tick them again)."""
    return bool(getattr(settings, 'CHECK_IN_VALUE_ENABLED', True))


VALUE_YEARLY_DAYS = 365


def _value_context(patient, age, today):
    """(context, the line shown back) for the personal value: asked of
    adults, in full once a year, confirmed with one tap in between."""
    row = PatientValue.objects.filter(patient=patient).first()
    text = (row.text if row else '') or ''
    return {
        'value_page': value_enabled() and age is not None and age >= 18,
        'has_value': bool(text),
        'value_due': not text or row.asked_on is None or (today - row.asked_on).days >= VALUE_YEARLY_DAYS,
        'value_today': bool(row and text and row.confirmed_on == today),
    }, text


def _refresh_value(session, now):
    """`value_today` read again as a form opens: the Check-in before it in
    the hand-off may have just taken the answer (then the wellness form
    doesn't ask again), or the patient skipped it there (then it does).
    True when the session's context changed."""
    kiosk = _kiosk_data(session)
    context = kiosk.get('context')
    if not isinstance(context, dict) or 'value_today' not in context:
        return False
    row = PatientValue.objects.filter(patient_id=session.patient_id).first()
    today = bool(row and row.text and row.confirmed_on == timezone.localdate(now))
    if context['value_today'] == today:
        return False
    context['value_today'] = today
    session.kiosk_data = json.dumps(kiosk)
    return True


def _refresh_people(session, now):
    """The people buttons read again as a form opens (2026-12-17): the form
    before it in the hand-off may have just named someone, who is then a
    button here. Only for a form with no answers of its own yet, so an
    answer is always checked against the buttons the patient saw. True when
    the session's facts changed."""
    kiosk = _kiosk_data(session)
    facts, context = kiosk.get('facts'), kiosk.get('context')
    if not isinstance(facts, dict) or not isinstance(context, dict) or 'known_people' not in facts:
        return False
    if _json_dict(session.answers):
        return False
    people_facts, people_context, people_prefill = registration.people_extras(session.patient, now)
    if people_facts['people_choices'] == facts.get('people_choices'):
        return False
    facts.update(people_facts)
    context.update(people_context)
    prefill = {key: value for key, value in (kiosk.get('prefill') or {}).items()
               if key not in registration.PERSON_PICK_KEYS}
    prefill.update(people_prefill)
    kiosk['prefill'] = prefill
    session.kiosk_data = json.dumps(kiosk)
    return True


def _record_value(session, definition, answers, now):
    """What matters most to the patient files itself as the form is sent in
    (owner 2026-12-10): from Check-in's own page (one answer, or "still
    true"), or from a wellness form's page. A full answer becomes the value
    shown back at later visits, the dated "What matters to me" line in
    "Who I am" and the Values section of My Story, in the name of the staff
    member who sent the form. "Still true" only records the day. Returns
    'answered', 'confirmed' or None."""
    if not value_enabled():
        return None
    keys = {f['key'] for f in forms.fields(definition)}
    text, values, confirmed = '', None, False
    if 'value_pick' in keys:
        pick = answers.get('value_pick')
        if pick == forms.VALUE_SOMETHING_ELSE:
            own = ' '.join(str(answers.get('value_other') or '').split())
            text = '' if forms.filler_answer(own) else own
        elif isinstance(pick, str) and pick:
            text = pick
        elif answers.get('value_same') == forms.VALUE_STILL_TRUE:
            confirmed = True
        values = (text, [])
    else:
        values = _values(definition, answers)
        if values:
            text = values[0] or '; '.join(values[1])
    if not text and not confirmed:
        return None
    day = _answered_on(session)
    patient = session.patient
    # Locked: the values line is a read-modify-write of the summary.
    profile, _ = UserProfile.objects.select_for_update().get_or_create(user=patient)
    row, _ = PatientValue.objects.select_for_update().get_or_create(patient=patient)
    if confirmed:
        if not row.text:
            return None
        row.confirmed_on = day
        row.updated_at = now
        row.save(update_fields=['confirmed_on', 'updated_at'])
        return 'confirmed'
    row.text, row.asked_on, row.confirmed_on, row.session, row.updated_at = text[:300], day, day, session, now
    row.save()
    author = session.sent_by or patient
    if _add_values(patient, profile, author, values, day):
        # Only the summary: not the photo handling in the profile's save().
        UserProfile.objects.filter(pk=profile.pk).update(summary=profile.summary)
    kiosk = _kiosk_data(session)
    kiosk['values_filed'] = True
    session.kiosk_data = json.dumps(kiosk)
    session.save(update_fields=['kiosk_data'])
    return 'answered'


def _file_value(session, definition, answers, now):
    """`_record_value` in its own savepoint: a failure never costs the
    patient the form they just sent in."""
    try:
        with transaction.atomic():
            outcome = _record_value(session, definition, answers, now)
    except Exception:
        LOGGER.exception('personal value from check-in session %s failed (non-fatal)', session.id)
        return
    if outcome:
        # Never the words themselves.
        _log('checkin_value_filed', session_id=session.id, form=session.form_key, outcome=outcome)


def _offered(key):
    if key not in forms.FORMS:
        return False
    if key == 'awv':
        return awv_enabled()
    if key == 'physical':
        return physical_enabled()
    if forms.FORMS[key].get('registration'):
        # Registration forms (2026-12-03): off until REGISTRATION_FORMS_ENABLED;
        # the teen page has its own switch (later phase).
        if key == 'teen_private':
            return registration.enabled() and bool(getattr(settings, 'TEEN_PRIVATE_FORM_ENABLED', False))
        return registration.enabled()
    return True


def _definition(session, kiosk=None):
    """The form as this patient was sent it: the facts kept with the
    session (names, the insurance line, the practice's numbers) filled in.
    Every route that reads or checks a form's fields uses this, so a choice
    built from facts ("Who brought Sam today?") checks against the options
    the patient saw."""
    definition = forms.form(session.form_key)
    facts = (kiosk if kiosk is not None else _kiosk_data(session)).get('facts')
    return forms.personalize(definition, facts) if facts else definition


def _ref_of(field, value):
    """The upload ref an image answer carries (a drawing or signature is
    the ref itself; a card photo is {ref, barcode?})."""
    if field['type'] == 'card_photo':
        return value.get('ref') if isinstance(value, dict) else None
    return value


def enabled():
    return bool(getattr(settings, 'CHECK_IN_ENABLED', True))


def _log(event, **fields):
    LOGGER.info(json.dumps(dict(
        severity='INFO', message=event, event=event,
        serviceContext={'service': 'smallbrain-api'}, **fields), default=str))


def _refuse(error, http_status, **extra):
    return JsonResponse(dict(success=False, error=error, **extra), status=http_status)


def _not_found():
    return _refuse('not_found', 404)


def _disabled():
    return _refuse('check_in_disabled', 503)


def _hash(secret):
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


def _body(request):
    try:
        value = json.loads(request.body or b'{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _display(user):
    if user is None:
        return ''
    return user.get_full_name() or user.username


def _iso(dt):
    return dt.isoformat() if dt else None


def _is_staff(user):
    return api._fax_caller_is_staff(user)


def _civil_dob(profile):
    """The chart's date of birth as the app reads it: the date part of the
    stored instant in UTC (Detroit-midnight rows and legacy UTC-midnight
    rows both land on the right day; see SyncMappers.parseCivilDate)."""
    if profile is None or profile.date_of_birth is None:
        return None
    return profile.date_of_birth.astimezone(datetime.timezone.utc).date()


def _profile(user):
    try:
        return user.profile
    except UserProfile.DoesNotExist:
        return None


# ---------------------------------------------------------------------------
# Expiry, done lazily: nothing on the server runs on a schedule.
# ---------------------------------------------------------------------------

def _kiosk_data(session):
    return _json_dict(session.kiosk_data)


def _parse_iso(text):
    try:
        return datetime.datetime.fromisoformat(text) if text else None
    except (TypeError, ValueError):
        return None


def _is_queued(session):
    """A form of a several-form hand-off waiting behind an earlier one that
    is still open: it doesn't expire, and it opens when that one is in."""
    return (bool(session.batch) and session.status == 'waiting'
            and CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id,
                                              id__lt=session.id, status__in=OPEN).exists())


def _waiting_since(session):
    """When a waiting form's time starts: when it was sent, or resumed."""
    resumed = _parse_iso(_kiosk_data(session).get('resumed_at'))
    return max(session.created_at, resumed) if resumed else session.created_at


def _clinic_day_end(moment):
    """The midnight after `moment`, the clinic's time."""
    day = timezone.localtime(moment).date() + datetime.timedelta(days=1)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time.min))


def _deadline(session):
    if session.status == PAUSED:
        paused = _parse_iso((_kiosk_data(session).get('paused') or {}).get('at')) or session.created_at
        return _clinic_day_end(paused)
    if session.status == 'waiting':
        if _is_queued(session):
            return None
        return _waiting_since(session) + datetime.timedelta(minutes=WAIT_MINUTES)
    if session.status == 'verified':
        started = session.verified_at or session.created_at
        draft_at = _parse_iso(_kiosk_data(session).get('draft_at'))
        if draft_at and draft_at > started:
            started = draft_at
        return started + datetime.timedelta(minutes=FILL_MINUTES)
    return None


def _close_rest(session, status, now, statuses=OPEN, later_only=True, closed_by=None):
    """The forms of `session`'s hand-off still in `statuses` end with it: by
    default the open ones queued behind it; with `later_only=False` the
    earlier ones too (Take Back and a paused hand-off end whole). Each keeps
    `closed_by` when given."""
    if not session.batch:
        return []
    rows = (CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id, status__in=statuses)
            .exclude(pk=session.pk))
    if later_only:
        rows = rows.filter(id__gt=session.id)
    rest = list(rows.values_list('id', flat=True))
    if closed_by is None:
        CheckInSession.objects.filter(id__in=rest).update(status=status, closed_at=now)
        return rest
    for row in CheckInSession.objects.filter(id__in=rest):
        kiosk = _kiosk_data(row)
        kiosk['closed_by'] = closed_by
        row.status, row.closed_at, row.kiosk_data = status, now, json.dumps(kiosk)
        row.save(update_fields=['status', 'closed_at', 'kiosk_data'])
    return rest


def _pause_hand_off(session, by, now, user=None):
    """Pauses `session` and every form of its hand-off still open. Each
    keeps its answers, its place (`place`, the question the patient was on)
    and its iPad, offered first on resume; the iPad is free at once (it shows
    only open forms). `by`: 'staff', 'ipad' or 'walked_away'. Returns the ids
    paused."""
    ids = [session.id]
    if session.batch:
        ids = list(CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id,
                                                 status__in=OPEN).values_list('id', flat=True))
    stamp = {'at': now.isoformat(), 'by': by, 'device_id': session.device_id}
    if user is not None:
        stamp['user_id'] = user.id
    rows = [session] + list(CheckInSession.objects.select_for_update().filter(id__in=ids).exclude(pk=session.pk))
    for row in rows:
        kiosk = _kiosk_data(row)
        kiosk['paused'] = dict(stamp, was=row.status)
        row.status = PAUSED
        row.kiosk_data = json.dumps(kiosk)
        row.save(update_fields=['status', 'kiosk_data'])
    return sorted(row.id for row in rows)


def _paused_rows(session):
    """The paused forms of `session`'s hand-off, in the order they open."""
    rows = CheckInSession.objects.filter(pk=session.pk)
    if session.batch:
        rows = CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id)
    return rows.filter(status=PAUSED).order_by('id')


def _resume_needs_build(rows):
    """The iPad build a resumed hand-off needs: what its send needed."""
    needed = [MULTI_FORM_MIN_APP_BUILD] if len(rows) > 1 else []
    for row in rows:
        definition = _definition(row)
        if definition is None:
            continue
        context = _kiosk_data(row).get('context') or {}
        needed.append(definition.get('min_app_build') or 0)
        if context.get('registration') is True:
            needed.append(definition.get('visit_min_app_build') or 0)
    return max(needed or [0])


def _resume_hand_off(session, device, now):
    """The paused forms of `session`'s hand-off open again on `device`,
    waiting for the date of birth, with fresh tries and a fresh 30 minutes.
    The whole hand-off moves with them, so "Form 2 of 3" and the photo-once
    rule still see the forms already in. Whatever was open on `device`
    closes, as a send closes it. Returns (the ids resumed, the ids closed)."""
    paused = list(_paused_rows(session).select_for_update())
    replaced = []
    for row in CheckInSession.objects.select_for_update().filter(device=device, status__in=OPEN):
        kiosk_row = _kiosk_data(row)
        kiosk_row['closed_by'] = 'resent' if row.patient_id == session.patient_id else 'replaced'
        row.status, row.closed_at, row.kiosk_data = 'cancelled', now, json.dumps(kiosk_row)
        row.save(update_fields=['status', 'closed_at', 'kiosk_data'])
        replaced.append(row.id)
    if session.batch and session.device_id != device.id:
        CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id).update(device=device)
    for row in paused:
        kiosk = _kiosk_data(row)
        kiosk.pop('paused', None)
        kiosk['pauses'] = int(kiosk.get('pauses') or 0) + 1
        kiosk['resumed_at'] = now.isoformat()
        answers = _json_dict(row.answers)
        definition = _definition(row, kiosk)
        # The question the patient was on, kept here: the iPad's first poll
        # from the date-of-birth screen replaces the place (2026-12-11 review).
        key = _resume_key(definition, _json_dict(row.place).get('key'))
        fields = forms.fields(definition) if definition else []
        tested = [f['key'] for f in fields if f['type'] in MEMORY_TEST]
        recall = [f['key'] for f in fields if f['type'] == 'word_recall']
        if tested and any(k in answers for k in tested) and not any(answers.get(k) for k in recall):
            # Paused in the middle of the memory test: it is taken in one
            # sitting, so it starts again, with a new word list.
            for k in tested:
                answers.pop(k, None)
                (kiosk.get('drawings') or {}).pop(k, None)
            kiosk['minicog_list'] = _next_word_list(row.patient)
            key = tested[0]
            row.answers = json.dumps(answers)
        if key:
            kiosk['resume_key'] = key
        row.status, row.verify_attempts, row.device = 'waiting', 0, device
        row.kiosk_data = json.dumps(kiosk)
        # The place is from before the pause, and the Mac would show it as
        # where the patient is now (2026-12-12 review); the iPad reports a new
        # one from the date-of-birth screen.
        row.place = ''
        row.save(update_fields=['status', 'verify_attempts', 'device', 'kiosk_data', 'answers', 'place'])
    session.refresh_from_db()
    return [row.id for row in paused], replaced


def _stopped_answers(patient, definition, kiosk, now):
    """(form, answers) to carry into a new form of `definition` for
    `patient`, or (None, {}).

    Send Again picks up where the patient stopped (owner 2026-12-02): a
    patient started the Yearly physical in the waiting room, was roomed, and
    the iPad gave up; sending it again started her at question 1. The
    answers come from the newest form of the same kind that closed without
    being filed (`STOPPED`):
      * the same form at the same version (a new version means a changed
        meaning);
      * sent today, the clinic's day;
      * newer than any form of that kind already filed, so a form finished
        after a break is never handed its old answers again.
    The iPad sends saved answers only after the date of birth matches
    (`_kiosk_open_form`'s `draft`), and opens at the first question not yet
    answered. Answers that no longer fit (another medicine list, a question
    now hidden) are left out one by one rather than losing all of them."""
    start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    same_kind = CheckInSession.objects.filter(patient=patient, form_key=definition['key'])
    filed = (same_kind.filter(status__in=('submitted', 'reviewed')).order_by('-id')
             .values_list('id', flat=True).first())
    candidates = (same_kind.filter(form_version=definition['version'], status__in=STOPPED,
                                   created_at__gte=start)
                  .exclude(answers__in=('', '{}')))
    if filed is not None:
        candidates = candidates.filter(id__gt=filed)
    for source in candidates.order_by('-id')[:5]:
        answers = _resumable(definition, _json_dict(source.answers), kiosk)
        if answers:
            return source, answers
    return None, {}


def _carried(session, definition, now):
    """{key: {"value", "on"}} for the form's `carry` questions (2026-12-11,
    SBR1 PLAN_CHECKIN_IPAD_FLOW_2026-12.md section 2): each the patient's
    newest filed answer, from any form that has the question, filed in the
    last `forms.CARRY_DAYS`. The newest form that has the question decides:
    skipped there (or hidden by its own rules), nothing is carried. `on` is
    the clinic's day the answer was sent in."""
    asked = {field['key']: field for field in forms.fields(definition)}
    wanted = {key: field for key, field in asked.items() if field.get('carry')}
    from_records = set(asked) & registration.RECORD_ANSWER_KEYS
    if not wanted and not from_records:
        return {}
    since = now - datetime.timedelta(days=forms.CARRY_DAYS)
    filed = (CheckInSession.objects
             .filter(patient_id=session.patient_id, status__in=('submitted', 'reviewed'),
                     submitted_at__gte=since)
             .exclude(pk=session.pk).order_by('-submitted_at', '-id')
             .values_list('form_key', 'answers', 'submitted_at'))
    carried = {}
    for form_key, answers_text, submitted_at in filed[:40]:
        source = forms.FORMS.get(form_key)
        if not source:
            continue
        has = {field['key'] for field in forms.fields(source)} & set(wanted)
        if not has:
            continue
        answers = _json_dict(answers_text)
        for key in has:
            value = forms.carried_value(wanted.pop(key), answers.get(key))
            if value is not None:
                carried[key] = {'value': value, 'on': timezone.localdate(submitted_at).isoformat(),
                                'from': 'answer'}
        if not wanted:
            break
    if from_records:
        # What the chart's records say (a mailing address on file, the
        # people we may talk with, a staff member's change to the contact
        # permissions) outranks a past answer.
        for key, (value, day) in registration.record_answers(session.patient, now).items():
            if key not in from_records:
                continue
            if value is None:
                if (carried.get(key) or {}).get('value') is True:
                    del carried[key]
                continue
            prior = carried.get(key) or {}
            if prior.get('from') == 'answer' and day and prior.get('on', '') >= day:
                # The patient answered since the record last changed (2026-12-11
                # review: a "No" to "mail somewhere else?" left the old
                # mailing address on file, which then said "Yes").
                continue
            if forms.carried_value(dict(asked[key], carry=True), value) is not None:
                carried[key] = {'value': value, 'on': day, 'from': 'record'}
    return carried


def _refresh_carried(session, now):
    """The carried answers read as the form opens, so a form filed earlier in
    the same hand-off counts. True when they changed."""
    kiosk = _kiosk_data(session)
    definition = _definition(session, kiosk)
    if definition is None:
        return False
    carried = _carried(session, definition, now)
    if carried == (kiosk.get('carried') or {}):
        return False
    if carried:
        kiosk['carried'] = carried
    else:
        kiosk.pop('carried', None)
    session.kiosk_data = json.dumps(kiosk)
    return True


def _resumable(definition, raw, kiosk):
    """The answers of a stopped form that still fit `definition` as it is
    being sent now: cleaned as a draft is, with any answer that fails taken
    out on its own."""
    by_key = {f['key']: f for f in forms.fields(definition)}
    # The code status questions are asked again: the status on file, and so
    # the question itself, may have changed since.
    raw = {key: value for key, value in raw.items()
           if key in by_key and by_key[key]['type'] not in _NOT_RESUMED
           and key not in code_status.QUESTION_KEYS + ('code_status_who',)}
    context = kiosk.get('context') or {}
    while raw:
        try:
            return forms.clean_answers(definition, raw, context, kiosk, partial=True)
        except forms.AnswerError as error:
            if error.field not in raw:
                return {}
            raw.pop(error.field)
    return {}


_DROPPABLE = ('bad_value', 'too_long')


def _draft_answers(definition, raw, kiosk):
    """A draft's answers, keeping what passes (2026-12-04): the iPad saves as
    the patient types, so a half-typed phone number or email costs that one
    answer, not the whole save. (answers, dropped keys). A body that isn't
    answers, or names a question the form doesn't have, still raises
    AnswerError: that is a mismatch, not something half typed."""
    if not isinstance(raw, dict):
        raise forms.AnswerError('not_an_object')
    raw = dict(raw)
    context = kiosk.get('context') or {}
    dropped = []
    while True:
        try:
            return forms.clean_answers(definition, raw, context, kiosk, partial=True), dropped
        except forms.AnswerError as error:
            if error.code not in _DROPPABLE or not error.field or error.field not in raw:
                raise
            raw.pop(error.field)
            dropped.append(error.field)


def _takes_late_save(session, now):
    """A form this iPad had open that closed in the last two minutes (taken
    back, closed by a new send, walked away from, out of time) still takes
    the iPad's last save (2026-12-04): the iPad hears of the closing at its
    next poll, up to 10 seconds later, and what the patient entered meanwhile
    used to be refused and lost. Never a filed form; the form stays closed."""
    if session.status == 'waiting':
        # Paused and resumed between two of the iPad's polls (2026-12-11
        # review): what it entered meanwhile is still its form's, for the
        # same two minutes after the resume.
        kiosk = _kiosk_data(session)
        resumed = _parse_iso(kiosk.get('resumed_at'))
        return (bool(kiosk.get('pauses')) and session.verified_at is not None and resumed is not None
                and now - resumed <= datetime.timedelta(seconds=LATE_SAVE_SECONDS))
    if session.status == PAUSED:
        # Paused from the Mac (2026-12-11): the same two minutes.
        paused = _parse_iso((_kiosk_data(session).get('paused') or {}).get('at'))
        return (session.verified_at is not None and paused is not None
                and now - paused <= datetime.timedelta(seconds=LATE_SAVE_SECONDS))
    return (session.status in STOPPED and session.verified_at is not None
            and session.document_id is None and session.closed_at is not None
            and now - session.closed_at <= datetime.timedelta(seconds=LATE_SAVE_SECONDS))


MEMORY_TEST = ('word_registration', 'drawing', 'word_recall')


def _resume_key(definition, key, dropped=()):
    """Where a picked-up form opens (2026-12-11): the question the patient
    was on, except that a question whose answer didn't come along (a memory
    test, a signature, a card picture: `_NOT_RESUMED`; `dropped`) is asked
    again rather than skipped, so the form opens at the first one before
    `key`. Inside the memory test it opens at the test's start: a new word
    list has to be given. '' when the form no longer has the question."""
    if not key or definition is None:
        return key or ''
    fields = forms.fields(definition)
    order = [field['key'] for field in fields]
    if key not in order:
        return ''
    kinds = {field['key']: field['type'] for field in fields}
    if kinds[key] in MEMORY_TEST:
        return next(k for k in order if kinds[k] in MEMORY_TEST)
    for candidate in order[:order.index(key)]:
        if candidate in dropped:
            return candidate
    return key


def _open_resume_key(session, kiosk):
    """Where a form opens on the iPad (2026-12-12 review). The place the
    iPad reported counts only when it was reported during this opening: an
    iPad started again mid-form. A place from before a pause, or from a poll
    still inside the form after a quick pause and resume, could skip a memory
    test that starts again, so then the question kept at resume
    (`_resume_hand_off`), then the one the stopped form Send Again picked up
    from."""
    place = _json_dict(session.place)
    at = _parse_iso(place.get('at'))
    if place.get('key') and at is not None and session.verified_at is not None and at > session.verified_at:
        return place['key']
    return kiosk.get('resume_key') or (kiosk.get('resumed') or {}).get('key') or ''


def _resumed(source, answers, definition=None):
    """What a form picking up an earlier one keeps about it: which form, how
    many answers, and (2026-12-11) the question the patient was on when it
    stopped, from the iPad's last place, so an iPad build that reads it
    opens right there (`_resume_key`)."""
    out = {'from': source.id, 'answers': len(answers)}
    kinds = {field['key']: field['type'] for field in forms.fields(definition)} if definition else {}
    dropped = {k for k in set(_json_dict(source.answers)) - set(answers) if kinds.get(k) in _NOT_RESUMED
               or k in code_status.QUESTION_KEYS}
    key = _resume_key(definition, _json_dict(source.place).get('key'), dropped)
    if key:
        out['key'] = key
    return out


def _refresh_resume(session, now):
    """Send Again's answers read again as the patient starts (2026-12-04):
    the form it picks up from may have taken the iPad's last save after this
    one was sent (a form closed moments before). Only for a form with nothing
    of its own yet: one that was waiting for a date of birth, or the next
    form of a hand-off. True when the answers changed."""
    kiosk = _kiosk_data(session)
    if kiosk.get('pauses'):
        # Paused and resumed (2026-12-11): the form holds its own answers.
        return False
    definition = _definition(session, kiosk)
    if definition is None:
        return False
    source, answers = _stopped_answers(session.patient, definition, kiosk, now)
    if source is None or source.id >= session.id or answers == _json_dict(session.answers):
        return False
    kiosk['resumed'] = _resumed(source, answers, definition)
    session.answers = json.dumps(answers)
    session.kiosk_data = json.dumps(kiosk)
    _log('checkin_resumed', session_id=session.id, from_session=source.id, answers=len(answers), at='start')
    return True


def _expire_if_due(session, now=None):
    deadline = _deadline(session)
    if deadline is not None and (now or timezone.now()) >= deadline:
        now = now or timezone.now()
        if session.status == PAUSED:
            # Paused and not resumed the same day: the hand-off ends whole.
            kiosk = _kiosk_data(session)
            kiosk['closed_by'] = 'paused'
            session.status, session.closed_at, session.kiosk_data = 'expired', now, json.dumps(kiosk)
            session.save(update_fields=['status', 'closed_at', 'kiosk_data'])
            rest = _close_rest(session, 'expired', now, statuses=(PAUSED,), later_only=False, closed_by='paused')
            _log('checkin_expired', session_id=session.id, device_id=session.device_id, also=rest, paused=True)
            return True
        session.status = 'expired'
        session.closed_at = now
        session.save(update_fields=['status', 'closed_at'])
        rest = _close_rest(session, 'expired', now)
        _log('checkin_expired', session_id=session.id, device_id=session.device_id, also=rest)
        return True
    return False


# ---------------------------------------------------------------------------
# JSON shapes
# ---------------------------------------------------------------------------

def device_json(device, now=None):
    now = now or timezone.now()
    if device.revoked_at:
        state = 'removed'
    elif device.token_hash:
        state = 'paired'
    elif device.pairing_expires_at and device.pairing_expires_at > now:
        state = 'pairing'
    else:
        state = 'unpaired'
    return {
        'id': device.id,
        'name': device.name,
        'state': state,
        'paired_at': _iso(device.paired_at),
        'last_seen_at': _iso(device.last_seen_at),
        'pairing_expires_at': _iso(device.pairing_expires_at) if state == 'pairing' else None,
        'app_build': device.app_build,
    }


PRIVATE_READERS = ('physician', 'mid-level')


def session_json(session, include_answers=False, viewer=None):
    definition = _definition(session)
    data = {
        'id': session.id,
        'patient_id': session.patient_id,
        'patient_name': _display(session.patient),
        'device_id': session.device_id,
        'device_name': session.device.name if session.device_id else '',
        'form_key': session.form_key,
        'form_title': definition['title'] if definition else session.form_key,
        'form_version': session.form_version,
        'batch': session.batch,
        'status': session.status,
        'sent_by_name': _display(session.sent_by),
        'created_at': _iso(session.created_at),
        'verified_at': _iso(session.verified_at),
        'submitted_at': _iso(session.submitted_at),
        'closed_at': _iso(session.closed_at),
        'reviewed_at': _iso(session.reviewed_at),
        'reviewed_by_name': _display(session.reviewed_by),
        'has_photo': bool(session.photo and session.photo.name),
        'document_id': session.document_id,
        'applied': _json_list(session.applied),
        # How many answers this form took over from one the patient stopped
        # (`_stopped_answers`); 0 when it started empty.
        'resumed_answers': (_kiosk_data(session).get('resumed') or {}).get('answers', 0),
    }
    if session.status == PAUSED:
        # A paused hand-off (2026-12-11): who paused it and when, how much
        # it holds, and the question the patient was on.
        pause = _kiosk_data(session).get('paused') or {}
        data['answered_count'] = len(_json_dict(session.answers))
        data['paused'] = {'at': pause.get('at'), 'by': pause.get('by'),
                          'by_name': _display(User.objects.filter(pk=pause['user_id']).first())
                          if pause.get('user_id') else '',
                          'ends_at': _iso(_deadline(session))}
        last = paused_place_json(session)
        if last is not None:
            data['place'] = last
    if session.status in STOPPED:
        # How much a stopped form holds, so the Mac can offer "File What's
        # Answered" (2026-12-04); `unfinished_fileable` is false once filed.
        answers = _json_dict(session.answers)
        data['answered_count'] = len(answers)
        data['unfinished_fileable'] = bool(answers) and fileable_unfinished(session, definition)
        # Why a form closed at the front desk did (2026-12-04): taken_back,
        # replaced (the iPad was sent another patient's forms) or resent.
        data['closed_reason'] = _kiosk_data(session).get('closed_by')
    place = place_json(session)
    if place is not None:
        data['place'] = place
    if include_answers and definition and definition.get('private') and \
            getattr(_profile(viewer), 'role', None) not in PRIVATE_READERS:
        # A teen's private page: physicians and mid-levels only.
        data['private'] = True
        include_answers = False
    if include_answers:
        answers = _json_dict(session.answers)
        kiosk = _kiosk_data(session)
        context = kiosk.get('context') or {}
        data['answers'] = [
            {'question': q, 'answer': a}
            for q, a in (forms.answered_lines(definition, answers, context, kiosk) if definition else [])
        ]
        profile = _profile(session.patient)
        data['proposed'] = _proposed_changes(session.patient, profile, answers)
        data['flags'] = (forms.flags(definition, answers, context, kiosk) if definition else []) + \
            list(kiosk.get('registration_notes') or []) + \
            ([kiosk['verify_note']] if kiosk.get('verify_note') else [])
        data['urgent'] = forms.urgent(definition, answers, context) if definition else []
        data['scores'] = [{'key': x['key'], 'name': x['name'], 'total': x['total'], 'band': x['band'],
                           'flagged': x['flagged']}
                          for x in (forms.scores(definition, answers, context) if definition else [])]
        data['respondent'] = _respondent(definition, answers) if definition else 'patient'
        data['drawings'] = sorted((kiosk.get('drawings') or {}).keys())
        data['results'] = [_result_json(r) for r in session.results.filter(superseded_by__isnull=True)
                           .select_related('entered_by').order_by('id')]
        minicog = _minicog_review(definition, answers, kiosk) if definition else None
        if minicog:
            data['minicog'] = minicog
        values = _values(definition, answers) if definition else None
        if kiosk.get('values_filed'):
            # Already on the chart: it filed itself when the form came in.
            data['values_filed'] = True
        elif values:
            # What "Add values to My Story and Who I am" would write.
            data['values'] = {'what_matters': values[0], 'matters_most': values[1],
                              'line': _values_line(values[0], values[1], _answered_on(session))}
    return data


# ---------------------------------------------------------------------------
# The patient's values (2026-11-30, SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md
# decision 22): on review, what matters most to the patient can go into My
# Story ("Values") and "Who I am" (the profile summary on the Overview).
# ---------------------------------------------------------------------------

VALUES_TAB = 'Values'
VALUES_TEXT = 'What matters most to me'
VALUES_PICKS = 'Most important to me'
_VALUES_LINE = re.compile(r'^What matters to me \((\d{1,2})/(\d{1,2})/(\d{4})\):')


def _values(definition, answers):
    """What the patient said matters to them, from a form that asks it (the
    Yearly physical, the Medicare wellness form): (their own words, the up
    to three picks), or None when the form doesn't ask or neither was
    answered."""
    if not {f['key'] for f in forms.fields(definition)} & {'what_matters', 'matters_most'}:
        return None
    text = str(answers.get('what_matters') or '').strip()
    picks = [p for p in answers.get('matters_most') or [] if isinstance(p, str) and p]
    if not text and not picks:
        return None
    return text, picks


def _answered_on(session):
    """The clinic's day the patient answered (submitted) the form."""
    return timezone.localtime(session.submitted_at).date() if session.submitted_at else timezone.localdate()


def _values_line(text, picks, day):
    """The "Who I am" line: "What matters to me (11/30/2026): …", on one
    line. Picks are joined with semicolons: one of them has a comma."""
    body = ' '.join(text.split())
    if picks:
        listed = 'Most important to me: ' + '; '.join(picks)
        body = '%s%s %s' % (body, '' if body[-1] in '.!?' else '.', listed) if body else listed
    return 'What matters to me (%s): %s' % (day.strftime('%-m/%-d/%Y'), body)


def _summary_with(summary, line, day):
    """`summary` with the values line in it: an earlier values line replaced
    where it was (any more of them dropped), else `line` added on a line of
    its own at the end. Every other line stays exactly as written. None when
    the summary already has a line from a later form than `day` (it isn't
    replaced by an older one)."""
    summary = summary or ''
    lines = summary.split('\n')
    found = []
    for index, text in enumerate(lines):
        match = _VALUES_LINE.match(text.strip())
        if not match:
            continue
        month, day_of_month, year = (int(part) for part in match.groups())
        try:
            written = datetime.date(year, month, day_of_month)
        except ValueError:
            written = None
        if written is not None and written > day:
            return None
        found.append(index)
    if found:
        lines[found[0]] = line
        for index in reversed(found[1:]):
            del lines[index]
        return '\n'.join(lines)
    if not summary.strip():
        return line
    return summary + ('' if summary.endswith('\n') else '\n') + line


def _values_section(patient, reviewer):
    """The chart's "Values" My Story section: {component name: component}.

    A shared section, as Social History is. `get_my_story` shows a shared
    (`is_all`) section on every chart whose physician (PatientController)
    wrote it, so the section is made once per physician, in the chart
    physician's name, and found again on their other charts: no migration,
    and the app's ordinary My Story pull brings it (it lists sections by id,
    so it sorts last). A chart with no physician gets a section of its own.
    Entries are always the chart's own."""
    physicians = list(PatientController.objects.filter(patient=patient).order_by('id')
                      .values_list('physician_id', flat=True))

    def visible(rows):
        return rows.filter(private=False).filter(Q(patient=patient) | Q(is_all=True, author_id__in=physicians))

    tab = visible(MyStoryTab.objects.filter(name=VALUES_TAB)).order_by('id').first()
    if tab is None:
        author_id = reviewer.id if reviewer.id in physicians else (physicians[0] if physicians else None)
        if author_id is not None:
            # Two of one physician's charts reviewed at once still make one.
            UserProfile.objects.select_for_update().filter(user_id=author_id).first()
            tab = visible(MyStoryTab.objects.filter(name=VALUES_TAB)).order_by('id').first()
        if tab is None:
            tab = MyStoryTab.objects.create(name=VALUES_TAB, patient=patient, author_id=author_id or reviewer.id,
                                            is_all=author_id is not None, private=False)
    components = {}
    for name in (VALUES_TEXT, VALUES_PICKS):
        component = visible(MyStoryTextComponent.objects.filter(tab=tab, name=name)).order_by('id').first()
        if component is None:
            component = MyStoryTextComponent.objects.create(
                name=name, tab=tab, patient=patient, author_id=tab.author_id, is_all=tab.is_all, private=False)
        components[name] = component
    return components


def _add_values(patient, profile, reviewer, values, day):
    """Writes the values to My Story (authored by the reviewer, dated now)
    and puts the line in `profile.summary` (the caller saves the profile).
    Returns whether the summary changed."""
    text, picks = values
    components = _values_section(patient, reviewer)
    if text:
        MyStoryTextComponentEntry.objects.create(component=components[VALUES_TEXT], text=text, patient=patient,
                                                 author=reviewer)
    if picks:
        MyStoryTextComponentEntry.objects.create(component=components[VALUES_PICKS], text='; '.join(picks),
                                                 patient=patient, author=reviewer)
    summary = _summary_with(profile.summary, _values_line(text, picks, day), day)
    if summary is None or summary == profile.summary:
        return False
    profile.summary = summary
    return True


def _respondent(definition, answers):
    key = definition.get('respondent_key')
    if not key or key not in answers:
        return 'patient'
    return RESPONDENTS.get(answers[key], 'other')


def _result_json(row):
    return {'id': row.id, 'key': row.key, 'code_system': row.code_system, 'code': row.code,
            'value': row.value, 'value_code': row.value_code, 'unit': row.unit,
            'effective_at': _iso(row.effective_at), 'respondent': row.respondent,
            'entered_by_name': _display(row.entered_by) if row.entered_by_id else ''}


def _minicog_review(definition, answers, kiosk):
    """What the review sheet needs to score the Mini-Cog: the list given,
    what the patient said back, the suggested count (the physician confirms
    it), and whether a clock drawing came in."""
    version, words = forms.word_list(kiosk)
    keys = {f['type']: f['key'] for f in forms.fields(definition)
            if f['type'] in ('word_registration', 'word_recall', 'drawing')}
    if not version or 'word_recall' not in keys:
        return None
    said = answers.get(keys['word_recall'], '')
    drawing = (kiosk.get('drawings') or {}).get(keys.get('drawing', ''), {})
    return {'list_version': version, 'words': words, 'said': said,
            'suggested_words': len(forms.recalled_words(said, words)),
            'registration': answers.get(keys.get('word_registration', '')),
            'clock_field': keys.get('drawing'), 'has_clock': bool(drawing),
            'clock_seconds': round((drawing.get('duration_ms') or 0) / 1000) if drawing else None,
            'clock_pauses': drawing.get('pause_count') if drawing else None}


def _json_list(text):
    try:
        value = json.loads(text or '[]')
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _json_dict(text):
    try:
        value = json.loads(text or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _proposed_changes(patient, profile, answers):
    """Phone and email the patient typed that differ from the chart."""
    out = []
    current_phone = forms.normalize_phone(profile.phone_number if profile else '') or (profile.phone_number if profile else '')
    if answers.get('phone') and answers['phone'] != current_phone:
        out.append({'field': 'phone', 'current': (profile.phone_number if profile else '') or '', 'new': answers['phone']})
    if answers.get('email') and answers['email'].lower() != (patient.email or '').lower():
        out.append({'field': 'email', 'current': patient.email or '', 'new': answers['email']})
    return out


# ---------------------------------------------------------------------------
# The device's own routes (token auth, no session)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Where the patient is in the form (2026-12-03). The iPad adds its place to
# the poll it already makes every 10 seconds while a form is open
# (`kiosk_current`'s query string): the screen, the question's key, "n of m",
# seconds since the screen was last touched, and whether it is asking "Are
# you still there?". The Mac shows it in the chart header. Rules:
#   * never an answer: a screen name, a key the form defines, numbers;
#   * a place that doesn't parse is ignored and the poll answers as before,
#     so an older iPad (no query string) and a newer one work alike;
#   * only the form this iPad has open, and only while it is open;
#   * times go to the Mac as seconds ago on the server's clock, so the Mac's
#     clock doesn't matter.
# ---------------------------------------------------------------------------

PLACE_SCREENS = ('verify', 'intro', 'photo', 'page', 'question', 'review')
PLACE_MAX_IDLE = 24 * 3600
PLACE_MAX_CLOSES_IN = 600


def _int_param(params, name, low, high):
    try:
        value = int(params.get(name, ''))
    except (TypeError, ValueError):
        return None
    return value if low <= value <= high else None


def _place_page(form_key, screen, key):
    """The form's page holding the question on screen (or a page's first
    question), found by key, so it is right however many pages the iPad was
    sent; None for a key the form doesn't have."""
    definition = forms.FORMS.get(form_key)
    if not definition or screen not in ('question', 'page') or not key:
        return None
    for page in definition['pages']:
        if any(field['key'] == key for field in page['fields']):
            return page
    return None


def _place_topic(form_key, screen, key):
    """The topic (the form's own page title) of the question on screen."""
    page = _place_page(form_key, screen, key)
    return (page.get('title') or None) if page else None


def clean_place(form_key, params, now):
    """The place the iPad reported, as stored, or None when it said nothing
    usable."""
    screen = params.get('screen')
    if screen not in PLACE_SCREENS:
        return None
    place = {'screen': screen, 'at': now.isoformat()}
    idle = _int_param(params, 'idle', 0, PLACE_MAX_IDLE)
    if idle is not None:
        place['idle'] = idle
    number = _int_param(params, 'n', 1, 999)
    count = _int_param(params, 'of', 1, 999)
    if number is not None and count is not None and number <= count:
        place['n'], place['of'] = number, count
    page = _place_page(form_key, screen, params.get('key'))
    if page is not None:
        # Only a key the form itself has (2026-12-11): it says where to pick
        # up after a break, and where the time went.
        place['key'] = params.get('key')
        if page.get('title'):
            place['topic'] = page['title']
    if params.get('asking') == '1':
        place['asking'] = True
        closes_in = _int_param(params, 'closes_in', 0, PLACE_MAX_CLOSES_IN)
        if closes_in is not None:
            place['closes_in'] = closes_in
    return place


# Untouched this long, a place is "quiet" (the Mac says so from a minute;
# `CheckInRules.quietAfter` on the Mac).
PLACE_QUIET_AFTER = 60


def place_state(place):
    """`asking` ("Are you still there?"), `quiet` (untouched a minute or
    more) or `moving`."""
    if place.get('asking'):
        return 'asking'
    if (place.get('idle') or 0) >= PLACE_QUIET_AFTER:
        return 'quiet'
    return 'moving'


def _place_step_changed(old, new):
    """Whether a new place starts a new step: another screen, question or
    n of m, or another state. Seconds ticking on the same question don't."""
    if not old:
        return True
    for key in ('screen', 'key', 'n', 'of'):
        if old.get(key) != new.get(key):
            return True
    return place_state(old) != place_state(new)


def _note_place(device, params, now):
    """Keeps the place the iPad sent with its poll on the form it has open.
    A plain UPDATE of one column: it never overwrites a draft being saved.
    Each change of place is also kept as a `CheckInPlaceStep` (2026-12-11),
    for the form metrics."""
    try:
        session_id = int(params.get('session', ''))
    except (TypeError, ValueError):
        return
    row = (CheckInSession.objects.filter(pk=session_id, device=device, status__in=OPEN)
           .values_list('form_key', 'place').first())
    if row is None:
        return
    form_key, stored = row
    place = clean_place(form_key, params, now)
    if place is None:
        return
    CheckInSession.objects.filter(pk=session_id, device=device, status__in=OPEN).update(
        place=json.dumps(place))
    if _place_step_changed(_json_dict(stored), place):
        try:
            with transaction.atomic():
                CheckInPlaceStep.objects.create(
                    session_id=session_id, form_key=form_key, screen=place['screen'],
                    key=place.get('key', ''), number=place.get('n'), count=place.get('of'),
                    state=place_state(place), at=now)
        except Exception:
            # A metric: losing one step must never fail the iPad's poll.
            LOGGER.exception('checkin_place_step_failed')


def place_json(session, now=None):
    """What the Mac shows while the form is out, or None (closed, or the
    iPad hasn't said). `heard_ago`: seconds since the iPad last said;
    `idle_for`: seconds since the screen was last touched; `closes_in`:
    seconds before the iPad gives up, while it is asking."""
    if session.status not in OPEN:
        return None
    place = _json_dict(session.place)
    at = _parse_iso(place.get('at'))
    if place.get('screen') not in PLACE_SCREENS or at is None:
        return None
    since = max(0, int(((now or timezone.now()) - at).total_seconds()))
    out = {'screen': place['screen'], 'heard_ago': since}
    if isinstance(place.get('idle'), int):
        out['idle_for'] = place['idle'] + since
    for key in ('n', 'of', 'topic'):
        if place.get(key):
            out[key] = place[key]
    if place.get('asking'):
        out['asking'] = True
        if isinstance(place.get('closes_in'), int):
            out['closes_in'] = max(0, place['closes_in'] - since)
    return out


def paused_place_json(session):
    """Where a paused form stopped: the place the iPad last said, without
    the live parts (2026-12-11)."""
    place = _json_dict(session.place)
    if place.get('screen') not in PLACE_SCREENS:
        return None
    return {key: place[key] for key in ('screen', 'n', 'of', 'topic') if place.get(key)}


def _device_for(request):
    header = request.META.get('HTTP_AUTHORIZATION', '')
    if not header.startswith('Bearer '):
        return None
    token = header[len('Bearer '):].strip()
    if not token:
        return None
    device = CheckInDevice.objects.filter(token_hash=_hash(token), revoked_at__isnull=True).first()
    if device is None:
        return None
    now = timezone.now()
    updates = {}
    if device.last_seen_at is None or now - device.last_seen_at > datetime.timedelta(seconds=60):
        updates['last_seen_at'] = now
    match = _UA_BUILD.search(request.META.get('HTTP_USER_AGENT', ''))
    if match and int(match.group(1)) != device.app_build:
        updates['app_build'] = device.app_build = int(match.group(1))
    if updates:
        CheckInDevice.objects.filter(pk=device.pk).update(**updates)
    return device


def _unpaired():
    return _refuse('device_not_paired', 401)


def _device_session(device, session_id, lock=False):
    qs = CheckInSession.objects.filter(pk=session_id, device=device)
    if lock:
        qs = qs.select_for_update()
    return qs.select_related('patient').first()


@csrf_exempt
def kiosk_pair(request):
    """POST {code, name?} -> {token, device_id, device_name}. The code is
    made on a Mac (staff `devices` / `device_pairing_code`), works once, and
    for 15 minutes."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    code = ''.join(ch for ch in str(_body(request).get('code', '')).upper() if ch.isalnum())
    if len(code) != 8:
        return _refuse('bad_code', 400)
    now = timezone.now()
    with transaction.atomic():
        device = (CheckInDevice.objects.select_for_update()
                  .filter(pairing_code_hash=_hash(code), pairing_expires_at__gt=now).first())
        if device is None:
            _log('checkin_pair_refused')
            return _refuse('bad_code', 400)
        token = secrets.token_urlsafe(32)
        device.token_hash = _hash(token)
        device.pairing_code_hash = ''
        device.pairing_expires_at = None
        device.paired_at = now
        device.last_seen_at = now
        device.revoked_at = None
        device.save()
    _log('checkin_paired', device_id=device.id)
    return JsonResponse({'success': True, 'token': token, 'device_id': device.id, 'device_name': device.name})


@csrf_exempt
def kiosk_current(request):
    """GET [?session=&screen=&key=&n=&of=&idle=&asking=&closes_in=] -> what
    this iPad should show: `session` is null, or the form waiting for it.
    Before the patient proves who they are, the session carries no name, no
    form and no prefill. The query string is where the patient is in the
    form they have open (`_note_place`); without it the answer is the same."""
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    now = timezone.now()
    _note_place(device, request.GET, now)
    session = (CheckInSession.objects.filter(device=device, status__in=OPEN)
               .select_related('patient').order_by('-created_at', '-id').first())
    if session is not None and session.batch:
        # The earliest form still open in the newest hand-off.
        session = (CheckInSession.objects.filter(device=device, batch=session.batch, status__in=OPEN)
                   .select_related('patient').order_by('id').first())
    if session is not None and _expire_if_due(session, now):
        session = None
    payload = {'success': True, 'device_name': device.name, 'session': None}
    if session is not None:
        payload['session'] = _kiosk_session_json(session)
    try:
        asked = int(request.GET.get('session', ''))
    except (TypeError, ValueError):
        asked = None
    if asked and (session is None or session.id != asked) and \
            CheckInSession.objects.filter(pk=asked, device=device, status=PAUSED).exists():
        # The form this iPad had open was paused at the front desk
        # (2026-12-11), so the iPad can say so. Only a form of this iPad.
        payload['paused'] = True
    elif asked and session is not None and session.id == asked and session.status == 'waiting' and \
            request.GET.get('screen') in FORM_SCREENS and _kiosk_data(session).get('pauses'):
        # Paused and resumed between two polls while this iPad kept the form
        # open (2026-12-11 review): it hands back, sends what it has (kept,
        # `_takes_late_save`), and picks the form up again at the date of
        # birth on its next poll.
        payload['session'] = None
        payload['paused'] = True
    return JsonResponse(payload)


def _kiosk_session_json(session):
    profile = _profile(session.patient)
    data = {
        'id': session.id,
        'status': session.status,
        'verify': 'date_of_birth' if _civil_dob(profile) else 'last_name',
        'attempts_left': max(0, VERIFY_ATTEMPTS - session.verify_attempts),
    }
    if session.status == 'verified':
        data.update(_kiosk_open_form(session, profile))
        data['batch'] = _batch_json(session)
    return data


def _batch_json(session):
    """Where this form sits in its hand-off: "Form 2 of 3", and what comes
    next (the between-forms screen)."""
    if not session.batch:
        return {'index': 1, 'count': 1, 'next_title': None, 'next_minutes': None}
    keys = list(CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id)
                .order_by('id').values_list('id', 'form_key'))
    ids = [i for i, _ in keys]
    index = ids.index(session.id)
    nxt = forms.FORMS.get(keys[index + 1][1]) if index + 1 < len(keys) else None
    facts = _kiosk_data(session).get('facts')
    return {'index': index + 1, 'count': len(keys),
            'next_title': (forms.personalize({'title': nxt['title'], 'pages': []}, facts)['title']
                           if facts else nxt['title']) if nxt else None,
            'next_minutes': nxt.get('minutes') if nxt else None}


def _photo_taken_earlier(session, definition):
    """An optional photo is asked once per hand-off (owner 2026-12-01):
    with Check-in and the Medicare form together, patients were asked at
    the start and again midway. A photo already taken for an earlier form
    of the hand-off leaves this form's photo step out. A skipped one
    doesn't: the patient is asked again. A required photo (the Photo form)
    is always asked."""
    photo = definition.get('photo')
    if not photo or photo.get('required') or not session.batch:
        return False
    return (CheckInSession.objects.filter(batch=session.batch, device_id=session.device_id, id__lt=session.id)
            .exclude(photo='').exclude(photo__isnull=True).exists())


def _kiosk_open_form(session, profile):
    kiosk = _kiosk_data(session)
    definition = _definition(session, kiosk)
    if _photo_taken_earlier(session, definition):
        definition = dict(definition, photo=None)
    prefill = {}
    offered = kiosk.get('prefill') or {}
    for field in forms.fields(definition):
        source = field.get('prefill')
        if source == 'phone' and profile and profile.phone_number:
            prefill[field['key']] = forms.normalize_phone(profile.phone_number) or profile.phone_number
        elif source == 'email' and session.patient.email:
            prefill[field['key']] = session.patient.email
        elif source == 'reg' and offered.get(field['key']):
            # What Small Brain holds (from OpenEMR or the last check-in), for
            # the patient to confirm or correct.
            prefill[field['key']] = str(offered[field['key']])
    # Carried answers (2026-12-11): text and choice ones go out as ordinary
    # filled-in answers, which every iPad build shows; every carried answer,
    # typed, with the day it was given, goes out as `carried` for the iPad
    # build that says "Last time you said".
    carried = {key: item for key, item in (kiosk.get('carried') or {}).items() if isinstance(item, dict)}
    for field in forms.fields(definition):
        item = carried.get(field['key'])
        if item and field['type'] in forms.CARRY_AS_PREFILL and field['key'] not in prefill:
            prefill[field['key']] = str(item['value'])
    context = kiosk.get('context') or {}
    version, words = forms.word_list(kiosk)
    return {
        'first_name': session.patient.first_name or '',
        'form': definition,
        'prefill': prefill,
        'carried': carried,
        # Where the form opens (2026-12-11): the question the patient was
        # on, in this form (paused and resumed, or an iPad started again
        # mid-form) or in the one it picks up from. Older iPads ignore it.
        'resume_key': _open_resume_key(session, kiosk),
        'has_photo': bool(session.photo and session.photo.name),
        # Read by the form's show_if rules; never shown to the patient.
        'context': context,
        'meds': kiosk.get('meds') or [],
        'minicog_words': words if context.get('minicog') else [],
        'draft': _json_dict(session.answers),
        'drawings': {k: v.get('ref') for k, v in (kiosk.get('drawings') or {}).items()},
    }


def _verify_miss(given, dob):
    """Which part of a wrong date of birth missed, for the log, never the
    dates themselves (2026-12-01: to see what trips patients up).
    `one_day_off` also turns up charts whose date of birth the retired web
    form saved a day early."""
    if dob is None:
        return {'wrong': ['last_name']}
    if given is None:
        return {'wrong': ['unreadable']}
    wrong = [part for part, a, b in (('month', given.month, dob.month), ('day', given.day, dob.day),
                                     ('year', given.year, dob.year)) if a != b]
    return {'wrong': wrong, 'one_day_off': abs((given - dob).days) == 1}


@csrf_exempt
def kiosk_verify(request, session_id):
    """POST {date_of_birth: "YYYY-MM-DD"} (or {last_name} when the chart has
    no date of birth) -> the open form. Three wrong tries lock it."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    body = _body(request)
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status == 'verified':
            return JsonResponse(dict(success=True, session=_kiosk_session_json(session)))
        if session.status != 'waiting' or _is_queued(session) or _expire_if_due(session):
            return _refuse('not_open', 409, status=session.status)
        profile = _profile(session.patient)
        dob = _civil_dob(profile)
        given = None
        if dob is not None:
            try:
                given = datetime.date.fromisoformat(str(body.get('date_of_birth', '')))
            except ValueError:
                given = None
            matched = given == dob
        else:
            typed = ' '.join(str(body.get('last_name', '')).split()).lower()
            matched = bool(typed) and typed == ' '.join((session.patient.last_name or '').split()).lower()
        near = False
        if not matched and dob is not None and given is not None and given != timezone.localdate() \
                and abs((given - dob).days) == 1 and dob_one_day_off_enabled():
            # One day from the chart's date (owner 2026-12-10). The retired
            # web form saved some birth dates a day early, so these patients
            # typed the right date and were refused. Let in, and staff are
            # told on review to check the chart's date.
            matched = near = True
        if not matched and given is not None and given == timezone.localdate():
            # Today's date (owner 2026-12-01: patients took the screen to be
            # asking for today's date). Never a date of birth here, so it
            # costs no try. Answered as an ordinary miss, which every iPad
            # build shows as "doesn't match"; build 94 catches it before
            # sending.
            _log('checkin_verify_failed', session_id=session.id, attempts=session.verify_attempts,
                 today=True, counted=False)
            return _refuse('no_match', 400, attempts_left=VERIFY_ATTEMPTS - session.verify_attempts)
        if not matched:
            session.verify_attempts += 1
            fields = ['verify_attempts']
            if session.verify_attempts >= VERIFY_ATTEMPTS:
                session.status = 'locked'
                session.closed_at = timezone.now()
                fields += ['status', 'closed_at']
            session.save(update_fields=fields)
            if session.status == 'locked':
                _close_rest(session, 'locked', session.closed_at)
            _log('checkin_verify_failed', session_id=session.id, attempts=session.verify_attempts,
                 **_verify_miss(given, dob))
            if session.status == 'locked':
                return _refuse('locked', 409, status='locked')
            return _refuse('no_match', 400, attempts_left=VERIFY_ATTEMPTS - session.verify_attempts)
        session.status = 'verified'
        session.verified_at = timezone.now()
        fields = ['status', 'verified_at']
        if near:
            kiosk = _kiosk_data(session)
            kiosk['verify_note'] = (
                'Birth date: the patient entered %s and the chart has %s, one day apart. '
                'Ask the patient and correct the chart if it is wrong.'
                % (given.strftime('%-m/%-d/%Y'), dob.strftime('%-m/%-d/%Y')))
            session.kiosk_data = json.dumps(kiosk)
            fields += ['kiosk_data']
        if _refresh_value(session, session.verified_at):
            fields += ['kiosk_data']
        if _refresh_people(session, session.verified_at):
            fields += ['kiosk_data']
        if _refresh_resume(session, session.verified_at):
            fields += ['answers', 'kiosk_data']
        if _refresh_carried(session, session.verified_at):
            fields += ['kiosk_data']
        session.save(update_fields=fields)
    _log('checkin_verified', session_id=session.id, one_day_off=near)
    return JsonResponse(dict(success=True, session=_kiosk_session_json(session)))


@csrf_exempt
def kiosk_photo(request, session_id):
    """POST multipart `file` (a JPEG or HEIC from the iPad camera): the
    patient's photo, kept on the session until staff apply it."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    upload = request.FILES.get('file')
    if upload is None:
        return _refuse('no_file', 400)
    if upload.size > PHOTO_MAX_BYTES:
        return _refuse('too_large', 400)
    jpeg = _clean_photo(upload.read())
    if jpeg is None:
        return _refuse('not_an_image', 400)
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status != 'verified' or _expire_if_due(session):
            return _refuse('not_open', 409, status=session.status)
        old = session.photo.name if session.photo else ''
        session.photo.save('photo.jpg', ContentFile(jpeg), save=False)
        session.save(update_fields=['photo'])
    if old:
        _delete_quietly(old)
    _log('checkin_photo', session_id=session.id, bytes=len(jpeg))
    return JsonResponse({'success': True})


def _clean_photo(raw):
    """JPEG bytes: upright, at most PHOTO_MAX_SIDE px, RGB, no metadata.
    None when `raw` is not an image Pillow can read."""
    from PIL import Image, ImageOps
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except Exception:
        return None
    image = ImageOps.exif_transpose(image)
    image = image.convert('RGB')
    image.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
    out = io.BytesIO()
    image.save(out, format='JPEG', quality=85)
    return out.getvalue()


def _delete_quietly(name):
    from django.core.files.storage import default_storage
    try:
        default_storage.delete(name)
    except Exception:
        LOGGER.exception('check-in photo delete failed (non-fatal)')


@csrf_exempt
def kiosk_submit(request, session_id):
    """POST {client_uuid, answers} -> files the form to the chart. A retry
    with the same client_uuid answers `already: true` and files nothing."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    body = _body(request)
    client_uuid = str(body.get('client_uuid') or '').strip()
    if not client_uuid or len(client_uuid) > 64:
        return _refuse('client_uuid_required', 400)
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status in ('submitted', 'reviewed'):
            if session.submit_client_uuid == client_uuid:
                return JsonResponse({'success': True, 'already': True})
            return _refuse('not_open', 409, status=session.status)
        if session.status != 'verified' or _expire_if_due(session):
            return _refuse('not_open', 409, status=session.status)
        kiosk = _kiosk_data(session)
        definition = _definition(session, kiosk)
        context = kiosk.get('context') or {}
        try:
            answers = forms.clean_answers(definition, body.get('answers', {}), context, kiosk)
        except forms.AnswerError as error:
            return _refuse(error.code, 400, field=error.field)
        drawings = kiosk.get('drawings') or {}
        for field in forms.fields(definition):
            if field['type'] in forms.IMAGE_TYPES and field['key'] in answers and \
                    drawings.get(field['key'], {}).get('ref') != _ref_of(field, answers[field['key']]):
                return _refuse('bad_value', 400, field=field['key'])
        has_photo = bool(session.photo and session.photo.name)
        if definition['photo'] and definition['photo'].get('required') and not has_photo:
            return _refuse('photo_required', 400)
        now = timezone.now()
        session.answers = json.dumps(answers)
        session.status = 'submitted'
        session.submitted_at = now
        session.submit_client_uuid = client_uuid
        # A form with no questions (the photo-only form) files no document:
        # the photo itself is what staff apply.
        if forms.fields(definition):
            session.document = _file_form(session, definition, answers, now)
        saved = ['answers', 'status', 'submitted_at', 'submit_client_uuid', 'document']
        if _note_events(kiosk, definition, body.get('events')):
            session.kiosk_data = json.dumps(kiosk)
            saved.append('kiosk_data')
        session.save(update_fields=saved)
        _write_results(session, definition, answers, context, now)
        _record_screening_history(session, answers, now)
        _file_value(session, definition, answers, now)
        if definition.get('registration'):
            _record_registration(session, definition, answers, now)
        elif definition.get('visit_pages') and (context or {}).get('registration') is True:
            # Check-in's own insurance, ID and address pages (2026-12-05).
            _record_registration(session, definition, answers, now, visit=True)
        opened = _open_next(session, now)
        touch_patient_stamp(session.patient_id)
    _log('checkin_submitted', session_id=session.id, form=session.form_key, next_session=opened,
         answered=len(answers), photo=has_photo, document_id=session.document_id,
         urgent=bool(forms.urgent(definition, answers)))
    return JsonResponse({'success': True, 'already': False})


def _file_form(session, definition, answers, now, unfinished=None):
    """The completed form as a PDF on the chart. Its text is stored as the
    document's text, so chart search finds it without anyone reading it.

    `unfinished` ({answered, shown, why, filed_by}) files a stopped form's
    answers so far (2026-12-04): its name and first lines say plainly that
    it is unfinished, and only the answered questions are shown."""
    patient = session.patient
    profile = _profile(patient)
    local = timezone.localtime(now)
    title = '%s form' % definition['title']
    name = '%s %s' % (title, local.strftime('%-m/%-d/%Y'))
    if unfinished:
        name += ' (unfinished: %d of %d questions)' % (unfinished['answered'], unfinished['shown'])

    header = [
        'Patient: %s' % _display(patient),
    ]
    dob = _civil_dob(profile)
    if dob:
        header.append('Date of birth: %s' % dob.strftime('%-m/%-d/%Y'))
    header.append('Filled in by the patient on the check-in iPad "%s"' % (session.device.name if session.device_id else ''))
    if unfinished:
        stopped = timezone.localtime(session.closed_at or now)
        header.append('NOT FINISHED: %s, %s. Only the %d answered questions of the %d shown are below.' % (
            unfinished['why'], stopped.strftime('%-m/%-d/%Y %-I:%M %p'), unfinished['answered'],
            unfinished['shown']))
        header.append('Filed as unfinished by %s, %s' % (_display(unfinished['filed_by']),
                                                          local.strftime('%-m/%-d/%Y %-I:%M %p')))
    else:
        header.append('Submitted %s' % local.strftime('%-m/%-d/%Y %-I:%M %p'))
    header.append('Sent by %s' % _display(session.sent_by))
    if session.photo and session.photo.name:
        header.append('A photo was taken (it reaches the chart only when staff apply it).')
    kiosk = _kiosk_data(session)
    context = kiosk.get('context') or {}
    items = forms.answered_items(definition, answers, context, kiosk)
    lines = [(q, a) for _, q, a in items]
    flagged = forms.flags(definition, answers, context, kiosk)
    urgent = forms.urgent(definition, answers, context)
    scored = forms.scores(definition, answers, context)
    respondent = _respondent(definition, answers)
    if respondent != 'patient':
        header.append('Answered by %s (%s), not the patient' % (
            answers.get('respondent_name') or 'someone else', answers.get(definition['respondent_key'])))

    doc = simple_pdf.Document()
    free = 0
    if session.photo and session.photo.name:
        free = _place_photo(doc, session)
    width = simple_pdf.PAGE_W - 2 * simple_pdf.MARGIN - free
    doc.text(title, size=18, bold=True, gap_after=10, width=width)
    for line in header:
        doc.text(line, size=10, gap_after=2, width=width)
    doc.below_image()
    doc.space(10)
    if urgent:
        doc.text('URGENT — act before the patient leaves', size=12, bold=True, gap_after=2)
        for item in urgent:
            doc.text('- %s' % item, size=11, gap_after=2, indent=12)
        doc.space(10)
    if scored:
        doc.text('Scores', size=12, bold=True, gap_after=2)
        for score in scored:
            doc.text('- %s: %d (%s)' % (score['name'], score['total'], score['band']), size=11,
                     gap_after=2, indent=12)
        doc.space(10)
    if unfinished and definition.get('scoring') and len(scored) < len(definition['scoring']):
        # `forms.scores` never totals a partly answered questionnaire.
        doc.text('A questionnaire not answered in full has no score.', size=10, gap_after=8)
    if flagged:
        doc.text('For the care team to follow up', size=12, bold=True, gap_after=2)
        for item in flagged:
            doc.text('- %s' % item, size=11, gap_after=2, indent=12)
        doc.space(10)
    drawings = kiosk.get('drawings') or {}
    shown = []
    for field, question, answer in items:
        doc.text(question, size=11, bold=True, gap_after=2)
        if field['type'] == 'consent':
            # The words the patient agreed to, as they read them.
            for block in (field.get('summary'), field.get('document_text') if field.get('print_text', True)
                          else None):
                for part in (block or '').split('\n'):
                    if part.strip():
                        doc.text(part, size=9, gap_after=2, indent=12)
            if field.get('document_text') and not field.get('print_text', True):
                doc.text('(The full text the patient was offered is kept with this record.)', size=9,
                         gap_after=2, indent=12)
            shown.append(field)
        drawing = drawings.get(field['key']) if field['type'] in ('drawing', 'signature') else None
        if drawing and field['key'] in answers and _place_drawing(doc, drawing):
            continue
        for part in answer.split('\n'):
            doc.text(part, size=11, gap_after=2, indent=12)
        doc.space(8)
    if shown:
        doc.text('Text shown, SHA-256: %s' % registration.text_hash(definition, answers), size=8, gap_after=2)
    if not lines:
        doc.text('(This form has no questions.)', size=11)

    text = '\n'.join([title] + header
                      + (['URGENT — act before the patient leaves'] + urgent if urgent else [])
                      + (['Scores'] + ['%s: %d (%s)' % (x['name'], x['total'], x['band']) for x in scored]
                         if scored else [])
                      + (['For the care team to follow up'] + flagged if flagged else [])
                      + ['%s\n%s' % (q, a) for q, a in lines])
    document = Document(
        document_name=name,
        author=session.sent_by or patient,
        patient=patient,
        client_uuid=uuid.uuid5(uuid.NAMESPACE_URL, ('smallbrain-check-in-unfinished/%d' if unfinished
                                                    else 'smallbrain-check-in/%d') % session.id),
        original_file_name='%s.pdf' % name.replace('/', '-'),
        extracted_text=storable_text(text),
        extracted_text_at=now,
    )
    pdf = doc.render()
    document.file_size = len(pdf)
    document.document.save('check-in.pdf', ContentFile(pdf), save=False)
    document.save()
    if unfinished:
        add_problem_activity(None, unfinished['filed_by'],
                             'Added document: %s (filled in by the patient on the check-in iPad, not finished)'
                             % name)
    else:
        add_problem_activity(None, session.sent_by or patient,
                             'Added document: %s (filled in by the patient on the check-in iPad)' % name)
    return document


def _place_drawing(doc, drawing):
    from django.core.files.storage import default_storage
    from PIL import Image
    try:
        with default_storage.open(drawing['image'], 'rb') as handle:
            jpeg = handle.read()
        width, height = Image.open(io.BytesIO(jpeg)).size
    except Exception:
        LOGGER.exception('check-in drawing unreadable while filing (non-fatal)')
        return False
    doc.image(jpeg, width, height, box=220, indent=12)
    return True


def _write_results(session, definition, answers, context, now):
    respondent = _respondent(definition, answers)
    rows = [CheckInResult(session=session, patient_id=session.patient_id, key=r['key'],
                          code_system=r['system'], code=r['code'], value=r['value'],
                          value_system=r['value_system'], value_code=r['value_code'], unit=r['unit'],
                          effective_at=now, respondent=respondent)
            for r in forms.results(definition, answers, context)]
    CheckInResult.objects.bulk_create(rows)
    return len(rows)


def _record_screening_history(session, answers, now):
    """Past screening tests the patient reported on a Yearly physical or
    Medicare wellness form become patient-reported screening events
    (emr.screening_check_in; nothing while SCREENING_ENABLED is off).
    Best-effort, in its own savepoint: a failure here never costs the
    patient the form they just submitted. The answers stay on the session,
    and `screening_from_check_ins` can record them later."""
    try:
        with transaction.atomic():
            screening_check_in.record(session, answers, now)
    except Exception:
        LOGGER.exception('screening history from check-in session %s failed (non-fatal)', session.id)


def _record_registration(session, definition, answers, now, visit=False):
    """Address, insurance, consents and the lists a registration form
    carries (emr.registration). In its own savepoint: a failure never costs
    the patient the form, which is filed either way, and staff see a note
    on review saying what to check. Care is never blocked on paperwork."""
    # The label first, on its own: a registration paper never reaches ⌃O,
    # whatever happens below.
    # (Check-in's own visit pages are not a registration paper: no label.)
    if not visit:
        registration.label_document(session.document)
    try:
        with transaction.atomic():
            notes = (registration.record_visit if visit else registration.record)(
                session, definition, answers, now)
    except Exception:
        LOGGER.exception('registration from check-in session %s failed (non-fatal)', session.id)
        notes = ['Registration details could not be saved: check the filed form and enter them by hand']
    if notes:
        kiosk = _kiosk_data(session)
        kiosk['registration_notes'] = notes
        session.kiosk_data = json.dumps(kiosk)
        session.save(update_fields=['kiosk_data'])


def _open_next(session, now):
    """The next form of the hand-off opens at once: the patient already
    proved who they are. Its time starts now."""
    if not session.batch:
        return None
    nxt = (CheckInSession.objects.select_for_update()
           .filter(batch=session.batch, device_id=session.device_id, id__gt=session.id, status='waiting')
           .order_by('id').first())
    if nxt is None:
        return None
    nxt.status = 'verified'
    nxt.verified_at = now
    fields = ['status', 'verified_at']
    if _refresh_value(nxt, now):
        fields += ['kiosk_data']
    if _refresh_people(nxt, now):
        fields += ['kiosk_data']
    if _refresh_resume(nxt, now):
        fields += ['answers', 'kiosk_data']
    if _refresh_carried(nxt, now):
        fields += ['kiosk_data']
    nxt.save(update_fields=fields)
    return nxt.id


@csrf_exempt
def kiosk_draft(request, session_id):
    """POST {answers} -> the answers so far, kept while the form is open, so
    a patient called in mid-form carries on where they stopped. Counts as
    activity for the form's time limit. Required questions aren't checked,
    and an answer that fails its check is dropped rather than refusing the
    save (`dropped`). A form closed in the last two minutes still takes this
    iPad's last save (`_takes_late_save`; `closed: true`)."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    body = _body(request)
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        now = timezone.now()
        if session.status == 'verified':
            _expire_if_due(session, now)       # just ran out of time: a late save below
        late = session.status != 'verified'
        if late and not _takes_late_save(session, now):
            return _refuse('not_open', 409, status=session.status)
        kiosk = _kiosk_data(session)
        definition = _definition(session, kiosk)
        try:
            answers, dropped = _draft_answers(definition, body.get('answers', {}), kiosk)
        except forms.AnswerError as error:
            return _refuse(error.code, 400, field=error.field)
        if late and not answers:
            # A closed form never loses what it holds to an empty save.
            return JsonResponse({'success': True, 'saved': 0, 'closed': True, 'dropped': dropped})
        session.answers = json.dumps(answers)
        fields = ['answers']
        events = _note_events(kiosk, definition, body.get('events'))
        if not late:
            kiosk['draft_at'] = now.isoformat()
        if not late or events:
            session.kiosk_data = json.dumps(kiosk)
            fields.append('kiosk_data')
        session.save(update_fields=fields)
    if late:
        _log('checkin_late_save', session_id=session.id, status=session.status, answers=len(answers),
             dropped=len(dropped))
    return JsonResponse({'success': True, 'saved': len(answers), 'closed': late, 'dropped': dropped})


# The iPad's event list (2026-12-11, form metrics step 2): what happened on
# screen, never an answer. Each {t: seconds since the form opened, e: what,
# k: a question key the form itself has}. Kept with the form, the newest
# EVENTS_KEPT, and counted by `report_check_in_times`.
EVENT_KINDS = ('shown', 'back', 'edit', 'problem', 'part', 'still_there', 'camera_retry', 'card_read',
               'more_choices', 'scrolled', 'read_aloud')
EVENTS_KEPT = 600


def _note_events(kiosk, definition, raw):
    """Adds what the iPad sent to `kiosk['events']`; True when anything was
    added. Anything that isn't a known event is left out, quietly."""
    if not isinstance(raw, list) or not raw:
        return False
    keys = {field['key'] for field in forms.fields(definition)} if definition else set()
    kept = kiosk.get('events') if isinstance(kiosk.get('events'), list) else []
    added = 0
    for item in raw[:200]:
        if not isinstance(item, dict) or item.get('e') not in EVENT_KINDS:
            continue
        seconds = item.get('t')
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds <= 86400:
            continue
        event = {'t': int(seconds), 'e': item['e']}
        if isinstance(item.get('k'), str) and item['k'] in keys:
            event['k'] = item['k']
        kept.append(event)
        added += 1
    if added:
        kiosk['events'] = kept[-EVENTS_KEPT:]
    return bool(added)


def _clean_drawing(raw):
    """JPEG bytes of a drawing, on white (a transparent PNG would turn
    black), at most PHOTO_MAX_SIDE px. None when not an image."""
    from PIL import Image, ImageOps
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
        image = ImageOps.exif_transpose(image)
    except Exception:
        return None
    if image.mode in ('RGBA', 'LA', 'P'):
        image = image.convert('RGBA')
        white = Image.new('RGB', image.size, (255, 255, 255))
        white.paste(image, mask=image.split()[3])
        image = white
    else:
        image = image.convert('RGB')
    image.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
    out = io.BytesIO()
    image.save(out, format='JPEG', quality=90)
    return out.getvalue()


@csrf_exempt
def kiosk_drawing(request, session_id, field_key):
    """POST multipart `image` (PNG or JPEG), optional `strokes` (JSON: the
    strokes with their times), `duration_ms`, `pause_count` -> {ref}. The
    iPad puts `ref` in the answers; a later upload replaces the earlier."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    upload = request.FILES.get('image')
    if upload is None:
        return _refuse('no_file', 400)
    if upload.size > DRAWING_MAX_BYTES:
        return _refuse('too_large', 400)
    jpeg = _clean_drawing(upload.read())
    if jpeg is None:
        return _refuse('not_an_image', 400)
    strokes_raw = request.FILES['strokes'].read() if 'strokes' in request.FILES else \
        request.POST.get('strokes', '').encode('utf-8')
    if len(strokes_raw) > STROKES_MAX_BYTES:
        return _refuse('too_large', 400)
    try:
        strokes = json.loads(strokes_raw) if strokes_raw else None
    except ValueError:
        return _refuse('bad_strokes', 400)

    def _count(name):
        try:
            return max(0, int(request.POST.get(name, 0)))
        except (TypeError, ValueError):
            return 0

    from django.core.files.storage import default_storage
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status != 'verified' or _expire_if_due(session):
            return _refuse('not_open', 409, status=session.status)
        definition = forms.form(session.form_key)
        if not any(f['key'] == field_key and f['type'] in forms.IMAGE_TYPES for f in forms.fields(definition)):
            return _refuse('unknown_field', 400, field=field_key)
        kiosk = _kiosk_data(session)
        drawings = kiosk.setdefault('drawings', {})
        old = drawings.get(field_key) or {}
        stem = 'check_in_drawings/%s' % uuid.uuid4().hex
        image_name = default_storage.save(stem + '.jpg', ContentFile(jpeg))
        strokes_name = default_storage.save(stem + '.json', ContentFile(json.dumps(strokes).encode('utf-8'))) \
            if strokes is not None else ''
        ref = secrets.token_urlsafe(12)
        drawings[field_key] = {'ref': ref, 'image': image_name, 'strokes': strokes_name,
                               'duration_ms': _count('duration_ms'), 'pause_count': _count('pause_count'),
                               'uploaded_at': timezone.now().isoformat()}
        session.kiosk_data = json.dumps(kiosk)
        session.save(update_fields=['kiosk_data'])
    for name in (old.get('image'), old.get('strokes')):
        if name:
            _delete_quietly(name)
    _log('checkin_drawing', session_id=session.id, field=field_key, bytes=len(jpeg))
    return JsonResponse({'success': True, 'ref': ref})


def _place_photo(doc, session):
    from PIL import Image
    try:
        with session.photo.open('rb') as handle:
            jpeg = handle.read()
        width, height = Image.open(io.BytesIO(jpeg)).size
    except Exception:
        LOGGER.exception('check-in photo unreadable while filing (non-fatal)')
        return 0
    return doc.image_top_right(jpeg, width, height)


@csrf_exempt
def kiosk_abandon(request, session_id):
    """POST [{answers}] -> the patient walked away mid-form (the iPad's idle
    timer). Nothing was filed; the Mac can send the form again or file what
    was answered. `answers` (2026-12-04): what was on screen and not saved
    yet, kept with the form (an older iPad sends none)."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    raw = _body(request).get('answers')
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        now = timezone.now()
        kept = None
        if raw and (session.status == 'verified' or _takes_late_save(session, now)):
            kiosk = _kiosk_data(session)
            try:
                kept, _ = _draft_answers(_definition(session, kiosk), raw, kiosk)
            except forms.AnswerError:
                kept = None
        fields = ['answers'] if kept else []
        if kept:
            session.answers = json.dumps(kept)
        if session.status in OPEN:
            session.status = 'abandoned'
            session.closed_at = now
            fields += ['status', 'closed_at']
        if fields:
            session.save(update_fields=fields)
        if 'status' in fields:
            rest = _close_rest(session, 'abandoned', session.closed_at)
            _log('checkin_abandoned', session_id=session.id, also=rest, answers=len(kept or {}))
    return JsonResponse({'success': True, 'status': session.status})


@csrf_exempt
def kiosk_pause(request, session_id):
    """POST {answers?, events?, reason?} -> the form and the rest of its
    hand-off are paused (2026-12-11): someone pressed Pause on the iPad
    (`reason` "ipad"), or the patient walked away ("walked_away"; an iPad
    build from 2026-12-11, older ones call `abandon`, which ends the form).
    What was on screen is kept. The iPad is free at once; staff resume the
    hand-off from the Mac, or the iPad that paused it does (`kiosk_resume`)."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    body = _body(request)
    reason = 'walked_away' if body.get('reason') == 'walked_away' else 'ipad'
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        now = timezone.now()
        if session.status == PAUSED:
            return JsonResponse({'success': True, 'status': PAUSED, 'already': True})
        # Only a form the patient opened: pausing one still waiting for the
        # date of birth, then resuming it, would start the three tries again
        # (2026-12-11 review).
        if session.status != 'verified' or _expire_if_due(session, now):
            return _refuse('not_open', 409, status=session.status)
        kept = None
        if session.status == 'verified':
            kiosk = _kiosk_data(session)
            definition = _definition(session, kiosk)
            fields = []
            if body.get('answers'):
                try:
                    kept, _ = _draft_answers(definition, body['answers'], kiosk)
                except forms.AnswerError:
                    kept = None
                if kept:
                    session.answers = json.dumps(kept)
                    fields.append('answers')
            if _note_events(kiosk, definition, body.get('events')):
                session.kiosk_data = json.dumps(kiosk)
                fields.append('kiosk_data')
            if fields:
                session.save(update_fields=fields)
        ids = _pause_hand_off(session, reason, now)
    _log('checkin_paused', session_id=session.id, by=reason, ids=ids, answers=len(kept or {}))
    return JsonResponse({'success': True, 'status': PAUSED})


@csrf_exempt
def kiosk_resume(request, session_id):
    """POST -> a hand-off this iPad paused with its Pause button opens again
    here, waiting for the date of birth (2026-12-11). Refused while this
    iPad has another form open (`busy`), and for a hand-off paused another
    way (`not_paused_here`): staff resume those from the Mac."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    device = _device_for(request)
    if device is None:
        return _unpaired()
    if not enabled():
        return _disabled()
    with transaction.atomic():
        session = _device_session(device, session_id, lock=True)
        if session is None:
            return _not_found()
        now = timezone.now()
        if session.status != PAUSED or _expire_if_due(session, now):
            return _refuse('not_paused', 409, status=session.status)
        if (_kiosk_data(session).get('paused') or {}).get('by') != 'ipad':
            return _refuse('not_paused_here', 409)
        if CheckInSession.objects.filter(device=device, status__in=OPEN).exists():
            return _refuse('busy', 409)
        resumed, _ = _resume_hand_off(session, device, now)
    _log('checkin_unpaused', session_id=session.id, by='ipad', device_id=device.id, ids=resumed)
    return JsonResponse({'success': True, 'status': 'waiting'})


# ---------------------------------------------------------------------------
# Staff routes (session auth)
# ---------------------------------------------------------------------------

def _new_pairing_code(device):
    code = ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
    device.pairing_code_hash = _hash(code)
    device.pairing_expires_at = timezone.now() + datetime.timedelta(minutes=PAIRING_MINUTES)
    return code


@csrf_exempt
@login_required
def mobile_check_in_form_questions(request):
    """GET -> {enabled, forms}: every check-in form's questions in words, for
    the Mac's Help window (2026-12-05; `emr.check_in_form_help`). Read from
    the forms on every call, so the Help changes the moment a form does, with
    no app build. Switched-off forms are listed too, marked `offered: false`.
    Staff only. No patient data: what a chart would fill in ("{first_name}",
    the insurance on file) is shown as a stand-in; the practice's own
    details come from PRACTICE_INFO, as on the iPad."""
    if not _is_staff(request.user):
        return _not_found()
    if request.method != 'GET':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return JsonResponse({'success': True, 'enabled': False, 'forms': []})
    return JsonResponse({'success': True, 'enabled': True,
                         'forms': form_help.describe_all(registration.practice_facts(), _offered)})


@csrf_exempt
@login_required
def mobile_check_in_devices(request):
    """GET -> {enabled, devices, forms}. POST {name} -> a new device and its
    pairing code (shown once; type it on the iPad within 15 minutes)."""
    if not _is_staff(request.user):
        return _not_found()
    if request.method == 'GET':
        if not enabled():
            return JsonResponse({'success': True, 'enabled': False, 'devices': [], 'forms': []})
        now = timezone.now()
        devices = CheckInDevice.objects.filter(revoked_at__isnull=True).order_by('name', 'id')
        return JsonResponse({'success': True, 'enabled': True,
                             'devices': [device_json(d, now) for d in devices],
                             'forms': [f for f in forms.summaries() if _offered(f['key'])],
                             'max_forms_per_send': MAX_FORMS_PER_SEND,
                             'multi_form_min_app_build': MULTI_FORM_MIN_APP_BUILD,
                             'follow_up_topics': list(FOLLOW_UP_TOPICS),
                             'follow_up_choices': list(FOLLOW_UP_CHOICES)})
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    name = ' '.join(str(_body(request).get('name', '')).split())[:80]
    if not name:
        return _refuse('name_required', 400)
    device = CheckInDevice(name=name, created_by=request.user)
    code = _new_pairing_code(device)
    device.save()
    _log('checkin_device_added', device_id=device.id, actor_id=request.user.id)
    return JsonResponse({'success': True, 'device': device_json(device), 'pairing_code': code})


@csrf_exempt
@login_required
def mobile_check_in_device_pairing_code(request, device_id):
    """POST -> a new pairing code for an iPad (a replaced iPad, or one whose
    app was deleted). The old token stops working at once."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not _is_staff(request.user):
        return _not_found()
    if not enabled():
        return _disabled()
    device = CheckInDevice.objects.filter(pk=device_id, revoked_at__isnull=True).first()
    if device is None:
        return _not_found()
    code = _new_pairing_code(device)
    device.token_hash = ''
    device.paired_at = None
    device.save()
    _log('checkin_device_repair', device_id=device.id, actor_id=request.user.id)
    return JsonResponse({'success': True, 'device': device_json(device), 'pairing_code': code})


@csrf_exempt
@login_required
def mobile_check_in_device_remove(request, device_id):
    """POST -> the iPad can do nothing more (lost, retired). Its open form
    is cancelled."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not _is_staff(request.user):
        return _not_found()
    device = CheckInDevice.objects.filter(pk=device_id, revoked_at__isnull=True).first()
    if device is None:
        return _not_found()
    now = timezone.now()
    with transaction.atomic():
        device.revoked_at = now
        device.token_hash = ''
        device.pairing_code_hash = ''
        device.pairing_expires_at = None
        device.save()
        CheckInSession.objects.filter(device=device, status__in=OPEN).update(status='cancelled', closed_at=now)
    _log('checkin_device_removed', device_id=device.id, actor_id=request.user.id)
    return JsonResponse({'success': True})


def _clean_meds(raw):
    """The patient's medicine list as the Mac read it from OpenEMR, kept as
    shown: [{id, name, dose, directions}]. None when it isn't one."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 100:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        med_id = str(item.get('id') or '').strip()[:40]
        name = str(item.get('name') or '').strip()[:200]
        if not med_id or not name:
            return None
        out.append({'id': med_id, 'name': name, 'dose': str(item.get('dose') or '').strip()[:100],
                    'directions': str(item.get('directions') or '').strip()[:300]})
    if len({m['id'] for m in out}) != len(out):
        return None
    return out


def _age(profile, today):
    dob = _civil_dob(profile)
    if dob is None:
        return None
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _next_word_list(patient):
    """A different Mini-Cog list from the patient's last one (the form says
    to use an alternative list for repeat testing)."""
    for text in (CheckInSession.objects.filter(patient=patient, form_key='awv')
                 .order_by('-created_at').values_list('kiosk_data', flat=True)[:5]):
        last = _json_dict(text).get('minicog_list')
        if last in forms.MINICOG_WORD_LISTS:
            return last % len(forms.MINICOG_WORD_LISTS) + 1
    return 1


def _sessions_reply(sessions, already):
    rows = [session_json(x) for x in sessions]
    return JsonResponse({'success': True, 'already': already, 'session': rows[0], 'sessions': rows})


def _checkin_filed_today(patient, now):
    """A Check-in this patient finished today, the clinic's day."""
    start = timezone.make_aware(datetime.datetime.combine(timezone.localdate(now), datetime.time.min))
    return CheckInSession.objects.filter(patient=patient, form_key='checkin', status__in=('submitted', 'reviewed'),
                                         submitted_at__gte=start).exists()


# Keep `@csrf_exempt` directly on the route: the app sends no CSRF token.
# A helper added between the two on 2026-12-08 took the exemption, and every
# send answered 403 until the next deploy (`test_every_api_route_skips_the_csrf_check`).
@csrf_exempt
@login_required
def mobile_check_in_send(request, patient_id):
    """POST {device_id, form_keys: [..] (or form_key), client_uuid,
    medicare?, first_awv?, meds?} -> the sessions, in the order they open.
    Cancels whatever was waiting or open on that iPad.

    Who a form is for is checked here too (2026-11-30), so an older Mac that
    lists every form can't break the rule: a form for Medicare patients and
    one for patients without Medicare never go together (`form_conflict`), a
    form for patients without Medicare isn't sent with `medicare: true`
    (`form_not_for_medicare`), and a form with `min_age` isn't sent for a
    younger patient (`form_not_for_age`; a chart with no date of birth is
    let through, as the Mac can't tell either)."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not (_is_staff(request.user) and api._assert_patient_access(request.user, patient_id)):
        return _not_found()
    if not enabled():
        return _disabled()
    body = _body(request)
    client_uuid = str(body.get('client_uuid') or '').strip()
    if not client_uuid or len(client_uuid) > 64:
        return _refuse('client_uuid_required', 400)
    existing = list(CheckInSession.objects.filter(batch=client_uuid)
                    .select_related('patient', 'device', 'sent_by').order_by('id')) or \
        list(CheckInSession.objects.filter(client_uuid=client_uuid).select_related('patient', 'device', 'sent_by'))
    if existing:
        if existing[0].patient_id != int(patient_id):
            return _refuse('client_uuid_reused', 409)
        return _sessions_reply(existing, True)

    keys = body.get('form_keys')
    if keys is None:
        keys = [body.get('form_key')]
    if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
        return _refuse('unknown_form', 400)
    if len(keys) > MAX_FORMS_PER_SEND:
        return _refuse('too_many_forms', 400, most=MAX_FORMS_PER_SEND)
    if len(set(keys)) != len(keys):
        return _refuse('repeated_form', 400)
    if not all(_offered(k) for k in keys):
        return _refuse('unknown_form', 400)
    keys.sort(key=forms.FORM_ORDER.index)
    definitions = [forms.form(k) for k in keys]
    for definition in definitions:
        for included in definition.get('includes', []):
            if included in keys:
                return _refuse('form_included', 400, form=definition['key'], included=included)
    for_medicare = [d['key'] for d in definitions if d.get('medicare_only')]
    not_for_medicare = [d['key'] for d in definitions if d.get('non_medicare_only')]
    if for_medicare and not_for_medicare:
        return _refuse('form_conflict', 400, form=not_for_medicare[0], other=for_medicare[0])
    if not_for_medicare and body.get('medicare') is True:
        return _refuse('form_not_for_medicare', 400, form=not_for_medicare[0])
    meds = _clean_meds(body.get('meds'))
    if meds is None:
        return _refuse('bad_meds', 400)
    try:
        device_id = int(body.get('device_id'))
    except (TypeError, ValueError):
        return _refuse('device_required', 400)
    patient = User.objects.filter(pk=patient_id).select_related('profile').first()
    if patient is None:
        return _not_found()
    profile = _profile(patient)
    now = timezone.now()
    age = _age(profile, timezone.localdate(now))
    for definition in definitions:
        if definition.get('min_age') and age is not None and age < definition['min_age']:
            return _refuse('form_not_for_age', 400, form=definition['key'], min_age=definition['min_age'])
        if definition.get('max_age') is not None and age is not None and age > definition['max_age']:
            return _refuse('form_not_for_age', 400, form=definition['key'], max_age=definition['max_age'])
        if definition.get('minor_only') and age is not None and age >= 18:
            return _refuse('form_not_for_age', 400, form=definition['key'], max_age=17)
        if definition.get('adult_only') and age is not None and age < 18:
            return _refuse('form_not_for_age', 400, form=definition['key'], min_age=18)
    recipient = None
    if any(d.get('needs_recipient') for d in definitions):
        # A records release names where the records go (from the fax
        # directory, or typed by staff); the patient sees it on the form.
        raw = body.get('release_recipient') if isinstance(body.get('release_recipient'), dict) else {}
        entry = None
        if raw.get('fax_recipient_id'):
            try:
                entry = FaxRecipient.objects.filter(pk=int(raw['fax_recipient_id']), is_active=True).first()
            except (TypeError, ValueError):
                entry = None
        name = (entry.name if entry else str(raw.get('name') or '')).strip()[:255]
        detail = str(raw.get('detail') or '').strip()[:300]
        if entry and not detail:
            detail = 'Fax %s' % api._display_fax_number(entry.fax_number)
        if not name:
            return _refuse('recipient_required', 400)
        recipient = (name, detail, entry.id if entry else None)
    context = {
        'age': age,
        'sex': (profile.sex if profile else '') or '',
        'medicare': body.get('medicare') is True,
        'first_awv': body.get('first_awv') is True,
        # Past and family history are asked on a first Yearly physical: none
        # filled in before (open question 1 of the plan, its default).
        'first_physical': not CheckInSession.objects.filter(
            patient=patient, form_key='physical', status__in=('submitted', 'reviewed')).exists(),
        'has_meds_list': bool(meds),
        'minicog': minicog_enabled(),
        # The diabetic eye exam questions: a chart with active diabetes,
        # while the eye exam is switched on (SBR1 PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md).
        'diabetes': screening_check_in.asks_about_eyes(patient.id),
        # "Where was it done?" after a reported screening test.
        'ask_where': screening_check_in.asks_where(),
        # Check-in asks the hospital and medicine questions at every visit:
        # the wellness forms skip them when it goes along or was filled in
        # today (owner 2026-12-08). Only while registration is on, because
        # Check-in asks about hospital stays only then: a question may be
        # asked twice, never by neither form.
        'checkin_today': registration.enabled() and (
            'checkin' in keys or _checkin_filed_today(patient, now)),
    }
    value_context, value_line = _value_context(patient, age, timezone.localdate(now))
    context.update(value_context)
    facts, prefill = None, {}
    if any(d.get('registration') for d in definitions) or (
            registration.enabled() and any(d.get('visit_pages') for d in definitions)):
        facts, extra, prefill = registration.send_extras(patient, profile, keys, now, recipient)
        context.update(extra)
    # What is on file about code status, in plain words, for the wellness
    # forms to ask about (2026-12-15). `status_note` remembers what was shown.
    status_note = None
    if any(d['key'] in ('awv', 'physical') for d in definitions):
        status_context, status_facts, status_note = code_status.form_facts(patient.id)
        context.update(status_context)
        if status_facts:
            facts = dict(facts or {}, **status_facts)
    if value_line and value_context['value_page']:
        # Shown back on Check-in's first page for a one-tap "still true?".
        facts = dict(facts or {}, value_line=value_line)
    needed = max([d.get('min_app_build') or 0 for d in definitions]
                 + [d.get('visit_min_app_build') or 0 for d in definitions if context.get('registration') is True]
                 + ([MULTI_FORM_MIN_APP_BUILD] if len(keys) > 1 else []))
    try:
        with transaction.atomic():
            device = CheckInDevice.objects.select_for_update().filter(pk=device_id, revoked_at__isnull=True).first()
            if device is None:
                return _refuse('unknown_device', 400)
            if not device.token_hash:
                return _refuse('device_not_paired', 409)
            if needed and (device.app_build or 0) < needed:
                return _refuse('update_ipad', 409, min_app_build=needed, app_build=device.app_build)
            # Whatever was open on this iPad closes. Each remembers why
            # (2026-12-04): its patient's chart says so, and the iPad's last
            # save still reaches it (`_takes_late_save`).
            replaced = []
            for row in CheckInSession.objects.select_for_update().filter(device=device, status__in=OPEN):
                kiosk_row = _kiosk_data(row)
                kiosk_row['closed_by'] = 'resent' if row.patient_id == patient.id else 'replaced'
                row.status, row.closed_at, row.kiosk_data = 'cancelled', now, json.dumps(kiosk_row)
                row.save(update_fields=['status', 'closed_at', 'kiosk_data'])
                replaced.append(row.id)
            # A hand-off this patient paused ends too (2026-12-11): new forms
            # take its place, and Send Again's rule carries its answers.
            for row in CheckInSession.objects.select_for_update().filter(patient=patient, status=PAUSED):
                kiosk_row = _kiosk_data(row)
                kiosk_row['closed_by'] = 'resent'
                row.status, row.closed_at, row.kiosk_data = 'cancelled', now, json.dumps(kiosk_row)
                row.save(update_fields=['status', 'closed_at', 'kiosk_data'])
                replaced.append(row.id)
            sessions = []
            resumed = []
            for definition in definitions:
                kinds = {f['type'] for f in forms.fields(definition)}
                kiosk = {'context': context}
                if status_note is not None and definition['key'] in ('awv', 'physical'):
                    kiosk['code_status'] = status_note
                if facts:
                    kiosk['facts'] = facts
                    definition = forms.personalize(definition, facts)
                if definition.get('registration') or definition.get('visit_pages'):
                    kiosk['prefill'] = prefill
                if definition.get('needs_recipient'):
                    kiosk['release_recipient'] = {'name': recipient[0], 'detail': recipient[1],
                                                  'fax_recipient_id': recipient[2]}
                if 'med_review' in kinds:
                    kiosk['meds'] = meds
                if 'word_recall' in kinds:
                    kiosk['minicog_list'] = _next_word_list(patient)
                # After `replaced` is closed, so a form still open on this
                # iPad for the same patient is picked up too.
                source, answers = _stopped_answers(patient, definition, kiosk, now)
                if source is not None:
                    kiosk['resumed'] = _resumed(source, answers, definition)
                sessions.append(CheckInSession.objects.create(
                    device=device, patient=patient, sent_by=request.user,
                    form_key=definition['key'], form_version=definition['version'],
                    client_uuid=client_uuid if len(keys) == 1 else str(
                        uuid.uuid5(uuid.NAMESPACE_URL, 'smallbrain-checkin/%s/%s' % (client_uuid, definition['key']))),
                    batch=client_uuid, kiosk_data=json.dumps(kiosk), answers=json.dumps(answers)))
                if source is not None:
                    resumed.append((sessions[-1].id, source.id, len(answers)))
    except IntegrityError:
        existing = list(CheckInSession.objects.filter(batch=client_uuid).order_by('id'))
        if not existing:
            raise
        return _sessions_reply(existing, True)
    _log('checkin_sent', session_ids=[x.id for x in sessions], device_id=device.id, forms=keys,
         actor_id=request.user.id, replaced=replaced, meds=len(meds))
    for session_id, source_id, count in resumed:
        # Counts only: the answers themselves never reach the log.
        _log('checkin_resumed', session_id=session_id, from_session=source_id, answers=count)
    return _sessions_reply(sessions, False)


@csrf_exempt
@login_required
def mobile_check_in_sessions(request):
    """GET [?patient_id=] -> {open, to_review, recent} for charts the caller
    can open. `to_review` carries the answers and the proposed changes."""
    if not _is_staff(request.user):
        return _not_found()
    if not enabled():
        return JsonResponse({'success': True, 'enabled': False, 'open': [], 'to_review': [], 'recent': []})
    now = timezone.now()
    qs = CheckInSession.objects.select_related('patient', 'device', 'sent_by', 'reviewed_by')
    accessible = api._accessible_patient_ids(request.user)
    if accessible is not None:
        qs = qs.filter(patient_id__in=accessible)
    patient_id = request.GET.get('patient_id')
    if patient_id:
        try:
            qs = qs.filter(patient_id=int(patient_id))
        except ValueError:
            return _refuse('bad_patient_id', 400)
    open_rows, review_rows, recent_rows = [], [], []
    for session in qs.filter(status__in=OPEN).order_by('-created_at')[:50]:
        if _expire_if_due(session, now):
            recent_rows.append(session_json(session))
        else:
            open_rows.append(session_json(session))
    paused_rows = []
    # Newest first, so the cap never drops the newest paused hand-offs
    # (2026-12-12 review).
    for session in qs.filter(status=PAUSED).order_by('-id')[:50]:
        if _expire_if_due(session, now):
            recent_rows.append(session_json(session))
        elif session.status == PAUSED:
            paused_rows.append(session_json(session))
    for session in qs.filter(status='submitted').order_by('-submitted_at')[:50]:
        review_rows.append(session_json(session, include_answers=True, viewer=request.user))
    since = now - datetime.timedelta(hours=RECENT_HOURS)
    for session in (qs.filter(status__in=('reviewed', 'cancelled', 'locked', 'abandoned', 'expired'),
                              closed_at__gte=since).order_by('-closed_at')[:50]):
        recent_rows.append(session_json(session))
    payload = {'success': True, 'enabled': True, 'server_time': _iso(now),
               'open': open_rows, 'to_review': review_rows, 'recent': recent_rows,
               # Paused hand-offs (2026-12-11); an older Mac ignores the key.
               'paused': paused_rows}
    if patient_id:
        # When each form was last finished for this patient: the PCMH
        # partnership discussion is repeated at least every 2-3 years, and
        # the Mac shows the date beside the form.
        last = {}
        for form_key, submitted in (qs.filter(status__in=('submitted', 'reviewed'))
                                    .order_by('form_key', '-submitted_at')
                                    .values_list('form_key', 'submitted_at')):
            last.setdefault(form_key, _iso(submitted))
        payload['last_completed'] = last
    return JsonResponse(payload)


def _staff_session(request, session_id, lock=False):
    if not _is_staff(request.user):
        return None
    qs = CheckInSession.objects.filter(pk=session_id)
    if lock:
        qs = qs.select_for_update()
    session = qs.select_related('patient', 'device', 'sent_by', 'reviewed_by').first()
    if session is None or not api._assert_patient_access(request.user, session.patient_id):
        return None
    return session


@csrf_exempt
@login_required
def mobile_check_in_cancel(request, session_id):
    """POST -> take a waiting, open or paused form back, with the rest of
    its hand-off (the iPad goes back to its welcome screen within a few
    seconds)."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    with transaction.atomic():
        session = _staff_session(request, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status in OPEN or session.status == PAUSED:
            kiosk = _kiosk_data(session)
            kiosk['closed_by'] = 'taken_back'
            session.status = 'cancelled'
            session.closed_at = timezone.now()
            session.kiosk_data = json.dumps(kiosk)
            session.save(update_fields=['status', 'closed_at', 'kiosk_data'])
            # Every form of the hand-off still out, earlier ones too
            # (2026-12-11: the Mac takes back the one it shows, which was
            # the last of a hand-off, and the iPad kept the first).
            rest = _close_rest(session, 'cancelled', session.closed_at, statuses=OPEN + (PAUSED,),
                               later_only=False, closed_by='taken_back')
            _log('checkin_cancelled', session_id=session.id, actor_id=request.user.id, also=rest)
    return JsonResponse({'success': True, 'session': session_json(session)})


@csrf_exempt
@login_required
def mobile_check_in_pause(request, session_id):
    """POST -> pause a form that is out, with the rest of its hand-off
    (2026-12-11, SBR1 PLAN_CHECKIN_IPAD_FLOW_2026-12.md 4b). The iPad goes
    back to its welcome screen within seconds, free for other patients; what
    the patient entered and the question they were on are kept, for Resume.
    Ends at the close of the clinic day."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    with transaction.atomic():
        session = _staff_session(request, session_id, lock=True)
        if session is None:
            return _not_found()
        now = timezone.now()
        if session.status in OPEN and not _expire_if_due(session, now):
            ids = _pause_hand_off(session, 'staff', now, user=request.user)
            _log('checkin_paused', session_id=session.id, by='staff', actor_id=request.user.id, ids=ids)
        elif session.status != PAUSED:
            return _refuse('not_open', 409, status=session.status)
    return JsonResponse({'success': True, 'session': session_json(session)})


@csrf_exempt
@login_required
def mobile_check_in_resume(request, session_id):
    """POST {device_id} -> a paused hand-off opens again on that iPad (either
    one), waiting for the date of birth; the patient then lands on the
    question they were on (2026-12-11). Whatever was open on that iPad
    closes, as a send closes it: the Mac says so first."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    try:
        device_id = int(_body(request).get('device_id'))
    except (TypeError, ValueError):
        return _refuse('device_required', 400)
    with transaction.atomic():
        session = _staff_session(request, session_id, lock=True)
        if session is None:
            return _not_found()
        now = timezone.now()
        if session.status != PAUSED or _expire_if_due(session, now):
            return _refuse('not_paused', 409, status=session.status)
        device = CheckInDevice.objects.select_for_update().filter(pk=device_id, revoked_at__isnull=True).first()
        if device is None:
            return _refuse('unknown_device', 400)
        if not device.token_hash:
            return _refuse('device_not_paired', 409)
        needed = _resume_needs_build(list(_paused_rows(session)))
        if needed and (device.app_build or 0) < needed:
            return _refuse('update_ipad', 409, min_app_build=needed, app_build=device.app_build)
        resumed, replaced = _resume_hand_off(session, device, now)
    _log('checkin_unpaused', session_id=session.id, by='staff', actor_id=request.user.id, device_id=device.id,
         ids=resumed, replaced=replaced)
    sessions = CheckInSession.objects.filter(id__in=resumed).select_related('patient', 'device', 'sent_by')
    return JsonResponse({'success': True, 'session': session_json(session),
                         'sessions': [session_json(row) for row in sessions.order_by('id')]})


UNFINISHED_WHY = {
    'cancelled': 'taken back by staff',
    'abandoned': 'the iPad was left untouched and closed the form',
    'expired': 'the form ran out of time',
}


def _unfinished_why(session, kiosk):
    """Why a stopped form stopped, for the unfinished document. Never names
    another patient."""
    if session.status == 'cancelled' and kiosk.get('closed_by') in ('replaced', 'resent'):
        return 'closed when new forms were sent to the iPad'
    if session.status == 'expired' and kiosk.get('closed_by') == 'paused':
        return 'paused and not finished the same day'
    return UNFINISHED_WHY.get(session.status, 'stopped')


def unfinished_counts(definition, answers, context):
    """(answered, shown): the questions answered and the questions the
    patient's answers so far would show."""
    shown, kept = forms.visible(definition, answers, context)
    return len(kept), len(shown)


def fileable_unfinished(session, definition):
    """Whether a stopped form's answers may be filed as unfinished. Never a
    registration form (an unfinished consent must never read as signed) or
    a teen's private page."""
    return (session.status in STOPPED and session.document_id is None and definition is not None
            and not definition.get('registration') and not definition.get('private')
            and bool(forms.fields(definition)))


@csrf_exempt
@login_required
def mobile_check_in_file_unfinished(request, session_id):
    """POST -> files what the patient answered on a form that stopped
    (taken back, left untouched, or out of time) as an unfinished form on the
    chart (2026-12-04). Staff choose it: a patient who will finish later is
    sent the form again instead. Only a document is written: no scores of a
    partly answered questionnaire, no results, no screening history, nothing
    applied to the profile. A second press answers `already`."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    with transaction.atomic():
        session = _staff_session(request, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status not in STOPPED:
            return _refuse('not_stopped', 409, status=session.status)
        if session.document_id is not None:
            return JsonResponse({'success': True, 'already': True, 'session': session_json(session)})
        kiosk = _kiosk_data(session)
        definition = _definition(session, kiosk)
        if not fileable_unfinished(session, definition):
            return _refuse('not_fileable', 409)
        context = kiosk.get('context') or {}
        try:
            answers = forms.clean_answers(definition, _json_dict(session.answers), context, kiosk, partial=True)
        except forms.AnswerError:
            answers = {}
        answered, shown = unfinished_counts(definition, answers, context)
        if not answered:
            return _refuse('nothing_answered', 409)
        now = timezone.now()
        session.document = _file_form(session, definition, answers, now, unfinished={
            'answered': answered, 'shown': shown, 'why': _unfinished_why(session, kiosk),
            'filed_by': request.user})
        session.save(update_fields=['document'])
        touch_patient_stamp(session.patient_id)
    _log('checkin_unfinished_filed', session_id=session.id, actor_id=request.user.id, form=session.form_key,
         status=session.status, answered=answered, shown=shown, document_id=session.document_id)
    return JsonResponse({'success': True, 'already': False, 'session': session_json(session)})


@csrf_exempt
@login_required
def mobile_check_in_photo(request, session_id):
    """GET -> the photo the patient took, for staff to look at before
    applying it."""
    session = _staff_session(request, session_id)
    if session is None or not (session.photo and session.photo.name):
        return _not_found()
    try:
        return FileResponse(session.photo.open('rb'), content_type='image/jpeg')
    except Exception:
        return _not_found()


@csrf_exempt
@login_required
def mobile_check_in_apply(request, session_id):
    """POST {photo: bool, phone: bool, email: bool, values?: bool} -> applies
    what the staff member ticked to the chart and marks the check-in
    reviewed. All false = reviewed, nothing applied. A reviewed check-in
    answers 409 `already_reviewed` and applies nothing. `values` (2026-11-30)
    adds what matters most to the patient to My Story and "Who I am"; a form
    that doesn't ask it, or where it went unanswered, applies nothing for it."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    body = _body(request)
    with transaction.atomic():
        session = _staff_session(request, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status == 'reviewed':
            return _refuse('already_reviewed', 409, session=session_json(session))
        if session.status != 'submitted':
            return _refuse('not_submitted', 409, status=session.status)
        patient = session.patient
        # Locked: the values line is a read-modify-write of the summary.
        profile, _ = UserProfile.objects.select_for_update().get_or_create(user=patient)
        answers = _json_dict(session.answers)
        # Results first: a bad entry refuses the whole review before anything
        # reaches the chart.
        try:
            written = _review_results(session, body.get('results'), request.user, timezone.now())
        except ValueError as error:
            transaction.set_rollback(True)
            return _refuse(str(error), 400)
        applied = []
        old = {'phone': profile.phone_number, 'email': patient.email}
        if body.get('photo') is True:
            if not (session.photo and session.photo.name):
                return _refuse('no_photo', 400)
            with session.photo.open('rb') as handle:
                jpeg = handle.read()
            # A unique name every time (GCS overwrites by default); the
            # save below keeps the photo this one replaces (PortraitHistory).
            set_new_portrait(profile, jpeg, actor=request.user, source=PortraitHistory.SOURCE_CHECK_IN)
            applied.append('photo')
        if body.get('phone') is True and answers.get('phone'):
            profile.phone_number = answers['phone']
            applied.append('phone')
        if body.get('email') is True and answers.get('email'):
            patient.email = answers['email']
            patient.save(update_fields=['email'])
            applied.append('email')
        if body.get('values') is True:
            definition = forms.form(session.form_key)
            values = _values(definition, answers) if definition else None
            if values and not _kiosk_data(session).get('values_filed'):
                _add_values(patient, profile, request.user, values, _answered_on(session))
                applied.append('values')
        if applied:
            profile.save()
        session.status = 'reviewed'
        session.reviewed_at = session.closed_at = timezone.now()
        session.reviewed_by = request.user
        session.applied = json.dumps(applied)
        session.save(update_fields=['status', 'reviewed_at', 'closed_at', 'reviewed_by', 'applied'])
        if applied or written:
            touch_patient_stamp(patient.id)
        if applied:
            add_problem_activity(None, request.user, 'Updated from check-in: %s' % ', '.join(
                {'photo': 'chart photo', 'phone': 'phone number', 'email': 'email address',
                 'values': 'values (My Story, Who I am)'}[a] for a in applied))
    if applied:
        logging.getLogger('smallbrain.profile_edits').info(json.dumps({
            'event': 'profile_edited', 'source': 'check_in', 'session_id': session.id,
            'fields': [{'photo': 'portrait_image', 'values': 'summary'}.get(a, a) for a in applied],
            'editor_id': request.user.id, 'target_user_id': patient.id,
            'old_phone_set': bool(old['phone']), 'old_email_set': bool(old['email']),
        }))
    _log('checkin_reviewed', session_id=session.id, applied=applied, actor_id=request.user.id)
    return JsonResponse({'success': True, 'session': session_json(session),
                         'portrait_version': portrait_version(profile)})


def _review_results(session, raw, user, now):
    """What the physician records on review, as coded results: the Mini-Cog
    clock (0 or 2) and confirmed words (0-3), with the list version and the
    total once both are in; a follow-up plan per topic. A second entry for
    the same key replaces the first (`superseded_by`). Raises ValueError
    naming the problem. Returns how many rows were written."""
    if raw is None:
        return 0
    if not isinstance(raw, dict):
        raise ValueError('bad_results')
    entries = []
    clock = raw.get('minicog_clock')
    words = raw.get('minicog_words')
    if clock is not None and (isinstance(clock, bool) or clock not in (0, 2)):
        raise ValueError('bad_minicog_clock')
    if words is not None and (isinstance(words, bool) or words not in (0, 1, 2, 3)):
        raise ValueError('bad_minicog_words')
    kiosk = _kiosk_data(session)
    version = kiosk.get('minicog_list')
    if (clock is not None or words is not None) and not version:
        raise ValueError('no_minicog')
    if clock is not None:
        entries.append(('minicog_clock', '', '', str(clock)))
    if words is not None:
        entries.append(('minicog_words', '', '', str(words)))
    follow = raw.get('follow_up') or {}
    if not isinstance(follow, dict):
        raise ValueError('bad_follow_up')
    for topic, choice in follow.items():
        if topic not in FOLLOW_UP_TOPICS or choice not in FOLLOW_UP_CHOICES:
            raise ValueError('bad_follow_up')
        entries.append(('follow_up.%s' % topic, '', '', choice))
    if not entries:
        return 0
    current = {r.key: r for r in session.results.filter(superseded_by__isnull=True)}

    def put(key, system, code, value):
        row = CheckInResult.objects.create(
            session=session, patient_id=session.patient_id, key=key, code_system=system, code=code,
            value=value, effective_at=now, respondent='staff', entered_by=user)
        if key in current:
            CheckInResult.objects.filter(pk=current[key].pk).update(superseded_by=row)
        current[key] = row

    for key, system, code, value in entries:
        put(key, system, code, value)
    written = len(entries)
    if clock is not None or words is not None:
        if 'minicog_clock' in current and 'minicog_words' in current:
            put('minicog_list', '', '', str(version))
            total = int(current['minicog_clock'].value) + int(current['minicog_words'].value)
            put('minicog', 'LOINC', '72233-0', str(total))
            written += 2
    return written


@csrf_exempt
@login_required
def mobile_check_in_results(request, session_id):
    """POST {results: {minicog_clock, minicog_words, follow_up: {topic:
    choice}}} -> records the physician's entries on a submitted or reviewed
    form (the review sheet can come back to them). Moves the chart's stamp."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    if not enabled():
        return _disabled()
    body = _body(request)
    with transaction.atomic():
        session = _staff_session(request, session_id, lock=True)
        if session is None:
            return _not_found()
        if session.status not in ('submitted', 'reviewed'):
            return _refuse('not_submitted', 409, status=session.status)
        try:
            written = _review_results(session, body.get('results'), request.user, timezone.now())
        except ValueError as error:
            transaction.set_rollback(True)
            return _refuse(str(error), 400)
        if written:
            touch_patient_stamp(session.patient_id)
    _log('checkin_results', session_id=session.id, written=written, actor_id=request.user.id)
    return JsonResponse({'success': True,
                         'session': session_json(session, include_answers=True, viewer=request.user)})


@csrf_exempt
@login_required
def mobile_check_in_drawing(request, session_id, field_key):
    """GET -> a drawing the patient made (the Mini-Cog clock), for the
    review sheet."""
    session = _staff_session(request, session_id)
    if session is None:
        return _not_found()
    drawing = (_kiosk_data(session).get('drawings') or {}).get(field_key)
    if not drawing:
        return _not_found()
    from django.core.files.storage import default_storage
    try:
        return FileResponse(default_storage.open(drawing['image'], 'rb'), content_type='image/jpeg')
    except Exception:
        return _not_found()


# ---------------------------------------------------------------------------
# The chart photo
# ---------------------------------------------------------------------------

portrait_version = api.portrait_version


@csrf_exempt
@login_required
def mobile_portrait_file(request, user_id):
    """GET -> the patient's chart photo, for staff who can open the chart
    and the patient themselves (`_assert_patient_access`)."""
    if not api._assert_patient_access(request.user, user_id):
        return _not_found()
    user = User.objects.filter(pk=user_id).select_related('profile').first()
    profile = _profile(user) if user else None
    if portrait_version(profile) is None:
        return _not_found()
    try:
        return FileResponse(profile.portrait_image.open('rb'), content_type='image/jpeg')
    except Exception:
        return _not_found()


@csrf_exempt
@login_required
def mobile_user_portrait_upload(request, user_id):
    """POST multipart `file` -> a new profile photo from the app's Settings →
    Edit Profile (2026-11-21). Answers {success, portrait_version}.

    Who may: the person themself; an admin for anyone; and staff (physician,
    mid-level, nurse, secretary) for a PATIENT whose chart they can open
    (`_assert_patient_access`; owner decision 2026-11-21 — check-in already
    let any staff member with chart access apply a patient's photo).
    Everyone else, and a user that does not exist, gets JSON 404
    `not_found` — never 403, which the app reads as "signed out".

    The photo is re-encoded like a check-in photo (upright, at most
    PHOTO_MAX_SIDE px, no metadata), saved under a fresh random name, and the
    save keeps the photo it replaces (`PortraitHistory`, source `app`). A
    patient's chart stamp moves, so an open chart on another Mac pulls the new
    `portrait_version` and downloads the photo."""
    if request.method != 'POST':
        return _refuse('method_not_allowed', 405)
    try:
        target_id = int(user_id)
    except (TypeError, ValueError):
        return _not_found()
    caller_role = getattr(_profile(request.user), 'role', None)
    is_self = request.user.id == target_id
    staff_for_patient = (
        caller_role in ('physician', 'mid-level', 'nurse', 'secretary')
        and UserProfile.objects.filter(user_id=target_id, role='patient').exists()
        and api._assert_patient_access(request.user, target_id))
    if not (is_self or caller_role == 'admin' or staff_for_patient):
        return _not_found()
    target = User.objects.filter(pk=target_id).first()
    if target is None:
        return _not_found()
    upload = request.FILES.get('file')
    if upload is None:
        return _refuse('no_file', 400)
    if upload.size > PHOTO_MAX_BYTES:
        return _refuse('too_large', 400)
    jpeg = _clean_photo(upload.read())
    if jpeg is None:
        return _refuse('not_an_image', 400)
    with transaction.atomic():
        profile, _ = UserProfile.objects.select_for_update().get_or_create(user=target)
        set_new_portrait(profile, jpeg, actor=request.user, source=PortraitHistory.SOURCE_APP)
        profile.save(update_fields=['portrait_image'])
        if profile.role == 'patient':
            touch_patient_stamp(target.id)
    if not is_self:
        logging.getLogger('smallbrain.profile_edits').info(json.dumps({
            'event': 'profile_edited', 'source': 'app', 'fields': ['portrait_image'],
            'editor_id': request.user.id, 'editor_role': caller_role, 'target_user_id': target.id,
        }))
    _log('portrait_changed', user_id=target.id, actor_id=request.user.id, bytes=len(jpeg))
    return JsonResponse({'success': True, 'portrait_version': portrait_version(profile)})
