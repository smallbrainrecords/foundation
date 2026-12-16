"""Code status on the Mac (2026-12-15, SBR1 PLAN_CODE_STATUS_2026-12.md).

  GET  patient/<pid>/code-status            what the card shows (staff)
  POST patient/<pid>/code-status/discussed  {entry_id}: "discussed, no change"
  POST patient/<pid>/code-status/change     {base_entry_id, kind, limits?, contact?, present?}

Both writes make a dated My Story entry; nothing is edited or deleted. Both
name the entry the person was looking at, and are refused (409
`status_changed`) when a newer one exists, so a Mac that is behind can never
put an old status back on top. "Discussed" carries no text: the server
copies the entry's own words. Who may do what is in `emr.code_status`.

Refusals are JSON and never 401 or 403, which the app reads as signed out.
"""
import datetime
import json
import logging

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from emr import check_in_forms as forms
from emr import code_status as rules
from emr.models import CheckInSession, MyStoryTextComponentEntry, PatientAdvocate

from . import views as api

LOGGER = logging.getLogger('smallbrain.code_status')
STAFF = ('admin', 'physician', 'mid-level', 'nurse', 'secretary')
MAX_LIMITS = 300
MAX_LINE = 200
# A change sent again because its answer was lost is the same change.
REPLAY = datetime.timedelta(minutes=10)
# The planning questions the card repeats from the newest wellness form.
PLANNING = (
    ('advance_directive', 'Advance directive'),
    ('advance_directive_copy', 'We have a copy'),
    ('patient_advocate', 'Named a patient advocate'),
    ('mi_post', 'Has a MI-POST'),
    ('advance_directive_talk', 'Wants to talk about planning'),
)


def _refuse(error, http_status, **extra):
    return JsonResponse(dict({'success': False, 'error': error}, **extra), status=http_status)


def _log(event, request, patient_id, **fields):
    # Never the words of a status.
    LOGGER.info(json.dumps(dict(
        severity='INFO', message=event, event=event, actor_id=request.user.id, role=api._role_of(request.user),
        patient_id=int(patient_id), serviceContext={'service': 'smallbrain-api'}, **fields)))


def _name(user):
    return (user.get_full_name() or user.username) if user else ''


def _entry_json(entry):
    if entry is None:
        return None
    return {'id': entry.id, 'component_id': entry.component_id, 'text': entry.text,
            'author_name': _name(entry.author), 'recorded_at': api._iso_z(entry.datetime) if entry.datetime else None,
            'kind': rules.plain(entry.text), 'caption': rules.caption(entry.text)}


def _planning(patient_id):
    since = timezone.now() - datetime.timedelta(days=rules.YEAR)
    row = (CheckInSession.objects.filter(patient_id=patient_id, form_key__in=('awv', 'physical'),
                                         submitted_at__gte=since, status__in=('submitted', 'reviewed'))
           .order_by('-submitted_at', '-id').first())
    if row is None:
        return None
    answers = rules._loads(row.answers)
    by_key = {f['key']: f for f in forms.fields(forms.form(row.form_key))}
    lines = [{'key': key, 'label': label, 'answer': forms.answer_text(by_key[key], answers[key], {})}
             for key, label in PLANNING if key in by_key and key in answers]
    return {'session_id': row.id, 'at': api._iso_z(row.submitted_at), 'answers': lines}


def _advocate(patient_id):
    row = PatientAdvocate.objects.filter(patient_id=patient_id).first()
    if row is None or not row.name:
        return None
    return {'name': row.name, 'relationship': row.relationship, 'phone': row.phone,
            'has_document': row.document_id is not None}


def status_json(user, patient_id):
    entry = rules.current(patient_id)
    role = api._role_of(user)
    answers = rules.patient_answers(patient_id, entry)
    waits = rules.waits_for_clinician(answers)
    may_change = role in rules.MAY_CHANGE
    due_on = None
    if entry is not None and entry.datetime:
        due_on = timezone.localdate(entry.datetime) + datetime.timedelta(days=rules.YEAR)
    return {
        'success': True,
        'enabled': True,
        'entry': _entry_json(entry),
        # Already recorded today, and nothing from the patient since.
        'discussed_today': rules.discussed_today(entry) and not waits,
        'due_on': due_on.isoformat() if due_on else None,
        'due': due_on is None or due_on <= timezone.localdate(),
        'may_change': may_change,
        'may_confirm': entry is not None and (may_change or (role in rules.MAY_CONFIRM and not waits)),
        'waits_for_clinician': waits,
        # Newest first: what the patient said on the iPad since that entry.
        'patient_answers': [dict(a, at=api._iso_z(a['at'])) for a in answers],
        'planning': _planning(patient_id),
        'advocate': _advocate(patient_id),
        'cardiac_only': rules.CARDIAC_ONLY,
    }


def _gate(request, method):
    if request.method != method:
        return _refuse('method_not_allowed', 405)
    if api._role_of(request.user) not in STAFF:
        return _refuse('not_found', 404)
    return None


@csrf_exempt
@login_required
@api.requires_patient_access
def mobile_code_status(request, patient_id):
    refusal = _gate(request, 'GET')
    if refusal:
        return refusal
    if not rules.enabled():
        return JsonResponse({'success': True, 'enabled': False})
    return JsonResponse(status_json(request.user, patient_id))


