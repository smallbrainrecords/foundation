"""Registration routes for the Mac (2026-12-03; SBR1
PLAN_REGISTRATION_FORMS_2026-12.md). The rules are in emr.registration.

    GET  patient/<pid>/registration                    what is on file and what is due
    POST patient/<pid>/registration/revoke             {kind, id, note?}  the patient took it back
    POST patient/<pid>/registration/paper              {kind, document_id, signer_name, signer_relationship?}
    POST patient/<pid>/registration/openemr            {address?, coverages?}  OpenEMR's values, read on the Mac
    POST patient/<pid>/registration/conflict/<id>      {keep: 'small_brain'|'openemr'}
    POST patient/<pid>/registration/edit               an address or insurance staff entered
    GET  registration/changes?since=YYYY-MM-DD         confirmed or changed addresses and insurance
    GET  registration/blank?form=<key>                 a blank form to print (the paper fallback)

Rules, each load-bearing:
  * Staff only, on a chart the caller may open (`requires_patient_access`,
    refusing first). Any staff role may revoke or record paper (owner,
    2026-12-03). Every refusal is JSON and never 403 (the app reads 403 as
    signed out).
  * `REGISTRATION_FORMS_ENABLED` off: reads answer `enabled: false`, writes
    503 `registration_disabled`.
  * Every write moves the chart's stamp, so other Macs read the chart again.
  * A paper form must be this chart's own document.
"""
import datetime
import json
import logging

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from emr import check_in_forms as forms
from emr import registration as rules
from emr.models import Document
from emr.mutation_stamp import touch_patient_stamp

from . import views as api
from .views import requires_patient_access, touches_patient_stamp

LOGGER = logging.getLogger('smallbrain.registration')


def _refuse(error, status, **extra):
    return JsonResponse(dict({'error': error}, **extra), status=status)


def _staff(request):
    return api._role_of(request.user) in api._SEARCH_STAFF_ROLES


def _gate(request, methods):
    if request.method not in methods:
        return _refuse('%s required' % ' or '.join(methods), 405)
    if not _staff(request):
        return _refuse('not_found', 404)
    if not rules.enabled():
        return _refuse('registration_disabled', 503)
    return None


def _body(request):
    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return None
    return body if isinstance(body, dict) else None


def _patient(patient_id):
    from django.contrib.auth.models import User
    return User.objects.filter(pk=patient_id).select_related('profile').first()


@csrf_exempt
@login_required
@requires_patient_access
def mobile_registration(request, patient_id):
    """GET -> everything on file and what is due (emr.registration.status)."""
    if request.method != 'GET':
        return _refuse('GET required', 405)
    # A patient may read their own (the My Data tab, 2026-12-05): what is on
    # file, never what is due or how it differs from OpenEMR.
    own = not _staff(request) and str(request.user.id) == str(patient_id)
    if not _staff(request) and not own:
        return _refuse('not_found', 404)
    if not rules.enabled():
        return JsonResponse({'success': True, 'enabled': False})
    patient = _patient(patient_id)
    if patient is None:
        return _refuse('not_found', 404)
    status = rules.status(patient)
    if own:
        status.update(due=[], conflicts=[], read_only=True)
        for row in status['addresses'] + status['coverages']:
            row['differs_from_openemr'] = False
    return JsonResponse(dict({'success': True}, **status))


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_registration_revoke(request, patient_id):
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    body = _body(request)
    if body is None:
        return _refuse('invalid_json', 400)
    try:
        row_id = int(body.get('id'))
    except (TypeError, ValueError):
        return _refuse('id_required', 400)
    patient = _patient(patient_id)
    row = rules.revoke(patient, body.get('kind'), row_id, request.user, str(body.get('note') or ''))
    if row is None:
        return _refuse('not_found', 404)
    return JsonResponse(dict({'success': True}, **rules.status(patient)))


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_registration_paper(request, patient_id):
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    body = _body(request)
    if body is None:
        return _refuse('invalid_json', 400)
    kind = body.get('kind')
    if kind not in rules.PAPER_KINDS:
        return _refuse('unknown_kind', 400)
    try:
        document = Document.objects.filter(pk=int(body.get('document_id')), patient_id=patient_id).first()
    except (TypeError, ValueError):
        document = None
    if document is None:
        return _refuse('document_not_on_chart', 400)
    signer = str(body.get('signer_name') or '').strip()
    if not signer:
        return _refuse('signer_required', 400)
    patient = _patient(patient_id)
    rules.record_paper(patient, kind, document, signer, str(body.get('signer_relationship') or ''), request.user)
    return JsonResponse(dict({'success': True}, **rules.status(patient)))