def _body(request):
    try:
        body = json.loads(request.body)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _id(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _line(value, most):
    """One tidy line, or None when it isn't text or is too long."""
    if value is None:
        return ''
    if not isinstance(value, str):
        return None
    value = ' '.join(value.split()).rstrip('.,; ')
    return value if len(value) <= most else None


def _write(patient_id, component, text, user):
    return MyStoryTextComponentEntry.objects.create(
        component=component, text=text, patient_id=patient_id, author=user)


def _changed(request, patient_id):
    return _refuse('status_changed', 409, status=status_json(request.user, patient_id))


@csrf_exempt
@login_required
@api.requires_patient_access
@api.touches_patient_stamp
def mobile_code_status_discussed(request, patient_id):
    """Discussed today, no change: a new dated entry with the same words."""
    refusal = _gate(request, 'POST')
    if refusal:
        return refusal
    if not rules.enabled():
        return _refuse('code_status_disabled', 503)
    role = api._role_of(request.user)
    if role not in rules.MAY_CONFIRM:
        return _refuse('may_not_confirm', 400)
    body = _body(request)
    entry_id = _id((body or {}).get('entry_id'))
    if entry_id is None:
        return _refuse('entry_required', 400)
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=patient_id).first()  # one write at a time per chart
        entry = rules.current(patient_id)
        if entry is None:
            return _refuse('no_status', 409)
        if entry.id != entry_id:
            seen = MyStoryTextComponentEntry.objects.filter(
                pk=entry_id, patient_id=patient_id, component__concept_id=rules.CONCEPT_ID).first()
            if seen is not None and seen.text == entry.text and entry.author_id == request.user.id \
                    and rules.discussed_today(entry):
                # Sent again because the first answer was lost.
                return JsonResponse(dict(status_json(request.user, patient_id), already=True))
            return _changed(request, patient_id)
        waits = rules.waits_for_clinician(rules.patient_answers(patient_id, entry))
        if waits and role not in rules.MAY_CHANGE:
            return _refuse('clinician_needed', 409, status=status_json(request.user, patient_id))
        if rules.discussed_today(entry) and not waits:
            return JsonResponse(dict(status_json(request.user, patient_id), already=True))
        new = _write(patient_id, entry.component, entry.text, request.user)
    _log('code_status_discussed', request, patient_id, entry_id=new.id, confirmed_entry=entry_id)
    return JsonResponse(dict(status_json(request.user, patient_id), already=False))


@csrf_exempt
@login_required
@api.requires_patient_access
@api.touches_patient_stamp
def mobile_code_status_change(request, patient_id):
    """A new status, chosen by a physician, NP or PA."""
    refusal = _gate(request, 'POST')
    if refusal:
        return refusal
    if not rules.enabled():
        return _refuse('code_status_disabled', 503)
    if api._role_of(request.user) not in rules.MAY_CHANGE:
        return _refuse('may_not_change', 400)
    body = _body(request)
    if body is None or 'base_entry_id' not in body:
        return _refuse('entry_required', 400)
    kind = body.get('kind')
    if kind not in rules.KINDS:
        return _refuse('kind_required', 400)
    limits, contact, present = (_line(body.get('limits'), MAX_LIMITS), _line(body.get('contact'), MAX_LINE),
                                _line(body.get('present'), MAX_LINE))
    if limits is None or contact is None or present is None:
        return _refuse('bad_value', 400)
    if kind == rules.PARTIAL and not limits:
        return _refuse('limits_required', 400)
    if kind != rules.PARTIAL and limits:
        return _refuse('bad_value', 400)
    text = rules.compose(kind, limits, contact, present)
    base = _id(body.get('base_entry_id'))
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=patient_id).first()
        entry = rules.current(patient_id)
        if (entry.id if entry else None) != base:
            if entry is not None and entry.text == text and entry.author_id == request.user.id \
                    and entry.datetime and timezone.now() - entry.datetime < REPLAY:
                return JsonResponse(dict(status_json(request.user, patient_id), already=True))
            return _changed(request, patient_id)
        component = rules.component_for(patient_id)
        if component is None:
            return _refuse('no_component', 409)
        new = _write(patient_id, component, text, request.user)
    _log('code_status_changed', request, patient_id, entry_id=new.id, from_entry=base, kind=kind)
    return JsonResponse(dict(status_json(request.user, patient_id), already=False))


def my_story_refusal(request, patient_id, text):
    """Why the ordinary My Story route may not write this code status entry,
    or None. A patient's login never may. The staff rule waits for
    `CODE_STATUS_STAFF_RULE`: a Mac on an older build keeps a refused entry
    as its newest, showing a status the chart doesn't have, so it is switched
    on only once every Mac runs the build with the card."""
    from django.conf import settings
    role = api._role_of(request.user)
    if role not in STAFF:
        return 'may_not_change'
    if not rules.enabled() or role in rules.MAY_CHANGE:
        return None
    entry = rules.current(patient_id)
    if role in rules.MAY_CONFIRM and entry is not None and entry.text == text \
            and not rules.waits_for_clinician(rules.patient_answers(patient_id, entry)):
        return None
    enforced = bool(getattr(settings, 'CODE_STATUS_STAFF_RULE', False))
    _log('code_status_my_story_write', request, patient_id, refused=enforced)
    return 'may_not_change' if enforced else None