@csrf_exempt
@login_required
@requires_patient_access
def mobile_registration_openemr(request, patient_id):
    """POST {address?: {line1, line2, city, state, zip}, coverages?: [{rank,
    payer, plan, member_id, group_number, subscriber_name,
    subscriber_relationship}]} -> OpenEMR's values, brought in by the
    fingerprint rule. The Mac reads them from OpenEMR (its own signed-in
    session, the chart's OpenEMR link) and sends them here.

    The chart's stamp moves only when the import created, changed or
    disputed something (StampCoverageSweepTests.MANUAL_TOUCH): from
    2026-12-04 the check-in sheet brings OpenEMR in on its own for every
    linked chart, and an import that keeps everything must not make every
    Mac re-pull the chart."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    body = _body(request)
    if body is None:
        return _refuse('invalid_json', 400)
    patient = _patient(patient_id)
    counts = rules.apply_openemr_snapshot(patient, body, request.user)
    if counts['created'] or counts['updated'] or counts['conflicts']:
        touch_patient_stamp(patient)
    return JsonResponse(dict({'success': True, 'imported': counts}, **rules.status(patient)))


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_registration_conflict(request, patient_id, item_id):
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    body = _body(request)
    if body is None:
        return _refuse('invalid_json', 400)
    patient = _patient(patient_id)
    item = rules.resolve_conflict(patient, int(item_id), body.get('keep'), request.user)
    if item is None:
        return _refuse('not_found', 404)
    return JsonResponse(dict({'success': True}, **rules.status(patient)))


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_registration_edit(request, patient_id):
    """POST {type: 'address', kind: home|home2|mailing, line1, line2, city,
    state, zip, remove?}; {type: 'coverage', kind: medicare|advantage|rx|
    supplement|medicaid|other, plan, member_id, group_number?, subscriber_*?,
    rx_bin?, rx_pcn?, rx_group?, active?, id?} (one card; the billing order
    is worked out from the kinds); {type: 'emergency', contacts: [{name,
    relationship, phone}]} (the whole list, at most two); {type: 'advocate',
    has_advocate: yes|no|unknown, name, relationship, phone, successor?:
    {name, relationship, phone}}; {type: 'contact', detailed_voicemail?,
    texts?, email_ok?}; or, for a card from before kinds were recorded,
    {type: 'coverage', rank: primary|secondary|third,
    plan, payer?, member_id, group_number?, subscriber_name?,
    subscriber_relationship?, subscriber_dob?, is_medicare?, active?} ->
    the new status and which fields changed. Any staff role (owner,
    2026-12-03: staff take changes by phone). Refusals name the field."""
    refusal = _gate(request, ('POST',))
    if refusal:
        return refusal
    body = _body(request)
    if body is None:
        return _refuse('invalid_json', 400)
    patient = _patient(patient_id)
    try:
        changed = rules.staff_edit(patient, body, request.user)
    except rules.EditRefused as error:
        return _refuse(error.code, 400, field=error.field)
    return JsonResponse(dict({'success': True, 'changed': changed}, **rules.status(patient)))


@csrf_exempt
@login_required
def mobile_registration_changes(request):
    """GET ?since=YYYY-MM-DD (default: 14 days ago) -> addresses and insurance
    patients confirmed or changed, newest first, for the charts the caller
    may open. A list for whoever updates Practice Fusion; nothing is
    tracked."""
    refusal = _gate(request, ('GET',))
    if refusal:
        if refusal.status_code == 503:
            return JsonResponse({'success': True, 'enabled': False, 'changes': []})
        return refusal
    raw = request.GET.get('since')
    try:
        day = datetime.date.fromisoformat(raw) if raw else timezone.localdate() - datetime.timedelta(days=14)
    except ValueError:
        return _refuse('bad_since', 400)
    since = timezone.make_aware(datetime.datetime.combine(day, datetime.time.min))
    rows = rules.changes_since(api._accessible_patient_ids(request.user), since)[:500]
    return JsonResponse({'success': True, 'enabled': True, 'since': day.isoformat(), 'changes': rows})


@csrf_exempt
@login_required
def mobile_registration_blank(request):
    """GET ?form=<key> -> the form as a blank PDF to print, with the
    practice's details filled in: the paper fallback for a patient who would
    rather not use the iPad. Signed, it is scanned and recorded with
    `paper`."""
    refusal = _gate(request, ('GET',))
    if refusal:
        return refusal
    definition = forms.FORMS.get(request.GET.get('form') or '')
    if definition is None or not definition.get('registration') or definition.get('private'):
        return _refuse('unknown_form', 400)
    pdf = rules.blank_pdf(definition)
    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = 'inline; filename="%s.pdf"' % definition['key']
    return response
