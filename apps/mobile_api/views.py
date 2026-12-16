"""
Mobile API endpoints for the SBR1 macOS app.
All views are CSRF-exempt and return JSON.
"""
import functools
import hashlib
import json
import logging
import mimetypes
import datetime
import os
import uuid
import re

from django.conf import settings
from django.contrib.auth import authenticate, login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import FileResponse, HttpResponse, HttpResponseRedirect, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.gzip import gzip_page

from emr.models import (
    UserProfile, PatientController, PhysicianTeam,
    Problem, ProblemNote, ProblemLabel, ProblemRelationship, ProblemActivity,
    ToDo, Label, ToDoComment, TodoActivity,
    Observation, ObservationComponent, ObservationValue, ObservationPinToProblem,
    PatientImage,
    Encounter, EncounterEvent, EncounterProblemRecord, EncounterTodoRecord,
    EncounterObservationValue, EncounterTranscriptTiming,
    Document, DocumentProblem, DocumentTodo,
    TodoProblem,
    MyStoryTab, MyStoryTextComponent, MyStoryTextComponentEntry,
    TaggedToDoOrder,
    PatientMutationStamp,
    ObservationValueAudit,
)
from emr.icd_codes import billable_codes, resolve_incoming_icd
from emr.mutation_stamp import touch_patient_stamp, touch_patient_stamps
from emr.problem_authentication import (
    apply_problem_authentication,
    is_attesting_actor,
)
from emr.storable import delete_stored_files, document_files, storable_text
from emr.todo_suggestions import patient_title_history, suggestions_with_fallback
from emr.usual_vitals import (
    apply_usual_vitals,
    clear_opt_out,
    propagate_if_newly_qualified,
    record_opt_out,
)
from problems_app.operations import add_problem_activity
from todo_app.operations import add_todo_activity


def _strip_html(text):
    """Remove HTML tags from text."""
    return re.sub(r'<[^>]+>', '', text)


_stamp_logger = logging.getLogger(__name__)
_patient_access_logger = logging.getLogger('smallbrain.patient_access')
_STAMP_MUTATING_METHODS = ('POST', 'PATCH', 'PUT', 'DELETE')


def _iso_z(dt):
    """ISO8601 with a Z suffix instead of +00:00. A '+' inside a query
    string decodes to a space unless percent-encoded; emitting Z keeps the
    server_time -> cursor round trip safe for careless clients."""
    return dt.isoformat().replace('+00:00', 'Z')


def requires_patient_access(view):
    """Answer only for a chart the caller may open (`_assert_patient_access`).

    For views whose URL names the chart as `patient_id`. Goes directly inside
    `login_required` (so a signed-out caller still gets the sign-in answer)
    and outside `transaction.atomic` / `touches_patient_stamp` (so a refusal
    opens no transaction and moves no stamp).

    The refusal is a JSON 404, never a 403: the app reads 401 and 403 as
    "signed out" and abandons its whole push pass, and reads a 404 WITHOUT
    JSON as "this server has no such route".

    `ChartRouteAccessTests` fails when a route naming a chart has no check.
    """
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        patient_id = kwargs.get('patient_id')
        if not _assert_patient_access(request.user, patient_id):
            _patient_access_logger.warning(json.dumps({
                'event': 'chart_access_refused',
                'view': view.__name__,
                'method': request.method,
                'user_id': request.user.id,
                'role': _role_of(request.user),
                'patient_id': str(patient_id),
                'serviceContext': {'service': 'smallbrain-api'},
            }))
            return JsonResponse({'error': 'patient_unavailable'}, status=404)
        return view(request, *args, **kwargs)
    wrapped._requires_patient_access = True
    return wrapped


def _has_clinic_standing(user):
    """Whether a staff login currently works in the clinic: an admin, a
    physician, or a member of a physician's team. A staff role by itself is
    not enough to manage other people's accounts."""
    role = _role_of(user)
    if role in ('admin', 'physician'):
        return True
    if role in ('secretary', 'mid-level', 'nurse'):
        return PhysicianTeam.objects.filter(
            member=user, physician__profile__role='physician').exists()
    return False


def _staff_user(user_id):
    """A staff account by id, or None. Where the caller supplies a user id
    and the server answers with that person's name or details, only staff
    may be named: any other id would read out a patient."""
    from django.contrib.auth.models import User
    try:
        return User.objects.filter(
            id=int(user_id), profile__role__in=_SEARCH_STAFF_ROLES).first()
    except (TypeError, ValueError):
        return None


def _key_held_by_another_chart(model, client_uuid, patient_id, lookup):
    """An idempotency key finds a row again; it never carries one to another
    chart. `lookup` is the model's path to its patient id."""
    return (model.objects.filter(client_uuid=client_uuid)
            .exclude(**{lookup: patient_id}).exists())


def touches_patient_stamp(view):
    """Bump the patient's PatientMutationStamp after a successful write.

    Applied as the INNERMOST decorator on every patient-scoped mutation
    endpoint so the check-mode poll (`mobile_patient_changed`) sees the
    change; on @transaction.atomic views this makes the stamp commit
    atomically with the data. Fires only for mutating methods that returned
    2xx — a 4xx/5xx means the chart didn't change. Best-effort: the helper
    is savepoint-wrapped, so a stamp failure can neither fail nor poison the
    clinical write.

    My Story entries are stamped since 2026-11-22: each Mac keeps a copy of
    every chart and learns of changes from the stamp alone, so a write that
    moves no stamp is a write that copy never gets.
    New patient-scoped write endpoints MUST add this decorator (or call
    touch_patient_stamp manually if patient_id isn't a URL kwarg — see
    mobile_unassigned_document_assign). That invariant is enforced by
    StampCoverageSweepTests, which checks for the `_touches_patient_stamp`
    marker attribute below — every mutating mobile view must carry it, have
    a dedicated manual-touch test, or sit on the sweep's allowlist.
    """
    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if request.method in _STAMP_MUTATING_METHODS \
                and 200 <= getattr(response, 'status_code', 0) < 300:
            try:
                touch_patient_stamp(kwargs.get('patient_id'))
            except Exception:
                _stamp_logger.exception('patient mutation stamp failed (non-fatal)')
        return response
    # Marker for the stamp-coverage sweep. functools.wraps copies __dict__
    # outward, so the marker survives the outer @login_required /
    # @csrf_exempt / @transaction.atomic layers and is visible on the
    # final URL callback.
    wrapped._touches_patient_stamp = True
    return wrapped


def _canonize_civil_dob(raw):
    """Detroit-midnight civil-date canon for date_of_birth writes.

    Shared by mobile_register and mobile_update_user (kept in lockstep —
    BUGFIX_DOB_AND_ROOMING_VITALS 2026-07-09): extract the civil date
    whatever the input shape (date-only from the civil-date client, full
    timestamps from older builds), so a Z-suffixed timestamp can't mint
    another UTC-midnight row. Raises ValueError on unparseable input —
    callers translate to their own 400.
    """
    from datetime import datetime as _dt, time as _time
    from django.utils import timezone as _dj_tz
    from django.utils.dateparse import parse_datetime, parse_date
    _parsed = parse_datetime(raw) or parse_date(raw)
    if _parsed is None:
        raise ValueError('unparseable date_of_birth')
    _civil = _parsed.date() if isinstance(_parsed, _dt) else _parsed
    return _dj_tz.make_aware(
        _dt.combine(_civil, _time.min), _dj_tz.get_default_timezone()
    )


def _resolve_assigned_physician(request, body):
    """Which physician a newly created patient is assigned to.

    Returns (physician_user_or_None, error_JsonResponse_or_None).
    Resolution order (plan decision 2, 2026-07-22 — explicit assignment
    with a smart default):
      1. Explicit body physician_id (400 if it isn't a physician).
      2. The caller, when the caller is a physician.
      3. The sole team-leading physician (a physician with at least one
         PhysicianTeam row). Deliberately NOT "the sole physician user":
         prod carries a dormant second physician account with no team
         (id 552, last login 2016). If a second team-leading physician
         ever exists the server refuses to guess and requires the
         explicit id — the client grows a dropdown at that point.
    """
    from django.contrib.auth.models import User
    from emr.models import PhysicianTeam

    raw_pid = body.get('physician_id')
    if raw_pid is not None and raw_pid != '':
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            return None, JsonResponse(
                {'success': False, 'message': 'Invalid physician_id'}, status=400)
        phys = User.objects.filter(id=pid, profile__role='physician').first()
        if phys is None:
            return None, JsonResponse(
                {'success': False,
                 'message': 'physician_id does not identify a physician'},
                status=400)
        return phys, None

    try:
        if request.user.profile.role == 'physician':
            return request.user, None
    except (UserProfile.DoesNotExist, AttributeError):
        pass

    leader_ids = list(
        PhysicianTeam.objects.filter(physician__profile__role='physician')
        .values_list('physician_id', flat=True).distinct()
    )
    if len(leader_ids) == 1:
        phys = User.objects.filter(id=leader_ids[0]).first()
        if phys is not None:
            return phys, None
    return None, JsonResponse(
        {'success': False,
         'message': 'physician_id required (no unambiguous default physician)'},
        status=400)


def _ensure_patient_controller(patient_user, physician_user):
    """Idempotently link a patient to a physician's roster. The controller
    row is what puts a patient on /api/patients/ and what
    _assert_patient_access requires — a patient without one is unreachable
    by every non-admin (Cluster B1, PLAN_PATIENT_ACCESS_AND_DECODE)."""
    from emr.models import PatientController
    if PatientController.objects.filter(patient=patient_user).exists():
        return
    PatientController.objects.create(
        patient=patient_user, physician=physician_user)


@csrf_exempt
def mobile_register(request):
    """POST {username, password, email?, first_name?, last_name?, role?,
    client_uuid?, date_of_birth?, sex?, phone?, physician_id?,
    force_duplicate_person?} -> create User + UserProfile, plus a
    PatientController for patients. Returns {success, id, already_existed?}.

    Staff-session-only (2026-07-02 policy decision): there is NO
    unauthenticated self-registration — accounts are created by staff via
    the macOS Add User flow (AuthService.createUser), which sends the
    session cookie. The pre-login RegistrationView gets a 401 and shows
    the error. Role gating: staff callers can create any non-admin role;
    only admins can create admin accounts. Do not relax this — an open
    endpoint honoring client-supplied roles would let anyone on the
    internet mint a physician/admin account with patient-data access.

    2026-07-22 (Cluster B1 + idempotency, PLAN_PATIENT_ACCESS_AND_DECODE):
    - Patients get their PatientController at creation, to the physician
      resolved by _resolve_assigned_physician. Staff roles never get one.
    - client_uuid (optional) makes creation idempotent: a retry whose
      first response was lost returns the existing record
      (already_existed: true) and heals a missing controller instead of
      409ing. Clients <= build 39 omit it; their plain-create path is
      unchanged apart from the controller row.
    - date_of_birth / sex / phone are accepted at creation (Detroit-
      midnight civil-date canon via _canonize_civil_dob) so creation is
      one atomic request — there is no profile push queue to repair a
      lost follow-up PATCH.
    - Same-person soft check: a new-client create (client_uuid present)
      of a patient whose first+last name case-insensitively matches an
      existing patient 409s with error=duplicate_person and
      existing_patient_id, unless force_duplicate_person is true. This is
      the guard the 3772/3773 Abby duplicate showed was missing —
      username-only matching lets a respelled username mint a second
      chart for the same person. Old clients never hit it.

    Field names are snake_case on the wire (macOS APIClient encodes
    .convertToSnakeCase). Non-2xx statuses are used for all failures so
    APIClient throws and the UI surfaces the message.
    """
    from django.contrib.auth.models import User
    from django.db import IntegrityError
    from emr.models import ROLE_CHOICES

    if request.method != 'POST':
        return JsonResponse({'success': False, 'message': 'POST required'}, status=405)

    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'message': 'Authentication required'}, status=401)

    try:
        caller_role = request.user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        caller_role = None
    if caller_role not in ('physician', 'mid-level', 'nurse', 'secretary', 'admin'):
        return JsonResponse({'success': False, 'message': 'Staff access required'}, status=403)

    if not _has_clinic_standing(request.user):
        return JsonResponse({'success': False, 'message': 'Staff access required'}, status=403)

    body = _parse_body(request)
    username = (body.get('username') or '').strip()
    password = body.get('password') or ''
    email = (body.get('email') or '').strip()
    first_name = (body.get('first_name') or '').strip()
    last_name = (body.get('last_name') or '').strip()
    role = body.get('role') or 'patient'

    client_uuid = None
    raw_uuid = (body.get('client_uuid') or '').strip()
    if raw_uuid:
        import uuid as _uuid_mod
        try:
            client_uuid = _uuid_mod.UUID(raw_uuid)
        except (TypeError, ValueError):
            return JsonResponse(
                {'success': False, 'message': 'Invalid client_uuid'}, status=400)

        # Idempotent replay: the record already exists from a create whose
        # response was lost. Return it, and heal a missing controller
        # (best-effort — an ambiguous default physician skips healing
        # rather than failing the replay; the backfill remains the net).
        existing = (UserProfile.objects.select_related('user')
                    .filter(client_uuid=client_uuid).first())
        if existing is not None:
            if existing.role == 'patient':
                physician, _err = _resolve_assigned_physician(request, body)
                if physician is not None:
                    _ensure_patient_controller(existing.user, physician)
            return JsonResponse(
                {'success': True, 'id': existing.user_id, 'already_existed': True})

    if not username or not password:
        return JsonResponse({'success': False, 'message': 'username and password are required'}, status=400)
    if role not in {choice[0] for choice in ROLE_CHOICES}:
        return JsonResponse({'success': False, 'message': 'Invalid role'}, status=400)
    if role == 'admin' and caller_role != 'admin':
        return JsonResponse({'success': False, 'message': 'Only admins can create admin accounts'}, status=403)

    dob_value = None
    if body.get('date_of_birth'):
        try:
            dob_value = _canonize_civil_dob(body['date_of_birth'])
        except ValueError:
            return JsonResponse(
                {'success': False, 'message': 'Invalid date_of_birth'}, status=400)
    sex = (body.get('sex') or '').strip()
    phone = (body.get('phone') or body.get('phone_number') or '').strip()

    if User.objects.filter(username=username).exists():
        return JsonResponse({'success': False, 'message': 'Username already exists'}, status=409)
    if email and User.objects.filter(email=email).exists():
        return JsonResponse({'success': False, 'message': 'Email already exists'}, status=409)

    if (role == 'patient' and client_uuid is not None
            and not body.get('force_duplicate_person')
            and first_name and last_name):
        dup = (User.objects.filter(profile__role='patient',
                                   first_name__iexact=first_name,
                                   last_name__iexact=last_name)
               .order_by('id').first())
        if dup is not None:
            return JsonResponse({
                'success': False,
                'error': 'duplicate_person',
                'message': 'A patient named %s %s already exists'
                           % (dup.first_name, dup.last_name),
                'existing_patient_id': dup.id,
            }, status=409)

    physician = None
    if role == 'patient':
        physician, err = _resolve_assigned_physician(request, body)
        if err is not None:
            return err

    try:
        with transaction.atomic():
            user = User(
                username=username,
                email=email,
                first_name=first_name,
                last_name=last_name,
            )
            user.set_password(password)
            user.save()
            profile_kwargs = {'user': user, 'role': role}
            if client_uuid is not None:
                profile_kwargs['client_uuid'] = client_uuid
            if dob_value is not None:
                profile_kwargs['date_of_birth'] = dob_value
            if sex:
                profile_kwargs['sex'] = sex
            if phone:
                profile_kwargs['phone_number'] = phone
            UserProfile.objects.create(**profile_kwargs)
            if role == 'patient':
                _ensure_patient_controller(user, physician)
    except IntegrityError:
        # Either a concurrent create on the unique username, or our own
        # duplicate submit racing on the unique client_uuid — the latter
        # resolves as a replay.
        if client_uuid is not None:
            replay = (UserProfile.objects.select_related('user')
                      .filter(client_uuid=client_uuid).first())
            if replay is not None:
                return JsonResponse(
                    {'success': True, 'id': replay.user_id, 'already_existed': True})
        return JsonResponse({'success': False, 'message': 'Username already exists'}, status=409)

    return JsonResponse({'success': True, 'id': user.id})


def portrait_version(profile):
    """A short tag that changes whenever the chart photo changes, or None
    when the chart has none (the legacy default avatar counts as none).
    The app downloads the photo from `/api/media/portrait/<id>` when this
    differs from the one it last stored (check-in, 2026-11-17)."""
    if profile is None or not profile.portrait_image:
        return None
    return portrait_version_for_name(profile.portrait_image.name)


def portrait_version_for_name(name):
    """`portrait_version` from the stored name alone (the offline copy's
    file list reads names, not profiles)."""
    if not name or name.startswith('/static/'):
        return None
    return hashlib.sha1(name.encode('utf-8')).hexdigest()[:12]


def _user_dict(user, profile=None):
    """Serialize a Django User + UserProfile to a flat dict."""
    if profile is None:
        try:
            profile = user.profile
        except UserProfile.DoesNotExist:
            profile = None
    portrait_url = None
    cover_url = None
    signature_url = None
    if profile:
        try:
            if profile.portrait_image and profile.portrait_image.name and not profile.portrait_image.name.startswith('/static/'):
                portrait_url = profile.portrait_image.url
        except Exception:
            pass
        try:
            if profile.cover_image and profile.cover_image.name and not profile.cover_image.name.startswith('/static/'):
                cover_url = profile.cover_image.url
        except Exception:
            pass
        try:
            if profile.signature_image and profile.signature_image.name:
                # Route through the RBAC-gated proxy rather than handing out
                # the raw GCS URL. Append updated_at as a cache-bust version
                # param so macOS image caches invalidate when the physician
                # redraws their signature.
                version = ''
                if profile.updated_at:
                    version = '?v=%d' % int(profile.updated_at.timestamp())
                signature_url = '/api/media/signature/%d%s' % (user.id, version)
        except Exception:
            pass

    return {
        'id': user.id,
        'username': user.username,
        'first_name': user.first_name,
        'last_name': user.last_name,
        'email': user.email,
        'role': profile.role if profile else 'patient',
        'is_active': user.is_active,
        'sex': profile.sex if profile else '',
        'date_of_birth': profile.date_of_birth.isoformat() if profile and profile.date_of_birth else None,
        'phone_number': profile.phone_number if profile else '',
        'summary': profile.summary if profile else '',
        'portrait_image_url': portrait_url,
        'portrait_version': portrait_version(profile),
        'cover_image_url': cover_url,
        # Provider identity — populated only for physicians; empty strings
        # for everyone else. macOS reads these off the resolved physician in
        # OrderRequisitionView.
        'credentials': profile.credentials if profile else '',
        'npi_number': profile.npi_number if profile else '',
        'signature_url': signature_url,
        # Practice block — physician's office info; flat denormalized fields.
        'practice_name': profile.practice_name if profile else '',
        'practice_street_address': profile.practice_street_address if profile else '',
        'practice_city': profile.practice_city if profile else '',
        'practice_state': profile.practice_state if profile else '',
        'practice_zip': profile.practice_zip if profile else '',
        'practice_phone': profile.practice_phone if profile else '',
        'practice_fax': profile.practice_fax if profile else '',
    }


@csrf_exempt
def mobile_healthz(request):
    """GET -> 200 with a stable JSON shape. Liveness probe only — no auth,
    no DB check.

    Purpose: lets ops + uptime monitors (UptimeRobot, Better Stack, etc.)
    confirm "Cloud Run is alive and Django is routing" without holding a
    session cookie. A 5xx here = real outage (container crashed, Django
    not booted, networking dropped). A 200 here does NOT guarantee the
    DB is reachable — it confirms the API process is alive.

    Intentionally does NOT touch Cloud SQL: a brief DB hiccup shouldn't
    flap uptime monitoring (cause false-positive pager). Database health
    is monitored separately at the Cloud SQL layer.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    return JsonResponse({
        'status': 'ok',
        'service': 'smallbrain-api',
    })


@csrf_exempt
def mobile_login(request):
    """POST {username, password} -> user info + session cookie."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        body = request.POST

    username = body.get('username', '')
    password = body.get('password', '')
    user = authenticate(username=username, password=password)
    if not user or not user.is_active:
        return JsonResponse({'error': 'Invalid credentials'}, status=401)

    # Every account the app knows has a profile. Refuse one without before a
    # session exists for it, not after.
    if not UserProfile.objects.filter(user=user).exists():
        return JsonResponse({'error': 'No profile found'}, status=403)

    login(request, user)

    try:
        request.session.save()
    except Exception:
        import traceback
        return JsonResponse({
            'success': False,
            'error': 'Session save failed: ' + traceback.format_exc(),
        }, status=500)

    try:
        profile = user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'No profile found'}, status=403)

    try:
        return JsonResponse({
            'success': True,
            'user': _user_dict(user, profile),
            'session_key': request.session.session_key,
        })
    except Exception:
        import traceback
        return JsonResponse({
            'success': False,
            'error': traceback.format_exc(),
        }, status=500)


@csrf_exempt
@login_required
def mobile_change_password(request):
    """POST {current_password, new_password} -> change the logged-in user's password."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    body = _parse_body(request)
    current_password = body.get('current_password', '')
    new_password = body.get('new_password', '')

    if not current_password or not new_password:
        return JsonResponse({'error': 'current_password and new_password are required'}, status=400)

    if len(new_password) < 8:
        return JsonResponse({'error': 'New password must be at least 8 characters'}, status=400)

    if not request.user.check_password(current_password):
        return JsonResponse({'error': 'Current password is incorrect'}, status=401)

    request.user.set_password(new_password)
    request.user.save()
    update_session_auth_hash(request, request.user)
    return JsonResponse({'success': True, 'message': 'Password changed successfully'})



@csrf_exempt
@login_required
def mobile_staff_set_password(request):
    """POST {user_id, new_password} -> set a user's password (staff only, no old password).

    Target scoping (2026-07-09, owner policy "all staff can change passwords";
    closes the pre-existing privilege-escalation hole where ANY staff caller
    could reset ANY account, including admin, unaudited):
      - patient target: caller needs clinical access (_assert_patient_access;
        404-uniform on denial, matching the PHI proxies) — admin bypasses
      - non-admin staff target: any staff caller (small-practice mutual reset)
      - admin target (or target with no resolvable role): admin callers only
    Every reset emits a smallbrain.profile_edits row (event: password_reset).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    profile = request.user.profile
    if profile.role not in ('physician', 'admin', 'nurse', 'secretary', 'mid-level'):
        return JsonResponse({'error': 'Staff only'}, status=403)

    body = _parse_body(request)
    user_id = body.get('user_id')
    new_password = body.get('new_password', '')

    if not user_id:
        return JsonResponse({'error': 'user_id is required'}, status=400)
    if len(new_password) < 8:
        return JsonResponse({'error': 'New password must be at least 8 characters'}, status=400)

    from django.contrib.auth.models import User
    try:
        target_user = User.objects.get(id=int(user_id))
    except User.DoesNotExist:
        return JsonResponse({'error': 'User not found'}, status=404)

    caller_is_admin = profile.role == 'admin'
    try:
        target_role = target_user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        target_role = None

    if target_role == 'patient':
        if not (caller_is_admin or _assert_patient_access(request.user, target_user.id)):
            return JsonResponse({'error': 'User not found'}, status=404)
    elif target_role in ('physician', 'mid-level', 'nurse', 'secretary'):
        # Any working staff caller may reset a non-admin colleague (owner
        # policy 2026-07-09). A login on no team is not working staff.
        if not _has_clinic_standing(request.user):
            return JsonResponse({'error': 'User not found'}, status=404)
    else:
        # admin target, or no resolvable role: admin only.
        if not caller_is_admin:
            return JsonResponse({'error': 'Forbidden'}, status=403)

    target_user.set_password(new_password)
    target_user.save()

    logging.getLogger('smallbrain.profile_edits').info(json.dumps({
        'event': 'password_reset',
        'editor_id': request.user.id,
        'editor_role': profile.role,
        'target_user_id': target_user.id,
        'target_role': target_role,
    }))
    return JsonResponse({'success': True, 'message': 'Password updated'})


@csrf_exempt
@login_required
@transaction.atomic
def mobile_update_user(request, user_id):
    """PATCH/POST {first_name?, last_name?, email?, phone?, sex?, summary?,
    date_of_birth?, credentials?, npi_number?, practice_*?} for a user.

    Self or admin: full field set. Staff (physician / mid-level / nurse /
    secretary) with clinical access to a patient (demographics policy,
    2026-07-09): the patient's DEMOGRAPHICS fields only — first_name,
    last_name, date_of_birth, sex, phone/phone_number, email. Any other
    key in the body is rejected, so this path can't silently widen into
    full profile edit. Access uses the same _assert_patient_access gate as
    the PHI proxies. Third-party edits emit a smallbrain.profile_edits row
    naming the changed fields.

    Mirrors fields used by the macOS SettingsView Profile + Practice tabs.
    macOS has been calling this URL (`/api/user/<id>/update/`) for a while
    via AuthService.updateUserProfile, but the endpoint never actually
    existed server-side — error was silently swallowed (see
    AuthService.swift:291). Creating it here fixed that latent bug AND
    delivered the new provider/practice fields in one stroke.
    """
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH required'}, status=405)

    try:
        target_user_id = int(user_id)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid user_id'}, status=400)

    is_self = (request.user.id == target_user_id)
    caller_role = None
    try:
        caller_role = request.user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        pass
    is_admin = caller_role == 'admin'

    body = _parse_body(request)

    if not (is_self or is_admin):
        # Staff patient-name correction path. Target must be a patient
        # under the caller's clinical scope, and the body must contain
        # nothing beyond the name fields.
        is_staff = caller_role in ('physician', 'mid-level', 'nurse', 'secretary')
        target_is_patient = UserProfile.objects.filter(
            user_id=target_user_id, role='patient',
        ).exists()
        if not (is_staff and target_is_patient and _assert_patient_access(request.user, target_user_id)):
            return JsonResponse({'error': 'Forbidden'}, status=403)
        disallowed = set(body.keys()) - {
            'first_name', 'last_name', 'date_of_birth', 'sex',
            'phone', 'phone_number', 'email',
        }
        if disallowed:
            return JsonResponse(
                {'error': 'Staff may only edit patient demographics fields'}, status=403,
            )

    # DOB arrives in assorted shapes (date-only from the civil-date client,
    # full timestamps from older builds). Validate + canonize BEFORE any
    # writes: @transaction.atomic commits on a non-exception response, so a
    # mid-function 400 must not leave earlier fields half-applied. Canonical
    # storage is Detroit-local midnight (BUGFIX_DOB_AND_ROOMING_VITALS,
    # 2026-07-09): extract the civil date whatever the input shape, so a
    # Z-suffixed timestamp can't mint another UTC-midnight row. Previously
    # an unparseable string silently nulled the field; now it 400s.
    dob_provided = 'date_of_birth' in body
    dob_value = None
    if dob_provided and body['date_of_birth']:
        try:
            dob_value = _canonize_civil_dob(body['date_of_birth'])
        except ValueError:
            return JsonResponse({'error': 'Invalid date_of_birth'}, status=400)

    from django.contrib.auth.models import User
    try:
        target_user = User.objects.get(id=target_user_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'User not found'}, status=404)

    profile, _ = UserProfile.objects.get_or_create(user=target_user)

    old_name = f"{target_user.first_name} {target_user.last_name}".strip()
    # Snapshot of audit-tracked fields, compared after save to name exactly
    # what a third-party edit changed (compensating control for the widened
    # staff demographics surface).
    tracked_old = {
        'first_name': target_user.first_name,
        'last_name': target_user.last_name,
        'email': target_user.email,
        'phone': profile.phone_number,
        'sex': profile.sex,
        'date_of_birth': profile.date_of_birth,
    }

    # User table fields.
    if 'first_name' in body:
        target_user.first_name = body['first_name'] or ''
    if 'last_name' in body:
        target_user.last_name = body['last_name'] or ''
    if 'email' in body:
        target_user.email = body['email'] or ''
    target_user.save()

    # UserProfile fields.
    if 'phone' in body:
        profile.phone_number = body['phone'] or ''
    if 'phone_number' in body:
        profile.phone_number = body['phone_number'] or ''
    if 'sex' in body:
        profile.sex = body['sex'] or ''
    if 'summary' in body:
        profile.summary = body['summary'] or ''
    if dob_provided:
        # Pre-validated + canonized above; None here means "clear".
        profile.date_of_birth = dob_value

    # Provider identity (physicians populate; others typically blank).
    if 'credentials' in body:
        profile.credentials = body['credentials'] or ''
    if 'npi_number' in body:
        profile.npi_number = body['npi_number'] or ''

    # Practice block.
    for key in (
        'practice_name', 'practice_street_address', 'practice_city',
        'practice_state', 'practice_zip', 'practice_phone', 'practice_fax',
    ):
        if key in body:
            setattr(profile, key, body[key] or '')

    profile.save()

    # Identity/demographics edits by someone other than the account owner
    # leave a structured Cloud Logging trail naming the changed fields
    # (same operational-visibility pattern as smallbrain.unassigned_docs).
    if not is_self:
        tracked_new = {
            'first_name': target_user.first_name,
            'last_name': target_user.last_name,
            'email': target_user.email,
            'phone': profile.phone_number,
            'sex': profile.sex,
            'date_of_birth': profile.date_of_birth,
        }
        changed = sorted(k for k, v in tracked_old.items() if tracked_new[k] != v)
        if changed:
            logging.getLogger('smallbrain.profile_edits').info(json.dumps({
                'event': 'profile_edited',
                'fields': changed,
                'editor_id': request.user.id,
                'editor_role': caller_role,
                'target_user_id': target_user_id,
                'old_name': old_name,
                'new_name': f"{target_user.first_name} {target_user.last_name}".strip(),
            }, default=str))

    # Demographics are chart data: bump the mutation stamp whenever the
    # TARGET is a patient — staff edit, admin edit, or the patient's own
    # self-edit all change what an open chart displays, so the
    # active-patient poll on other machines must see them. Manual touch
    # because the decorator keys on a `patient_id` URL kwarg and this
    # endpoint routes on `user_id`. Staff/admin profile targets are not
    # chart data and are never stamped. Runs inside @transaction.atomic,
    # so the stamp commits atomically with the write (same contract as
    # the decorator on atomic views).
    if profile.role == 'patient':
        touch_patient_stamp(target_user_id)

    return JsonResponse({'success': True, 'user': _user_dict(target_user, profile)})


@csrf_exempt
@login_required
def mobile_upload_signature(request, user_id):
    """POST multipart {file} -> stores the signature PNG on the user's
    profile. Self-only (no admin override — signatures are personal).

    Overwrites any prior signature. No client_uuid required because the
    field is single-slot (not append-only like documents).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        target_user_id = int(user_id)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid user_id'}, status=400)

    # Hard self-only — medico-legal. A staff member must not be able to
    # upload another user's signature via path-parameter manipulation.
    if request.user.id != target_user_id:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    sig_file = request.FILES.get('file')
    if not sig_file:
        return JsonResponse({'error': 'No file provided'}, status=400)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    previous = getattr(profile.signature_image, 'name', None) if profile.signature_image else None
    # Uploads made before 2026-11-22 share keys (every Mac sends
    # "signature.png"): delete the old object only if nobody else points at it.
    if previous and not (UserProfile.objects.filter(signature_image=previous)
                         .exclude(pk=profile.pk).exists()):
        try:
            profile.signature_image.delete(save=False)
        except Exception:
            pass
    # A key of the server's choosing: storage overwrites by name, so an
    # uploaded file's own name must never pick the object.
    ext = os.path.splitext(sig_file.name or '')[1].lower()
    sig_file.name = 'signature-%s%s' % (
        uuid.uuid4().hex, ext if ext in ('.png', '.jpg', '.jpeg') else '.png')
    profile.signature_image = sig_file
    profile.save()

    return JsonResponse({'success': True, 'user': _user_dict(request.user, profile)})


def _assert_signature_accessible(viewer, target_user_id):
    """Returns True if `viewer` is allowed to fetch `target_user_id`'s
    signature image. Self, admin, or a member of a PhysicianTeam where
    target is the physician. Covers: nurses/secretaries/mid-levels printing
    on behalf of their supervising physician.
    """
    try:
        target_user_id = int(target_user_id)
    except (TypeError, ValueError):
        return False

    if viewer.id == target_user_id:
        return True

    try:
        role = viewer.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return False

    if role == 'admin':
        return True

    return PhysicianTeam.objects.filter(
        physician_id=target_user_id,
        member=viewer,
    ).exists()


@csrf_exempt
@login_required
def mobile_signature_file(request, user_id):
    """GET -> stream the user's signature_image. Gated by
    `_assert_signature_accessible`. Uniform 404 on deny so callers can't
    probe team membership.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    if not _assert_signature_accessible(request.user, user_id):
        return JsonResponse({'error': 'Signature not found'}, status=404)

    from django.contrib.auth.models import User
    try:
        target_user = User.objects.get(id=int(user_id))
    except User.DoesNotExist:
        return JsonResponse({'error': 'Signature not found'}, status=404)

    try:
        profile = target_user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Signature not found'}, status=404)

    if not profile.signature_image or not profile.signature_image.name:
        return JsonResponse({'error': 'Signature not found'}, status=404)

    from django.http import FileResponse
    try:
        return FileResponse(profile.signature_image.open('rb'), content_type='image/png')
    except Exception:
        return JsonResponse({'error': 'Signature not found'}, status=404)


@csrf_exempt
@login_required
def mobile_toggle_patient_active(request):
    """POST {user_id, is_active} -> set user.is_active (staff only)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    profile = request.user.profile
    if profile.role not in ('physician', 'admin', 'nurse', 'secretary', 'mid-level'):
        return JsonResponse({'error': 'Staff only'}, status=403)

    body = _parse_body(request)
    user_id = body.get('user_id')
    is_active = body.get('is_active')

    if user_id is None or is_active is None:
        return JsonResponse({'error': 'user_id and is_active are required'}, status=400)

    from django.contrib.auth.models import User
    try:
        target_user = User.objects.get(id=int(user_id))
    except User.DoesNotExist:
        return JsonResponse({'error': 'User not found'}, status=404)

    if profile.role != 'admin' and not (
            _role_of(target_user) == 'patient'
            and _assert_patient_access(request.user, target_user.id)):
        # Settings offers Active only for a patient whose chart is open.
        # A staff account is an admin's to switch.
        return JsonResponse({'error': 'User not found'}, status=404)
    target_user.is_active = bool(is_active)
    target_user.save()
    logging.getLogger('smallbrain.profile_edits').info(json.dumps({
        'event': 'account_active_changed',
        'editor_id': request.user.id,
        'editor_role': profile.role,
        'target_user_id': target_user.id,
        'is_active': target_user.is_active,
    }))
    return JsonResponse({'success': True})


@csrf_exempt
@login_required
def mobile_patients(request):
    """GET -> list of patients for the logged-in physician/staff."""
    user_profile = request.user.profile
    role = user_profile.role

    pc_qs = PatientController.objects.none()

    if role == 'admin':
        patients = UserProfile.objects.filter(role='patient')
        patient_user_ids = [p.user_id for p in patients]
        pc_qs = PatientController.objects.filter(patient_id__in=patient_user_ids)
    elif role == 'physician':
        pc_qs = PatientController.objects.filter(physician=request.user)
        patient_user_ids = [pc.patient_id for pc in pc_qs]
    elif role in ('secretary', 'mid-level', 'nurse'):
        team_members = PhysicianTeam.objects.filter(member=request.user)
        physician_ids = [tm.physician_id for tm in team_members]
        pc_qs = PatientController.objects.filter(physician_id__in=physician_ids)
        patient_user_ids = [pc.patient_id for pc in pc_qs]
    elif role == 'patient':
        patient_user_ids = [request.user.id]
    else:
        patient_user_ids = []

    from django.contrib.auth.models import User
    from django.db.models import Count
    from emr.models import Problem, ToDo

    problems_counts = dict(
        Problem.objects.filter(
            patient_id__in=patient_user_ids, is_active=True
        ).values('patient_id').annotate(c=Count('id')).values_list('patient_id', 'c')
    )
    todos_counts = dict(
        ToDo.objects.filter(
            patient_id__in=patient_user_ids, accomplished=False
        ).values('patient_id').annotate(c=Count('id')).values_list('patient_id', 'c')
    )

    patients = User.objects.filter(id__in=patient_user_ids).select_related('profile')

    result = []
    for u in patients:
        d = _user_dict(u)
        d['problem_count'] = problems_counts.get(u.id, 0)
        d['todo_count'] = todos_counts.get(u.id, 0)
        result.append(d)

    pc_list = [
        {'id': pc.id, 'patient_id': pc.patient_id, 'physician_id': pc.physician_id}
        for pc in pc_qs
    ]

    return JsonResponse({'success': True, 'patients': result, 'patient_controllers': pc_list})


@csrf_exempt
@login_required
def mobile_team(request):
    """GET -> list of staff members on the logged-in user's care team."""
    from django.contrib.auth.models import User

    user_profile = request.user.profile
    role = user_profile.role

    staff_user_ids = set()

    if role == 'admin':
        staff_profiles = UserProfile.objects.filter(
            role__in=['physician', 'mid-level', 'nurse', 'secretary'],
            user__is_active=True,
        )
        staff_user_ids = {p.user_id for p in staff_profiles}
    elif role == 'physician':
        staff_user_ids.add(request.user.id)
        for tm in PhysicianTeam.objects.filter(physician=request.user):
            staff_user_ids.add(tm.member_id)
    elif role in ('secretary', 'mid-level', 'nurse'):
        staff_user_ids.add(request.user.id)
        team_links = PhysicianTeam.objects.filter(member=request.user)
        physician_ids = [tm.physician_id for tm in team_links]
        staff_user_ids.update(physician_ids)
        for tm in PhysicianTeam.objects.filter(physician_id__in=physician_ids):
            staff_user_ids.add(tm.member_id)

    staff_users = User.objects.filter(id__in=staff_user_ids, is_active=True).select_related('profile')
    result = [_user_dict(u) for u in staff_users]

    # Include PhysicianTeam relationship records so the app can build local links
    relevant_links = PhysicianTeam.objects.filter(
        physician_id__in=staff_user_ids,
        member_id__in=staff_user_ids,
    )
    links = [
        {'id': tm.id, 'physician_id': tm.physician_id, 'member_id': tm.member_id}
        for tm in relevant_links
    ]

    labels_qs = Label.objects.filter(
        Q(is_all=True) | (Q(is_all=False) & Q(author=request.user))
    ).select_related('author')
    label_list = []
    for lbl in labels_qs:
        label_list.append({
            'id': lbl.id,
            'name': lbl.name or '',
            'css_class': lbl.css_class or '',
            'is_all': lbl.is_all,
            'author_id': lbl.author_id,
        })

    return JsonResponse({'success': True, 'team': result, 'team_links': links, 'labels': label_list})


@csrf_exempt
@login_required
def mobile_team_assignments(request):
    """GET -> physician's direct team assignments grouped by role.
    Returns assignments (with PhysicianTeam IDs) and available staff."""
    from django.contrib.auth.models import User

    user_profile = request.user.profile
    role = user_profile.role

    if role not in ('physician', 'admin'):
        return JsonResponse({'error': 'Only physicians and admins can manage team assignments'}, status=403)

    if role == 'physician':
        physician = request.user
    else:
        physician_id = request.GET.get('physician_id')
        if physician_id:
            try:
                physician = User.objects.get(id=int(physician_id))
            except User.DoesNotExist:
                return JsonResponse({'error': 'Physician not found'}, status=404)
        else:
            return JsonResponse({'error': 'physician_id required for admin'}, status=400)

    assignments = PhysicianTeam.objects.filter(physician=physician).select_related('member', 'member__profile')
    assigned = []
    for tm in assignments:
        if tm.member and tm.member.is_active:
            d = _user_dict(tm.member)
            d['team_id'] = tm.id
            assigned.append(d)

    assigned_ids = {tm.member_id for tm in assignments}
    assigned_ids.add(physician.id)
    staff_roles = ['nurse', 'mid-level', 'secretary']
    available_profiles = UserProfile.objects.filter(
        role__in=staff_roles,
        user__is_active=True,
    ).exclude(user_id__in=assigned_ids).select_related('user')
    available = [_user_dict(p.user, profile=p) for p in available_profiles]

    return JsonResponse({
        'success': True,
        'physician': _user_dict(physician),
        'assignments': assigned,
        'available': available,
    })


@csrf_exempt
@login_required
def mobile_team_assign(request):
    """POST {user_id} -> assign a staff member to the physician's team."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.contrib.auth.models import User

    user_profile = request.user.profile
    role = user_profile.role

    if role not in ('physician', 'admin'):
        return JsonResponse({'error': 'Forbidden'}, status=403)

    body = _parse_body(request)
    user_id = body.get('user_id')
    physician_id = body.get('physician_id')

    if not user_id:
        return JsonResponse({'error': 'user_id is required'}, status=400)

    if role == 'physician':
        physician = request.user
    elif physician_id:
        try:
            physician = User.objects.get(id=int(physician_id))
        except User.DoesNotExist:
            return JsonResponse({'error': 'Physician not found'}, status=404)
    else:
        return JsonResponse({'error': 'physician_id required for admin'}, status=400)

    try:
        member = User.objects.get(id=int(user_id))
    except User.DoesNotExist:
        return JsonResponse({'error': 'User not found'}, status=404)
    if _role_of(member) not in _SEARCH_STAFF_ROLES:
        # A team lists each member's details, so it holds staff only.
        return JsonResponse({'error': 'User not found'}, status=404)

    tm, created = PhysicianTeam.objects.get_or_create(physician=physician, member=member)
    return JsonResponse({'success': True, 'id': tm.id, 'created': created})


@csrf_exempt
@login_required
def mobile_team_unassign(request):
    """POST {user_id} -> remove a staff member from the physician's team."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.contrib.auth.models import User

    user_profile = request.user.profile
    role = user_profile.role

    if role not in ('physician', 'admin'):
        return JsonResponse({'error': 'Forbidden'}, status=403)

    body = _parse_body(request)
    user_id = body.get('user_id')
    physician_id = body.get('physician_id')

    if not user_id:
        return JsonResponse({'error': 'user_id is required'}, status=400)

    if role == 'physician':
        physician = request.user
    elif physician_id:
        try:
            physician = User.objects.get(id=int(physician_id))
        except User.DoesNotExist:
            return JsonResponse({'error': 'Physician not found'}, status=404)
    else:
        return JsonResponse({'error': 'physician_id required for admin'}, status=400)

    deleted, _ = PhysicianTeam.objects.filter(physician=physician, member_id=int(user_id)).delete()
    if deleted == 0:
        return JsonResponse({'error': 'Assignment not found'}, status=404)
    return JsonResponse({'success': True})


def _document_file_size(doc):
    """Byte size for document LIST serializers without a per-row GCS stat.

    Reads the stored `Document.file_size` column (written at upload since
    2026-07-23; legacy rows filled by `backfill_document_sizes`). A NULL
    column — a row that predates the column, or a creation path that missed
    it — falls back to ONE live storage stat and self-heals the column via a
    targeted UPDATE, so the slow path is paid at most once per row ever.

    Returns 0 when the row has no file or the storage object is missing:
    the mobile contract is a non-optional int (`RemoteDocument.fileSize` on
    iOS), never null. Do NOT reuse this for the download proxy's
    Content-Length — that must stay on live storage truth.
    """
    if doc.file_size is not None:
        return doc.file_size
    if not doc.document:
        return 0
    try:
        size = doc.document.size
    except Exception:
        return 0
    Document.objects.filter(id=doc.id).update(file_size=size)
    doc.file_size = size
    return size


@csrf_exempt
@login_required
def mobile_patient_full(request, patient_id):
    """GET -> full patient data: problems, notes, labels, todos, observations.

    Checks that the caller may see this chart (`_assert_patient_access`).
    Until 2026-10-22 it checked only that someone was signed in, so any
    account, a patient's included, could read any chart by id.

    **Report-only until `settings.PATIENT_FULL_ACCESS_ENFORCED` is on.** Off,
    a request the check would refuse is logged (`patient_full_would_refuse`)
    and served as before. The July 2026 production copy shows why: only 3 of
    9 nurses and 3 of 4 secretaries are on a physician's team, no mid-level
    is on any, and the app's roster shows such staff EVERY patient (its
    empty-list fallback), so they read charts today. Enforcing blind could
    lock a clinician out mid-clinic; the log names who would be refused
    first.

    The refusal is **404 with a JSON body, never 403**, and is the same for an
    unknown id. The app reads 401 and 403 as "signed out"
    (`APIError.isSessionExpired`) and ends the session, while this refusal is
    met in ordinary use: a physician on a shared clinic Mac sees every chart
    in the Mac's store, including charts another login pulled. A 404 fails
    that one chart's load, which the app shows with its Load button, and
    leaves the session alone.
    """
    import traceback as tb
    from django.contrib.auth.models import User

    if not _assert_patient_access(request.user, patient_id):
        enforced = getattr(settings, 'PATIENT_FULL_ACCESS_ENFORCED', False)
        _patient_access_logger.warning(json.dumps({
            'event': 'patient_full_refused' if enforced else 'patient_full_would_refuse',
            'user_id': request.user.id,
            'role': _role_of(request.user),
            'patient_id': int(patient_id),
            'serviceContext': {'service': 'smallbrain-api'},
        }))
        if enforced:
            return JsonResponse({'error': 'patient_unavailable'}, status=404)

    try:
        return _mobile_patient_full_inner(request, patient_id)
    except Exception:
        return JsonResponse({
            'success': False,
            'error': tb.format_exc(),
        }, status=500)


def _mobile_patient_full_inner(request, patient_id):
    from django.contrib.auth.models import User
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime

    # Captured BEFORE any query runs so a client using it as its poll cursor
    # can only over-pull (see mobile_patient_changed), never miss a write.
    server_time = timezone.now()
    # The chart's stamp, read before anything else on the chart. A Mac stores
    # it with its copy and compares it exactly with `offline/charts`: a write
    # landing while this response is built only makes that chart look changed.
    chart_changed_at = PatientMutationStamp.objects.filter(
        patient_id=patient_id).values_list('last_mutation_at', flat=True).first()

    try:
        patient_user = User.objects.select_related('profile').get(id=patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    since_str = request.GET.get('since')
    since = parse_datetime(since_str) if since_str else None

    max_obs_values = 100
    max_values_str = request.GET.get('max_obs_values')
    if max_values_str:
        try:
            max_obs_values = int(max_values_str)
        except ValueError:
            pass

    sections_str = request.GET.get('sections', '')
    requested_sections = set(sections_str.split(',')) if sections_str else set()

    # Patient info
    patient = _user_dict(patient_user)

    # Problems — always included (core data)
    from django.db.models import Prefetch
    problems = []
    problem_qs = Problem.objects.filter(patient=patient_user).prefetch_related(
        Prefetch('problemnote_set', queryset=ProblemNote.objects.select_related('author').order_by('-created_on'), to_attr='prefetched_notes'),
        'labels',
        Prefetch('patientimage_set', queryset=PatientImage.objects.select_related('author').order_by('-datetime'), to_attr='prefetched_images')
    ).order_by('id')
    for p in problem_qs:
        problem_dict = {
            'id': p.id,
            'problem_name': p.problem_name or '',
            'concept_id': p.concept_id or '',
            'icd10_code': p.icd10_code or '',
            'is_controlled': p.is_controlled,
            'is_active': p.is_active,
            'authenticated': p.authenticated,
            'start_date': p.start_date.isoformat() if p.start_date else None,
            'old_problem_name': p.old_problem_name or '',
            # NULL = never placed: listed above the placed ones, newest first.
            'sort_order': p.sort_order,
        }

        # Notes for this problem
        notes = []
        for n in p.prefetched_notes:
            author_name = ''
            if n.author:
                try:
                    author_name = n.author.get_full_name()
                except Exception:
                    pass
            notes.append({
                'id': n.id,
                'note': n.note or '',
                'note_type': n.note_type or 'wiki',
                'author_id': n.author_id if n.author_id else None,
                'author_name': author_name,
                'created_on': n.created_on.isoformat() if n.created_on else None,
            })
        problem_dict['notes'] = notes

        # Labels for this problem
        labels = []
        for lbl in p.labels.all():
            labels.append({
                'id': lbl.id,
                'name': lbl.name or '',
                'css_class': lbl.css_class or '',
            })
        problem_dict['labels'] = labels

        # Images for this problem (PR-2). Binary fetched lazily by the
        # client via `mobile_image_file` — only metadata + the proxy URL
        # ride inline so a 30-image problem doesn't balloon the JSON.
        images = []
        for pi in p.prefetched_images:
            author_name = ''
            if pi.author:
                try:
                    author_name = pi.author.get_full_name()
                except Exception:
                    pass
            images.append({
                'id': pi.id,
                'file_name': pi.file_name or (
                    os.path.basename(pi.image.name) if pi.image else ''
                ),
                'caption': pi.caption or '',
                'image_width': pi.image_width,
                'image_height': pi.image_height,
                'created_on': pi.datetime.isoformat() if pi.datetime else None,
                'author_id': pi.author_id,
                'author_name': author_name,
                'image_url': '/api/media/image/{0}'.format(pi.id),
            })
        problem_dict['images'] = images

        problems.append(problem_dict)

    # Problem relationships — always included
    relationships = []
    problem_ids = [p['id'] for p in problems]
    for rel in ProblemRelationship.objects.filter(source_id__in=problem_ids):
        relationships.append({
            'id': rel.id,
            'source_id': rel.source_id,
            'target_id': rel.target_id,
        })

    # Todos — always included (core data)
    #
    # The three child collections are prefetched: one query each for the whole
    # chart instead of three per todo. This block is sent on EVERY call
    # whatever `sections` asks for, so the per-todo queries were most of the
    # endpoint's latency — a week of production requests fits ~2.9 ms per
    # query, and a chart with 229 todos spent ~2 s here (2026-10-06).
    #
    # Keep the loop reading ONLY the prefetched lists and `labels.all()`: a
    # `.filter()` or `.order_by()` on a related manager inside the loop
    # silently bypasses the prefetch and brings the per-todo query back.
    # Members are ordered by id — the order the unordered per-todo query
    # returned in practice (index order), now stated rather than assumed.
    # Comments keep newest-first; `id` breaks ties between comments saved in
    # the same second the way the per-todo query did, so the JSON is
    # byte-identical to the pre-prefetch serializer (checked on 40 charts).
    todos = []
    todo_qs = ToDo.objects.filter(patient=patient_user).order_by('order').prefetch_related(
        Prefetch(
            'taggedtodoorder_set',
            queryset=TaggedToDoOrder.objects.select_related('user', 'user__profile').order_by('id'),
            to_attr='prefetched_members',
        ),
        'labels',
        Prefetch(
            'comments',
            queryset=ToDoComment.objects.select_related('user').order_by('-datetime', 'id'),
            to_attr='prefetched_comments',
        ),
        Prefetch(
            'extra_problem_links',
            queryset=TodoProblem.objects.order_by('id'),
            to_attr='prefetched_extra_problems',
        ),
    )
    for t in todo_qs:
        members = []
        for tto in t.prefetched_members:
            user_name = ''
            role = ''
            if tto.user:
                try:
                    user_name = tto.user.get_full_name()
                except Exception:
                    pass
                if hasattr(tto.user, 'profile'):
                    try:
                        role = tto.user.profile.role
                    except Exception:
                        pass
            members.append({
                'id': tto.id,
                'user_id': tto.user_id,
                'username': tto.user.username if tto.user else '',
                'user_name': user_name,
                'role': role,
                'status': tto.status,
                'created_on': tto.created_on.isoformat() if tto.created_on else None,
            })
        todos.append({
            'id': t.id,
            'todo': t.todo or '',
            'accomplished': t.accomplished,
            'accomplished_at': t.accomplished_at.isoformat() if t.accomplished_at else None,
            'due_date': t.due_date.isoformat() if t.due_date else None,
            'problem_id': t.problem_id if t.problem_id else None,
            # The problems this order is ALSO for (`TodoProblem`), home
            # excluded. Always present: an absent key means an older server
            # to the app, which then leaves its local links alone.
            'extra_problem_ids': [
                x.problem_id for x in t.prefetched_extra_problems
                if x.problem_id != t.problem_id
            ],
            'order': t.order,
            'created_on': t.created_on.isoformat() if t.created_on else None,
            'labels': [{'id': l.id, 'name': l.name or '', 'css_class': l.css_class or ''} for l in t.labels.all()],
            'comments': [],
        })
        for c in t.prefetched_comments:
            c_user_name = ''
            if c.user:
                try:
                    c_user_name = c.user.get_full_name()
                except Exception:
                    pass
            todos[-1]['comments'].append({
                'id': c.id,
                'comment': c.comment or '',
                'user_id': c.user_id,
                'user_name': c_user_name,
                'datetime': c.datetime.isoformat() if c.datetime else None,
            })
        todos[-1]['members'] = members

    # Observations — included if no sections filter or 'observations' requested
    observations = []
    if not requested_sections or 'observations' in requested_sections:
        for obs in Observation.objects.filter(subject=patient_user):
            components = []
            for comp in ObservationComponent.objects.filter(observation=obs):
                values_qs = ObservationValue.objects.filter(component=comp).select_related('author').annotate(
                    sort_date=Coalesce('effective_datetime', 'created_on')
                ).order_by('-sort_date')[:max_obs_values]
                values = []
                for val in values_qs:
                    author_name = ''
                    if val.author:
                        try:
                            author_name = val.author.get_full_name()
                        except Exception:
                            pass
                    values.append({
                        'id': val.id,
                        'value_quantity': str(val.value_quantity) if val.value_quantity is not None else None,
                        'effective_datetime': val.effective_datetime.isoformat() if val.effective_datetime else None,
                        'author_name': author_name,
                    })
                components.append({
                    'id': comp.id,
                    'name': comp.name or '',
                    'component_code': comp.component_code or '',
                    'values': values,
                })

            # Get unit from observation_units
            unit = ''
            obs_units = obs.observation_units.filter(is_used=True).first()
            if obs_units:
                unit = obs_units.value_unit or ''

            observations.append({
                'id': obs.id,
                'name': obs.name or '',
                'code': obs.code or '',
                'color': obs.color or '',
                'graph': obs.graph or 'Line',
                'comments': obs.comments or '',
                'unit': unit,
                'components': components,
            })

    # Readings deleted through the mobile API, from the audit table. The
    # value rows are hard-deleted, so absence from `observations` can't be
    # the signal — that list is capped at max_obs_values per component, and a
    # missing row is indistinguishable from an old one. Same gate as
    # `observations`; a client that doesn't see the key prunes nothing.
    deleted_value_ids = []
    if not requested_sections or 'observations' in requested_sections:
        deleted_value_ids = list(
            ObservationValueAudit.objects.filter(
                patient=patient_user, action=ObservationValueAudit.ACTION_DELETED,
            ).values_list('value_id_snapshot', flat=True)
        )

    # Observation pins to problems
    pins = []
    if not requested_sections or 'observations' in requested_sections:
        obs_ids = [o['id'] for o in observations]
        for pin in ObservationPinToProblem.objects.filter(observation_id__in=obs_ids):
            pins.append({
                'id': pin.id,
                'observation_id': pin.observation_id,
                'problem_id': pin.problem_id,
            })

    # Encounters — included if no sections filter or 'encounters' requested
    encounters = []
    if not requested_sections or 'encounters' in requested_sections:
        encounter_qs = (
            Encounter.objects.filter(patient=patient_user)
            .select_related('physician')
            .prefetch_related(
                'encounter_events',
                'encounter_problem_records',
                'encounter_todo_records',
                'encounterobservationvalue_set',
            )
            .order_by('-starttime')
        )
        if since:
            encounter_qs = encounter_qs.filter(starttime__gte=since)

        for enc in encounter_qs:
            events = []
            for ev in enc.encounter_events.order_by('datetime'):
                offset_seconds = max(0, int((ev.datetime - enc.starttime).total_seconds()))
                offset_minutes = offset_seconds // 60
                offset_secs = offset_seconds % 60

                events.append({
                    'id': ev.id,
                    'client_uuid': str(ev.client_uuid) if ev.client_uuid else None,
                    'datetime': ev.datetime.isoformat(),
                    'summary': _strip_html(ev.summary),
                    'offset_string': f"{offset_minutes:02d}:{offset_secs:02d}",
                    'is_favorite': ev.is_favorite,
                    'favorite_name': ev.name_favorite or '',
                })

            # Null-guarded: prod carried orphaned join rows with a NULL id
            # (MySQL constraint drift — the model says null=False but the
            # legacy column allowed NULL). One null element made the entire
            # patient_full payload undecodable on iOS (non-optional [Int]),
            # taking the whole chart down (2026-07-22 incident). Migration
            # 0183 cleans the rows and adds the DB-level NOT NULL; these
            # guards are defense-in-depth for any residual drift.
            enc_problem_ids = [
                r.problem_id for r in enc.encounter_problem_records.all()
                if r.problem_id is not None
            ]
            enc_todo_ids = [
                r.todo_id for r in enc.encounter_todo_records.all()
                if r.todo_id is not None
            ]
            enc_obs_value_ids = [
                r.observation_value_id for r in enc.encounterobservationvalue_set.all()
                if r.observation_value_id is not None
            ]

            physician_name = ''
            if enc.physician:
                physician_name = enc.physician.get_full_name() or enc.physician.username

            encounters.append({
                'id': enc.id,
                'client_uuid': str(enc.client_uuid) if enc.client_uuid else None,
                'physician_id': enc.physician_id,
                'physician_name': physician_name,
                'start_time': enc.starttime.isoformat(),
                'stop_time': enc.stoptime.isoformat() if enc.stoptime else None,
                'audio_path': str(enc.audio) if enc.audio else '',
                'audio_end_offset': enc.audio_end_offset,
                'note': enc.note or '',
                'transcript': enc.transcript or '',
                'recorder_status': enc.recorder_status,
                'events': events,
                'problem_ids': enc_problem_ids,
                'todo_ids': enc_todo_ids,
                'observation_value_ids': enc_obs_value_ids,
            })

    # Documents — included if no sections filter or 'documents' requested
    documents = []
    if not requested_sections or 'documents' in requested_sections:
        patient_docs = list(
            Document.objects.filter(patient=patient_user).select_related('author').prefetch_related('labels')
        )

        # Link ids in TWO bulk queries grouped in Python (2026-08-12), not
        # two queries per document — the per-doc pair added ~2 DB round
        # trips per document to the section (the same N+1 class as the
        # per-row GCS stat fixed below). problem_id/todo_id null-excluded —
        # same constraint-drift guard as the encounter id arrays above (iOS
        # decodes these as non-optional [Int]; one null kills the payload).
        doc_ids = [d.id for d in patient_docs]
        problem_ids_by_doc = {}
        todo_ids_by_doc = {}
        if doc_ids:
            for d_id, p_id in DocumentProblem.objects.filter(
                document_id__in=doc_ids, problem_id__isnull=False
            ).values_list('document_id', 'problem_id'):
                problem_ids_by_doc.setdefault(d_id, []).append(p_id)
            for d_id, t_id in DocumentTodo.objects.filter(
                document_id__in=doc_ids, todo_id__isnull=False
            ).values_list('document_id', 'todo_id'):
                todo_ids_by_doc.setdefault(d_id, []).append(t_id)

        for doc in patient_docs:
            # Stored column, NOT doc.document.size — the per-row GCS stat
            # made this loop scale at ~24ms/document (1.5–7.7s sections in
            # prod). See _document_file_size for the NULL-fallback contract.
            doc_size = _document_file_size(doc)

            author_name = ''
            if doc.author:
                author_name = doc.author.get_full_name() or doc.author.username

            doc_labels = [{'id': l.id, 'name': l.name or '', 'css_class': l.css_class or ''} for l in doc.labels.all()]

            documents.append({
                'id': doc.id,
                'document_name': doc.document_name or '',
                'file_name': doc.filename() if doc.document else '',
                'file_extension': doc.file_extension_lower() if doc.document else '',
                'mime_type': doc.file_mime_type() if doc.document else '',
                'file_size': doc_size,
                'file_path': str(doc.document) if doc.document else '',
                'author_name': author_name,
                'created_on': doc.created_on.isoformat() if doc.created_on else None,
                # .get with [] default: the keys are ALWAYS emitted — a
                # missing key (unlike a garbage element) fails the whole
                # patient_full decode on iOS.
                'problem_ids': problem_ids_by_doc.get(doc.id, []),
                'todo_ids': todo_ids_by_doc.get(doc.id, []),
                'labels': doc_labels,
            })

    # Activity logs
    problem_activities = []
    for pa in ProblemActivity.objects.filter(problem_id__in=problem_ids).select_related('author').order_by('-created_on'):
        pa_author_name = ''
        if pa.author_id:
            try:
                pa_author_name = pa.author.get_full_name() if pa.author else ''
            except Exception:
                pass
        problem_activities.append({
            'id': pa.id,
            'problem_id': pa.problem_id,
            'author_name': pa_author_name,
            'activity': pa.activity or '',
            'is_input_type': pa.is_input_type,
            'is_output_type': pa.is_output_type,
            'created_on': pa.created_on.isoformat() if pa.created_on else None,
        })

    todo_ids_list = [t['id'] for t in todos]
    todo_activities = []
    for ta in TodoActivity.objects.filter(todo_id__in=todo_ids_list).select_related('author').order_by('-created_on'):
        ta_author_name = ''
        if ta.author_id:
            try:
                ta_author_name = ta.author.get_full_name() if ta.author else ''
            except Exception:
                pass
        todo_activities.append({
            'id': ta.id,
            'todo_id': ta.todo_id,
            'author_name': ta_author_name,
            'activity': ta.activity or '',
            'created_on': ta.created_on.isoformat() if ta.created_on else None,
        })

    return JsonResponse({
        'success': True,
        'server_time': _iso_z(server_time),
        'chart_changed_at': _iso_z(chart_changed_at) if chart_changed_at else None,
        'patient': patient,
        'problems': problems,
        'relationships': relationships,
        'todos': todos,
        'observations': observations,
        'observation_pins': pins,
        'deleted_observation_value_ids': deleted_value_ids,
        'encounters': encounters,
        'documents': documents,
        'problem_activities': problem_activities,
        'todo_activities': todo_activities,
    })


@csrf_exempt
@login_required
def mobile_encounter_audio(request, encounter_id):
    """GET -> stream the audio file for an encounter.

    PR-2 (2026-06-08) added the `_assert_patient_access` gate. Before this
    patch, any authenticated user could fetch any encounter's audio by
    guessing the ID (classic IDOR — PHI leak). The gate matches the
    role-by-role visibility in `mobile_patients`. Do NOT remove without
    coordinating with the PHI policy in CLAUDE.md.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    try:
        enc = Encounter.objects.get(id=encounter_id)
    except Encounter.DoesNotExist:
        return JsonResponse({'error': 'Encounter not found'}, status=404)

    if not _assert_patient_access(request.user, enc.patient_id):
        # Uniform 404 — don't leak the encounter's existence to an
        # unauthorized caller.
        return JsonResponse({'error': 'Encounter not found'}, status=404)

    if not enc.audio:
        return JsonResponse({'error': 'No audio file'}, status=404)

    mime_type, _ = mimetypes.guess_type(enc.audio.name)
    # A row can name an object the bucket does not have — legacy rows whose
    # file was never migrated, or one deleted out from under the record. Both
    # `.open()` and `.size` raise for those, and letting that become a 500 is
    # wrong twice over: the file genuinely is NOT FOUND, and a 5xx tells a
    # client "try again later" about something no amount of later will fix.
    # The bulk transcription pass proved the cost — it read three such rows as
    # a network outage and sat backing off against them (2026-09-20).
    try:
        size = enc.audio.size
    except Exception as exc:
        logging.getLogger('smallbrain.encounter_audio').warning(json.dumps({
            'event': 'audio_object_missing',
            'encounter_id': enc.id,
            'patient_id': enc.patient_id,
            'audio_name': enc.audio.name,
            'error': type(exc).__name__,
        }))
        return JsonResponse({'error': 'No audio file'}, status=404)

    # Anything Cloud Run cannot relay is handed over as a signed URL instead.
    #
    # Cloud Run caps a NON-STREAMED response at 32 MiB and answers 500 when it
    # is exceeded — while Django logs a perfectly good 200, which is why this
    # was invisible until the sizes were compared. Measured 2026-09-20: every
    # failing download was >= 32.1 MiB and every succeeding one <= 10.5 MiB,
    # and ~9.8% of the untranscribed backlog (~1,600 visits) is over the line.
    # Those are the LONG visits, so the ones most worth having.
    #
    # The access gate above still decides; the redirect only moves the bytes
    # off a 1-CPU container that would otherwise relay 347 GB. The URL is
    # short-lived and names one object.
    if size > _AUDIO_REDIRECT_THRESHOLD:
        signed = _signed_media_url(enc.audio)
        if signed:
            return HttpResponseRedirect(signed)
        # Signing unavailable (permissions, a non-GCS storage in dev): fall
        # through and try to serve it, which is no worse than before.

    try:
        handle = enc.audio.open('rb')
    except Exception as exc:
        logging.getLogger('smallbrain.encounter_audio').warning(json.dumps({
            'event': 'audio_object_missing',
            'encounter_id': enc.id,
            'patient_id': enc.patient_id,
            'audio_name': enc.audio.name,
            'error': type(exc).__name__,
        }))
        return JsonResponse({'error': 'No audio file'}, status=404)

    response = FileResponse(handle, content_type=mime_type or 'audio/mpeg')
    response['Content-Length'] = size
    response['Content-Disposition'] = (
        'inline; filename="%s"' % os.path.basename(enc.audio.name)
    )
    return response


@csrf_exempt
@login_required
def mobile_document_file(request, document_id):
    """GET -> stream the file for a document.

    PR-2 (2026-06-08) added the `_assert_patient_access` gate AND an
    explicit deny for orphaned documents (patient=None). Before this
    patch, any authenticated user could fetch any document's binary by
    guessing the ID. Orphan policy is "fail closed" per the PHI policy
    in CLAUDE.md — if the document has no patient context, no provider
    can prove a clinical right to view it.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    try:
        doc = Document.objects.get(id=document_id)
    except Document.DoesNotExist:
        return JsonResponse({'error': 'Document not found'}, status=404)

    # If it's assigned to a patient, assert patient access.
    # If it's in the Office list (2026-11-18), any staff member may read it.
    # If it's an unassigned document (patient=None, team!=None), assert team access.
    # Otherwise (true orphan), deny.
    from emr.models import OfficeDocument
    if doc.patient_id is not None:
        if not _assert_patient_access(request.user, doc.patient_id):
            return JsonResponse({'error': 'Document not found'}, status=404)
    elif OfficeDocument.objects.filter(document_id=doc.id).exists():
        if not _fax_caller_is_staff(request.user):
            return JsonResponse({'error': 'Document not found'}, status=404)
    elif doc.team_id is not None:
        if not _assert_team_access(request.user, doc.team_id):
            return JsonResponse({'error': 'Document not found'}, status=404)
    else:
        return JsonResponse({'error': 'Document not found'}, status=404)

    if not doc.document:
        return JsonResponse({'error': 'No file attached'}, status=404)

    mime_type = doc.file_mime_type() or 'application/octet-stream'
    response = FileResponse(
        doc.document.open('rb'),
        content_type=mime_type,
    )
    response['Content-Length'] = doc.document.size
    response['Content-Disposition'] = (
        'inline; filename="%s"' % doc.filename()
    )
    return response


@csrf_exempt
@login_required
def mobile_image_file(request, image_id):
    """GET -> stream the binary for a PatientImage.

    New in PR-2 (2026-06-08). Gated by `_assert_patient_access` from the
    start — clinical photos are PHI and the previous audio/document proxies
    leaking by missing RBAC is exactly the trap we're not repeating here.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    try:
        img = PatientImage.objects.get(id=image_id)
    except PatientImage.DoesNotExist:
        return JsonResponse({'error': 'Image not found'}, status=404)

    if not _assert_patient_access(request.user, img.patient_id):
        # Uniform 404 with the not-found path so callers can't enumerate
        # other clinics' image IDs.
        return JsonResponse({'error': 'Image not found'}, status=404)

    if not img.image:
        return JsonResponse({'error': 'No image file'}, status=404)

    mime_type, _ = mimetypes.guess_type(img.image.name)
    response = FileResponse(
        img.image.open('rb'),
        content_type=mime_type or 'image/jpeg',
    )
    response['Content-Length'] = img.image.size
    response['Content-Disposition'] = (
        'inline; filename="%s"' % os.path.basename(img.image.name)
    )
    return response


_ENCOUNTER_LINKS_LOGGER = logging.getLogger('smallbrain.encounter_links')


def _valid_encounter_link_ids(encounter, requested, queryset, kind):
    """Return the subset of `requested` ids that exist AND belong to the
    encounter's patient, logging whatever gets dropped.

    A stale id here is normal operation, not garbage input: another machine
    can delete a reading/todo/problem between this client's last pull and its
    encounter push, and the client has no deletion signal to learn from.
    Before this filter existed, one stale ObservationValue id made the
    bulk_create below raise an FK IntegrityError and 500 the whole PATCH —
    throwing away the transcript, the event timeline, and every link with it
    (2026-08-10, encounter 21526: two BP values deleted by another machine
    78 seconds before the encounter stopped).

    A cross-patient id is a client bug (chart actions taken during another
    patient's active encounter used to link to it — fixed client-side the
    same day), but the server must never persist one regardless of client
    version: that shape staples one patient's orders onto another patient's
    visit record.
    """
    if not requested:
        return []
    valid = list(queryset.filter(id__in=requested).values_list('id', flat=True))
    dropped = sorted(set(requested) - set(valid))
    if dropped:
        _ENCOUNTER_LINKS_LOGGER.info(json.dumps({
            'event': 'encounter_link_ids_dropped',
            'encounter_id': encounter.id,
            'patient_id': encounter.patient_id,
            'kind': kind,
            'dropped_ids': dropped,
            'kept_count': len(valid),
        }))
    return valid


def _apply_encounter_relationships_and_events(encounter, body):
    """Apply problem_ids, todo_ids, observation_value_ids, events from body to encounter.

    Defensive partial semantics: only acts on keys PRESENT in body. Absent keys
    preserve existing state — protects against future clients that send a partial
    payload from accidentally wiping the encounter's relationships.

    Relationships use replace-by-snapshot: present key clears existing rows for
    THIS encounter and recreates from the list. macOS always sends the full set.
    Ids that don't exist (deleted elsewhere) or belong to a different patient
    are silently dropped — see `_valid_encounter_link_ids`. A dropped id must
    never fail the request: the transcript and events ride the same PATCH.

    Events use update_or_create keyed on client_uuid for idempotent retry. Returns
    a list of {sync_id, id} dicts for every event the body touched (new or
    updated), so macOS can map server IDs back to its local EncounterEvent rows.
    """
    from django.utils.dateparse import parse_datetime

    event_mappings = []

    if 'problem_ids' in body:
        problem_ids = _valid_encounter_link_ids(
            encounter,
            [int(pid) for pid in body['problem_ids'] or []],
            Problem.objects.filter(patient_id=encounter.patient_id),
            'problem',
        )
        EncounterProblemRecord.objects.filter(encounter=encounter).delete()
        if problem_ids:
            EncounterProblemRecord.objects.bulk_create([
                EncounterProblemRecord(encounter=encounter, problem_id=pid)
                for pid in problem_ids
            ])

    if 'todo_ids' in body:
        todo_ids = _valid_encounter_link_ids(
            encounter,
            [int(tid) for tid in body['todo_ids'] or []],
            ToDo.objects.filter(patient_id=encounter.patient_id),
            'todo',
        )
        EncounterTodoRecord.objects.filter(encounter=encounter).delete()
        if todo_ids:
            EncounterTodoRecord.objects.bulk_create([
                EncounterTodoRecord(encounter=encounter, todo_id=tid)
                for tid in todo_ids
            ])

    if 'observation_value_ids' in body:
        ov_ids = _valid_encounter_link_ids(
            encounter,
            [int(vid) for vid in body['observation_value_ids'] or []],
            ObservationValue.objects.filter(
                component__observation__subject_id=encounter.patient_id),
            'observation_value',
        )
        EncounterObservationValue.objects.filter(encounter=encounter).delete()
        if ov_ids:
            EncounterObservationValue.objects.bulk_create([
                EncounterObservationValue(encounter=encounter, observation_value_id=vid)
                for vid in ov_ids
            ])

    if 'events' in body:
        for event_data in body['events'] or []:
            client_uuid = event_data.get('client_uuid')
            if not client_uuid:
                # Events without a client_uuid can't be safely deduped on retry,
                # so we skip them. macOS always sets syncID at init.
                continue
            defaults = {
                'encounter': encounter,
                'summary': event_data.get('summary', '') or '',
                'is_favorite': bool(event_data.get('is_favorite', False)),
                'name_favorite': event_data.get('favorite_name'),
            }
            dt_str = event_data.get('datetime')
            parsed_dt = parse_datetime(dt_str) if dt_str else None
            if parsed_dt:
                defaults['timestamp'] = parsed_dt
            if _key_held_by_another_chart(
                    EncounterEvent, client_uuid, encounter.patient_id,
                    'encounter__patient_id'):
                # Not this chart's event: never moved here, never rewritten.
                continue
            ev, _ = EncounterEvent.objects.update_or_create(
                client_uuid=client_uuid,
                defaults=defaults,
            )
            # Override the model's auto_now_add `datetime` field with the
            # client's actual event-creation time. Without this, every event
            # in a single PATCH batch gets stamped with near-identical server
            # times, and the serializer's offset_string computation
            # (datetime - encounter.starttime) collapses to the same value
            # for every event in the batch.
            if parsed_dt:
                EncounterEvent.objects.filter(id=ev.id).update(datetime=parsed_dt)
            event_mappings.append({'sync_id': str(client_uuid), 'id': ev.id})

    return event_mappings


@csrf_exempt
@login_required
@requires_patient_access
@transaction.atomic
@touches_patient_stamp
def mobile_upload_encounter_audio(request, patient_id):
    """POST multipart: create-or-find Encounter by client_uuid, upload audio file.

    Idempotent: a retry with the same client_uuid updates the existing row
    rather than creating a duplicate. Also accepts relationship + events fields
    via form-data for clients that bundle everything in the upload (macOS
    currently sends them via the follow-up PATCH; this is here for future use).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.contrib.auth.models import User
    from django.utils.dateparse import parse_datetime

    try:
        patient_user = User.objects.get(id=patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    audio_file = request.FILES.get('file')
    if not audio_file:
        return JsonResponse({'error': 'No audio file provided'}, status=400)

    client_uuid = request.POST.get('client_uuid') or None
    note = request.POST.get('note', '')
    recorder_status = int(request.POST.get('recorder_status', 2))

    defaults = {
        'physician': request.user,
        'patient': patient_user,
        'audio': audio_file,
        'note': note,
        'recorder_status': recorder_status,
    }
    stop_time = request.POST.get('stop_time')
    if stop_time:
        defaults['stoptime'] = parse_datetime(stop_time)

    if client_uuid:
        if _key_held_by_another_chart(Encounter, client_uuid, patient_id, 'patient_id'):
            return JsonResponse({'error': 'client_uuid_reused'}, status=409)
        enc, created = Encounter.objects.update_or_create(
            client_uuid=client_uuid,
            defaults=defaults,
        )
        if not created:
            # A retried upload replaced the audio. Any timing row (or a
            # `no_audio` verdict) described the file that was there before.
            _drop_transcript_timing(enc, 'audio_replaced')
    else:
        # Legacy clients without client_uuid still get a fresh row.
        enc = Encounter.objects.create(**defaults)

    start_time = request.POST.get('start_time')
    if start_time:
        parsed = parse_datetime(start_time)
        if parsed:
            Encounter.objects.filter(id=enc.id).update(starttime=parsed)

    return JsonResponse({'success': True, 'id': enc.id})


@csrf_exempt
@login_required
@requires_patient_access
@transaction.atomic
@touches_patient_stamp
def mobile_create_encounter(request, patient_id):
    """POST {client_uuid?, start_time?, stop_time?, note?, transcript?,
    recorder_status?, problem_ids?, todo_ids?, observation_value_ids?, events?}
    -> create-or-find text-only Encounter.

    Audio-bearing encounters use mobile_upload_encounter_audio. This is the
    text-only / events-only path for when macOS has audio recording disabled.
    Idempotent via client_uuid. Events are matched + deduped by their own
    client_uuid; response includes the sync_id → server_id mapping so macOS can
    set EncounterEvent.remoteID locally.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.contrib.auth.models import User
    from django.utils.dateparse import parse_datetime

    try:
        patient_user = User.objects.get(id=patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    body = _parse_body(request)
    client_uuid = body.get('client_uuid') or None

    defaults = {
        'physician': request.user,
        'patient': patient_user,
        'note': body.get('note', '') or '',
        'transcript': body.get('transcript', '') or '',
        'recorder_status': int(body.get('recorder_status', 2)),
    }
    stop_time = body.get('stop_time')
    if stop_time:
        defaults['stoptime'] = parse_datetime(stop_time)

    if client_uuid:
        if _key_held_by_another_chart(Encounter, client_uuid, patient_id, 'patient_id'):
            return JsonResponse({'error': 'client_uuid_reused'}, status=409)
        enc, _ = Encounter.objects.update_or_create(
            client_uuid=client_uuid,
            defaults=defaults,
        )
    else:
        enc = Encounter.objects.create(**defaults)

    start_time = body.get('start_time')
    if start_time:
        parsed = parse_datetime(start_time)
        if parsed:
            Encounter.objects.filter(id=enc.id).update(starttime=parsed)

    event_mappings = _apply_encounter_relationships_and_events(enc, body)

    return JsonResponse({'success': True, 'id': enc.id, 'events': event_mappings})


@csrf_exempt
@login_required
@requires_patient_access
@transaction.atomic
@touches_patient_stamp
def mobile_update_encounter(request, patient_id, encounter_id):
    """PATCH {note?, transcript?, recorder_status?, stop_time?, audio_end_offset?,
    problem_ids?, todo_ids?, observation_value_ids?, events?} — partial update.

    Defensive partial semantics: only keys PRESENT in the body are applied.
    Absent relationship keys preserve existing rows (so omitting problem_ids
    does NOT wipe linked problems). Events: each is upserted by client_uuid;
    response carries the sync_id → server_id mapping for new events.

    `audio_end_offset` (seconds from the start of the audio, or null to clear)
    is the logical end of a recording whose tail is not part of the visit —
    see Encounter.audio_end_offset. It is the ONE field here restricted to the
    recording physician: it changes what every other clinician sees and hears
    of the visit, so a colleague may not silently shorten someone else's
    recording. The gate fires only on an actual CHANGE, because a non-owner
    legitimately PATCHes this encounter for other reasons (the ⌃O transcript
    backfill runs on whichever Mac asked for it) and may echo the field back
    unchanged; failing those would break transcript sharing. Clients only send
    the key when their own user is the recording physician, so this is the
    belt to the client's braces.
    """
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH required'}, status=405)

    try:
        enc = Encounter.objects.get(id=encounter_id, patient_id=patient_id)
    except Encounter.DoesNotExist:
        return JsonResponse({'error': 'Encounter not found'}, status=404)

    from django.utils.dateparse import parse_datetime

    body = _parse_body(request)
    if 'note' in body:
        enc.note = body['note'] or ''
    if 'transcript' in body:
        new_transcript = body['transcript'] or ''
        if new_transcript != enc.transcript:
            # Word timings are only true of the transcript they were made
            # with. This write knows nothing about them, so they go; the
            # visit returns to the untimed list and is timed again.
            _drop_transcript_timing(enc, 'transcript_changed')
        enc.transcript = new_transcript
    if 'recorder_status' in body and body['recorder_status'] is not None:
        enc.recorder_status = int(body['recorder_status'])
    if 'stop_time' in body:
        enc.stoptime = parse_datetime(body['stop_time']) if body['stop_time'] else None
    if 'audio_end_offset' in body:
        raw = body['audio_end_offset']
        if raw is None:
            new_offset = None
        else:
            try:
                new_offset = float(raw)
            except (TypeError, ValueError):
                return JsonResponse(
                    {'error': 'audio_end_offset must be a number or null'}, status=400
                )
            if new_offset < 0:
                return JsonResponse(
                    {'error': 'audio_end_offset must not be negative'}, status=400
                )
        if new_offset != enc.audio_end_offset:
            if request.user.id != enc.physician_id:
                return JsonResponse(
                    {
                        'error': 'audio_end_offset_forbidden',
                        'detail': 'Only the physician who recorded this encounter '
                                  'can change where it ends.',
                    },
                    status=403,
                )
            logging.getLogger('smallbrain.encounter_audio').info(json.dumps({
                'event': 'audio_end_offset_changed',
                'encounter_id': enc.id,
                'patient_id': enc.patient_id,
                'editor_id': request.user.id,
                'from': enc.audio_end_offset,
                'to': new_offset,
            }))
            enc.audio_end_offset = new_offset
            # Timings made under the old mark describe words the new mark
            # may have cut off (or leave out words it has let back in).
            _drop_transcript_timing(enc, 'audio_end_offset_changed')
    enc.save()

    event_mappings = _apply_encounter_relationships_and_events(enc, body)

    return JsonResponse({'success': True, 'events': event_mappings})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_upload_document(request, patient_id):
    """POST multipart: create document record + upload file.

    PR-4 (2026-06-08) added the `_assert_patient_access` gate. Before this
    patch, any authenticated user could upload to any patient by guessing the
    id (same IDOR family as the audio/document/image read proxies — closed
    in PR-2 SEC-FIX `f0be8d93`). Do NOT remove without coordinating with the
    PHI policy in CLAUDE.md.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        # Uniform 404 — don't leak the patient's existence to an unauthorized
        # caller (same shape as the read proxies).
        return JsonResponse({'error': 'Patient not found'}, status=404)

    from django.contrib.auth.models import User

    try:
        patient_user = User.objects.get(id=patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    doc_file = request.FILES.get('file')
    if not doc_file:
        return JsonResponse({'error': 'No file provided'}, status=400)

    client_uuid = request.POST.get('client_uuid')
    if not client_uuid:
        # Required so retries can no-op rather than create duplicate rows.
        # Matches the contract from mobile_upload_encounter_audio and
        # mobile_upload_problem_image (PR-2). Pre-PR-4 clients that don't
        # send this will start failing — coordinated with the macOS rollout
        # of the matching `Document.syncID.uuidString` body field.
        return JsonResponse({'error': 'client_uuid is required'}, status=400)

    document_name = request.POST.get('document_name', doc_file.name)

    doc, created = Document.objects.get_or_create(
        client_uuid=client_uuid,
        defaults={
            'document': doc_file,
            'document_name': document_name,
            'author': request.user,
            'patient': patient_user,
            # In-memory upload size — free, and spares the list serializers
            # a per-row GCS stat later (see _document_file_size).
            'file_size': doc_file.size,
            # The name the file arrived under — the storage key is a random
            # uuid, so this is the only copy (see Document.original_file_name).
            'original_file_name': doc_file.name,
        },
    )

    if created:
        # At upload time the document has no DocumentProblem links yet
        # (link POSTs come from macOS afterwards). The audit fan-out helper
        # falls back to problem=None per the PR-3 / PR-4 routing decision,
        # landing the row on the patient-scope legal trail. Subsequent
        # link / unlink POSTs emit their own per-problem audit rows.
        _emit_document_audit(
            doc, request.user,
            f"Added document: {document_name}"
        )

    return JsonResponse({'success': True, 'id': doc.id, 'created': created})


def _emit_document_audit(document, user, activity):
    """Fan out a ProblemActivity row per problem the document is currently
    linked to. If the document has no problem links (orphaned or freshly
    uploaded), write a single `problem=None` row to maintain the patient-
    scope legal trail.

    Mirrors `_emit_observation_audit` from PR-3 (2026-06-08). The
    nullable-`problem` FK on ProblemActivity (migration `0173`) enables
    the unlinked case. Do NOT add new audit emission paths that bypass
    this helper — they will drift from the global timeline rule.
    """
    links = list(DocumentProblem.objects.filter(document=document).select_related('problem'))
    if links:
        for link in links:
            if link.problem is not None:
                add_problem_activity(link.problem, user, activity)
    else:
        add_problem_activity(None, user, activity)


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_delete_document(request, patient_id, document_id):
    """PATCH {document_name} -> rename; DELETE -> remove a Document + its
    GCS object + its link rows.

    DELETE is idempotent: a retried DELETE after a lost response returns
    200 even when the row is already gone. Matches the PR-1 / PR-2 / PR-3
    contract. Audit fan-out reflects the link state at deletion time —
    clinicians who reviewed the document via a specific problem will see
    the `Removed document: <name>` row on that problem's timeline.
    Orphaned documents (no links) land the row on the patient-scope
    timeline (`problem=None`).

    PATCH (2026-07-02) closes the rename gap: iOS renames used to be
    local-only mutations with no push path, so they never reached the
    server and left the row permanently dirty (the leaked-dirty Document
    class). Same-name PATCHes are treated as no-ops — success without an
    audit row — so a stale dirty flag re-pushing an unchanged name can't
    spam the timeline.
    """
    if request.method not in ('PATCH', 'POST', 'DELETE'):
        return JsonResponse({'error': 'PATCH or DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Document not found'}, status=404)

    try:
        doc = Document.objects.get(id=document_id, patient_id=patient_id)
    except Document.DoesNotExist:
        # Genuinely gone — retry-safe success for DELETE.
        if request.method == 'DELETE':
            return JsonResponse({'success': True})
        return JsonResponse({'error': 'Document not found'}, status=404)

    if request.method in ('PATCH', 'POST'):
        body = _parse_body(request)
        new_name = (body.get('document_name') or '').strip()
        if not new_name:
            return JsonResponse({'error': 'document_name is required'}, status=400)
        old_name = doc.document_name or ''
        if new_name == old_name:
            return JsonResponse({'success': True})
        doc.document_name = new_name
        doc.save(update_fields=['document_name'])
        _emit_document_audit(
            doc, request.user,
            f"Renamed document: {old_name or 'document'} -> {new_name}"
        )
        return JsonResponse({'success': True})

    document_name = doc.document_name or 'document'

    # Snapshot the linked-problem set BEFORE we wipe the rows; the audit
    # fan-out below needs to land on each problem the doc was linked to.
    linked_problems = list(
        DocumentProblem.objects.filter(document=doc).select_related('problem')
    )
    # Same for the todos it was attached to: each one's own log says the
    # document is gone (2026-10-09).
    linked_todos = list(
        DocumentTodo.objects.filter(document=doc).select_related('todo')
    )

    # The document is HELD, not destroyed (2026-12-05, emr.document_trash):
    # it leaves the chart with its links exactly as a delete always did, but
    # the row and every stored copy are kept so the person who deleted it
    # can undo it (`mobile_document_undo_delete`). It is purged for good
    # when they delete another document, or after the hold time.
    from emr import document_trash
    from emr.models import DeletedDocument
    with transaction.atomic():
        document_trash.trash(doc, request.user, DeletedDocument.CHART)

    audit_msg = f"Removed document: {document_name}"
    if linked_problems:
        for link in linked_problems:
            if link.problem is not None:
                add_problem_activity(link.problem, request.user, audit_msg)
    else:
        add_problem_activity(None, request.user, audit_msg)
    for link in linked_todos:
        if link.todo is not None:
            add_todo_activity(link.todo, request.user, audit_msg)

    return JsonResponse({'success': True})


# ---------------------------------------------------------------------------
# PR-5 (2026-06-11) — Shared unassigned documents pool.
#
# Per-team pool of PDFs awaiting assignment to a patient. Visible to all
# staff users who are members of the team via `PhysicianTeam`. Soft-claim
# concurrency: when a user opens a doc, server stamps `claimed_by` +
# `claimed_at`; auto-expires after `_UNASSIGNED_CLAIM_TTL_SECONDS` of no
# heartbeat (5 min). Heartbeat fires every 60s from the macOS detail view.
#
# On `assign`, the row UPDATEs in place: `patient` ← target, `team` ← NULL,
# `claimed_*` ← NULL. The GCS object stays at `documents/<uuid>.<ext>` (same
# path the standard upload uses) — access control is checked via the DB row,
# not the path.
# ---------------------------------------------------------------------------

_UNASSIGNED_CLAIM_TTL_SECONDS = 300  # 5 minutes
_UNASSIGNED_DOCS_LOGGER = logging.getLogger('smallbrain.unassigned_docs')


def _user_team_ids(user):
    """Returns the set of physician/team ids this user can access for the
    unassigned pool. Mirrors the role table in `_assert_patient_access`."""
    try:
        role = user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return set()

    if role == 'admin':
        # Admins see every team's pool. The list endpoint converts this
        # marker into a no-filter query.
        return None
    elif role == 'physician':
        # A physician IS their own team.
        return {user.id}
    elif role in ('secretary', 'mid-level', 'nurse'):
        return set(
            PhysicianTeam.objects.filter(member=user).values_list('physician_id', flat=True)
        )
    return set()


def _assert_team_access(user, team_id):
    """True if `user` may upload to / claim / assign / delete from team
    `team_id`'s unassigned pool. Same role table as `_assert_patient_access`,
    re-used for the unassigned-pool endpoints."""
    try:
        team_id = int(team_id)
    except (TypeError, ValueError):
        return False

    allowed = _user_team_ids(user)
    if allowed is None:  # admin
        return True
    return team_id in allowed


def _sweep_expired_claims():
    """Clear claims older than the TTL. Run inline on every list query —
    cheap UPDATE with a partial index on `claimed_at IS NOT NULL` would be
    ideal but the table is small enough today that a plain WHERE is fine."""
    from django.utils import timezone
    from datetime import timedelta
    cutoff = timezone.now() - timedelta(seconds=_UNASSIGNED_CLAIM_TTL_SECONDS)
    Document.objects.filter(
        patient__isnull=True,
        team__isnull=False,
        claimed_at__lt=cutoff,
    ).update(claimed_by=None, claimed_at=None)


def _unassigned_doc_dict(doc):
    """Serialize one unassigned-pool row for the list response. Mirrors the
    snake_case raw-dict pattern from `mobile_patients` etc."""
    author_name = ''
    if doc.author_id:
        try:
            author_name = f"{doc.author.first_name} {doc.author.last_name}".strip() or doc.author.username
        except Exception:
            pass

    claimed_by_name = ''
    if doc.claimed_by_id:
        try:
            claimed_by_name = f"{doc.claimed_by.first_name} {doc.claimed_by.last_name}".strip() or doc.claimed_by.username
        except Exception:
            pass

    return {
        'id': doc.id,
        'client_uuid': str(doc.client_uuid) if doc.client_uuid else None,
        'team_id': doc.team_id,
        'document_name': doc.document_name or '',
        'file_name': os.path.basename(doc.document.name) if doc.document else '',
        # What the file arrived as. `file_name` above is the uuid storage
        # key, which is why clients showing "was: <original>" under an
        # auto-named row need this instead. None for rows uploaded before
        # the column existed.
        'original_file_name': doc.original_file_name,
        'mime_type': doc.file_mime_type(),
        # Stored column, NOT doc.document.size — the per-row GCS stat made
        # the pool list ~2.3s at ~100 rows. See _document_file_size.
        'file_size': _document_file_size(doc),
        'author_id': doc.author_id,
        'author_name': author_name,
        'created_at': doc.created_on.isoformat() if doc.created_on else None,
        'claimed_by_id': doc.claimed_by_id,
        'claimed_by_name': claimed_by_name,
        'claimed_at': doc.claimed_at.isoformat() if doc.claimed_at else None,
        # Imported from the clinic line by emr.inbound_fax (2026-11-16):
        # 'ringcentral', when it was received, and RingCentral's page count.
        # None for a document uploaded from a Mac.
        **_inbound_fax_fields(doc),
    }


def _inbound_fax_fields(doc):
    from django.core.exceptions import ObjectDoesNotExist
    try:
        fax = doc.inbound_fax
    except ObjectDoesNotExist:
        fax = None
    if fax is None:
        return {'source': None, 'received_at': None, 'page_count': None}
    return {
        'source': 'ringcentral',
        'received_at': fax.received_at.isoformat() if fax.received_at else None,
        'page_count': fax.page_count,
    }


@csrf_exempt
@login_required
def mobile_upload_unassigned_document(request, team_id):
    """POST multipart -> create an unassigned-pool Document scoped to a team.

    Path mirrors `mobile_upload_document` shape: same `client_uuid`
    idempotency, same GCS path scheme (`documents/<uuid>.<ext>` via
    `set_document_path_uuid`). The only difference is `patient` stays NULL
    and `team` is set. Audit emission is deferred to the `assign` endpoint
    — there is no patient timeline to hang a row on while the doc is in
    the pool. Operational log on success for trail visibility.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_team_access(request.user, team_id):
        return JsonResponse({'error': 'Team not found'}, status=404)

    from django.contrib.auth.models import User

    try:
        team_user = User.objects.get(id=team_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Team not found'}, status=404)

    doc_file = request.FILES.get('file')
    if not doc_file:
        return JsonResponse({'error': 'No file provided'}, status=400)

    client_uuid = request.POST.get('client_uuid')
    if not client_uuid:
        return JsonResponse({'error': 'client_uuid is required'}, status=400)

    document_name = request.POST.get('document_name', doc_file.name)

    doc, created = Document.objects.get_or_create(
        client_uuid=client_uuid,
        defaults={
            'document': doc_file,
            'document_name': document_name,
            'author': request.user,
            'patient': None,
            'team': team_user,
            # In-memory upload size — free, and spares the pool list a
            # per-row GCS stat later (see _document_file_size).
            'file_size': doc_file.size,
            # The name the file arrived under. For a pool document this is
            # what the client's auto-namer replaced, when it named it before
            # upload (see Document.original_file_name).
            'original_file_name': doc_file.name,
        },
    )

    return JsonResponse({'success': True, 'id': doc.id, 'created': created})


@csrf_exempt
@login_required
def mobile_unassigned_documents_list(request):
    """GET -> merged unassigned-pool list across every team the caller is a
    member of. Admins see every team's pool. Sweeps expired claims first
    so the response reflects current claim state without requiring a
    background job."""
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    _sweep_expired_claims()

    allowed = _user_team_ids(request.user)
    # A document in the Office list (emr.OfficeDocument, 2026-11-18) is not
    # pool work: it is listed by apps.mobile_api.office instead. A fax still
    # in the retired `set_aside` state is left out until
    # `move_parked_faxes_to_office` moves it to Office.
    qs = Document.objects.filter(patient__isnull=True, team__isnull=False).exclude(
        office__isnull=False).exclude(review__state='set_aside')
    if allowed is None:
        pass  # admin: no further filter
    elif not allowed:
        return JsonResponse({'success': True, 'documents': []})
    else:
        qs = qs.filter(team_id__in=allowed)

    qs = qs.select_related('author', 'claimed_by', 'inbound_fax').order_by('-created_on')

    return JsonResponse({
        'success': True,
        'documents': [_unassigned_doc_dict(d) for d in qs],
    })


@csrf_exempt
@login_required
def mobile_unassigned_document_claim(request, document_id):
    """POST -> try to claim an unassigned doc. Returns 409 with the existing
    claimant if held by someone else. Idempotent: re-claiming a doc you
    already hold refreshes `claimed_at` (functionally the same as the
    heartbeat endpoint)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.utils import timezone
    from datetime import timedelta

    with transaction.atomic():
        try:
            # FOR UPDATE serializes concurrent claims on the same row.
            doc = Document.objects.select_for_update().get(
                id=document_id, patient__isnull=True, team__isnull=False,
            )
        except Document.DoesNotExist:
            return JsonResponse({'error': 'Document not found'}, status=404)

        if not _assert_team_access(request.user, doc.team_id):
            return JsonResponse({'error': 'Document not found'}, status=404)

        cutoff = timezone.now() - timedelta(seconds=_UNASSIGNED_CLAIM_TTL_SECONDS)
        held_by_other = (
            doc.claimed_by_id is not None
            and doc.claimed_by_id != request.user.id
            and doc.claimed_at is not None
            and doc.claimed_at >= cutoff
        )
        if held_by_other:
            return JsonResponse({
                'success': False,
                'reason': 'already_claimed',
                'claimed_by_id': doc.claimed_by_id,
                'claimed_by_name': (
                    f"{doc.claimed_by.first_name} {doc.claimed_by.last_name}".strip()
                    or doc.claimed_by.username
                ),
                'claimed_at': doc.claimed_at.isoformat() if doc.claimed_at else None,
            }, status=409)

        doc.claimed_by = request.user
        doc.claimed_at = timezone.now()
        doc.save(update_fields=['claimed_by', 'claimed_at'])

    return JsonResponse({'success': True, 'document': _unassigned_doc_dict(doc)})


@csrf_exempt
@login_required
def mobile_unassigned_document_claim_heartbeat(request, document_id):
    """POST -> refresh `claimed_at` if the caller is the current claimant.
    No-op (returns 409) if someone else holds the claim — the macOS detail
    view will see the 409 and dismiss itself."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.utils import timezone

    with transaction.atomic():
        try:
            doc = Document.objects.select_for_update().get(
                id=document_id, patient__isnull=True, team__isnull=False,
            )
        except Document.DoesNotExist:
            return JsonResponse({'error': 'Document not found'}, status=404)

        if not _assert_team_access(request.user, doc.team_id):
            return JsonResponse({'error': 'Document not found'}, status=404)

        if doc.claimed_by_id != request.user.id:
            return JsonResponse({
                'success': False,
                'reason': 'not_holder',
            }, status=409)

        doc.claimed_at = timezone.now()
        doc.save(update_fields=['claimed_at'])

    return JsonResponse({'success': True})


@csrf_exempt
@login_required
def mobile_unassigned_document_release(request, document_id):
    """POST -> clear the claim if held by the caller. Idempotent: returns
    success even if the claim has already lapsed or someone else holds it
    (releasing-what-you-don't-hold is a no-op from your perspective)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    with transaction.atomic():
        try:
            doc = Document.objects.select_for_update().get(
                id=document_id, patient__isnull=True, team__isnull=False,
            )
        except Document.DoesNotExist:
            return JsonResponse({'success': True})

        if doc.claimed_by_id == request.user.id:
            doc.claimed_by = None
            doc.claimed_at = None
            doc.save(update_fields=['claimed_by', 'claimed_at'])

    return JsonResponse({'success': True})


@csrf_exempt
@login_required
def mobile_unassigned_document_assign(request, document_id):
    """POST -> assign an unassigned doc to a patient. Body: `{patient_id,
    document_name?}`. Validates the caller currently holds the claim (or
    that the claim is unheld); validates the caller has access to the
    target patient; UPDATEs the row in place; emits the standard
    `Added document: <name>` audit on the patient timeline, preceded by
    `Renamed document: <old> -> <new>` when `document_name` changes it."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        body = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_patient_id = body.get('patient_id')
    if not target_patient_id:
        return JsonResponse({'error': 'patient_id required'}, status=400)

    if not _assert_patient_access(request.user, target_patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    from django.contrib.auth.models import User
    from django.utils import timezone
    from datetime import timedelta

    try:
        target_patient = User.objects.get(id=target_patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    with transaction.atomic():
        try:
            doc = Document.objects.select_for_update().get(
                id=document_id, patient__isnull=True, team__isnull=False,
            )
        except Document.DoesNotExist:
            return JsonResponse({'error': 'Document not found'}, status=404)

        if not _assert_team_access(request.user, doc.team_id):
            return JsonResponse({'error': 'Document not found'}, status=404)

        cutoff = timezone.now() - timedelta(seconds=_UNASSIGNED_CLAIM_TTL_SECONDS)
        held_by_other = (
            doc.claimed_by_id is not None
            and doc.claimed_by_id != request.user.id
            and doc.claimed_at is not None
            and doc.claimed_at >= cutoff
        )
        if held_by_other:
            return JsonResponse({
                'success': False,
                'reason': 'already_claimed',
                'claimed_by_id': doc.claimed_by_id,
            }, status=409)

        # A name typed on the unassigned screen reaches the server only
        # here — there is no rename endpoint for pool documents — so this is
        # where it has to be recorded. Before 2026-09-28 it was applied
        # silently, and a person replacing an auto-generated name left no
        # trace anywhere; renames on the document screen already did.
        new_name = body.get('document_name')
        renamed_from = None
        if new_name:
            if new_name != (doc.document_name or ''):
                renamed_from = doc.document_name or ''
            doc.document_name = new_name

        update_fields = [
            'patient', 'team', 'claimed_by', 'claimed_at', 'document_name',
        ]

        # Carry the client's extraction across the assign. The importing Mac
        # OCR'd this document at import time, but assign is exactly where its
        # local pool row is destroyed (hardDeleteLocalPoolDocument) and the
        # document re-arrives as a fresh row via the patient documents sync —
        # so text that isn't handed over here is simply lost, and the chart
        # pays a second OCR later. Optional: an assign that races extraction
        # just omits the key and the client fills it in afterwards via
        # mobile_document_text. Blank never clobbers existing text.
        incoming_text = storable_text(body.get('extracted_text'))
        if isinstance(incoming_text, str) and (
            incoming_text or not doc.extracted_text
        ):
            doc.extracted_text = incoming_text
            doc.extracted_text_at = timezone.now()
            raw_version = body.get('extracted_text_version')
            try:
                doc.extracted_text_version = (
                    int(raw_version) if raw_version not in (None, '') else None
                )
            except (TypeError, ValueError):
                doc.extracted_text_version = None
            update_fields += [
                'extracted_text', 'extracted_text_at', 'extracted_text_version',
            ]

        doc.patient = target_patient
        doc.team = None
        doc.claimed_by = None
        doc.claimed_at = None
        doc.save(update_fields=update_fields)

        # Same wording as the document-screen rename (mobile_delete_document)
        # so one query finds every rename, whichever screen it came from.
        # Emitted BEFORE the add: the rename happened in the pool, and the
        # timeline should read that way.
        if renamed_from is not None:
            _emit_document_audit(
                doc, request.user,
                f"Renamed document: {renamed_from or 'document'} -> {doc.document_name}",
            )
        _emit_document_audit(
            doc, request.user,
            f"Added document: {doc.document_name or 'document'}",
        )
        # Manual stamp: patient_id is in the body, not the URL, so the
        # touches_patient_stamp decorator can't cover this endpoint.
        touch_patient_stamp(int(target_patient_id))

    _UNASSIGNED_DOCS_LOGGER.info(json.dumps({
        'severity': 'INFO',
        'message': 'unassigned_document_assigned',
        'document_id': doc.id,
        'patient_id': int(target_patient_id),
        'actor_id': request.user.id,
        'serviceContext': {'service': 'smallbrain-api'},
    }))

    return JsonResponse({'success': True, 'id': doc.id})


@csrf_exempt
@login_required
def mobile_unassigned_document_delete(request, document_id):
    """DELETE -> delete an unassigned-pool document. It leaves the pool at
    once and is held so the person who deleted it can undo it
    (`emr.document_trash`, 2026-12-05); it is purged for good later.
    Allowed only when the doc is unclaimed or claimed by the caller. No
    patient timeline to audit to — operational log only.

    PATCH -> rename it (see `_rename_unassigned_document`)."""
    if request.method == 'PATCH':
        return _rename_unassigned_document(request, document_id)
    if request.method != 'DELETE':
        return JsonResponse({'error': 'DELETE required'}, status=405)

    from django.utils import timezone
    from datetime import timedelta

    with transaction.atomic():
        try:
            doc = Document.objects.select_for_update().get(
                id=document_id, patient__isnull=True, team__isnull=False,
            )
        except Document.DoesNotExist:
            return JsonResponse({'success': True})

        if not _assert_team_access(request.user, doc.team_id):
            return JsonResponse({'error': 'Document not found'}, status=404)

        cutoff = timezone.now() - timedelta(seconds=_UNASSIGNED_CLAIM_TTL_SECONDS)
        held_by_other = (
            doc.claimed_by_id is not None
            and doc.claimed_by_id != request.user.id
            and doc.claimed_at is not None
            and doc.claimed_at >= cutoff
        )
        if held_by_other:
            return JsonResponse({
                'success': False,
                'reason': 'already_claimed',
            }, status=409)

        snapshot_id = doc.id
        snapshot_team_id = doc.team_id
        # Held, not destroyed (2026-12-05): see `emr.document_trash`.
        from emr import document_trash
        from emr.models import DeletedDocument
        document_trash.trash(doc, request.user, DeletedDocument.POOL)

    _UNASSIGNED_DOCS_LOGGER.info(json.dumps({
        'severity': 'INFO',
        'message': 'unassigned_document_deleted',
        'document_id': snapshot_id,
        'team_id': snapshot_team_id,
        'actor_id': request.user.id,
        'serviceContext': {'service': 'smallbrain-api'},
    }))

    return JsonResponse({'success': True})


def _rename_unassigned_document(request, document_id):
    """PATCH {document_name, if_document_name?} -> rename a pool document.

    Added 2026-11-16 (inbound-fax plan phase 1): a fax imported from
    RingCentral arrives named "Fax from <sender>", and the Mac that first
    opens it may name it from its pages. Before this there was no way to
    rename a pool document after upload, so such a name could never reach the
    other Macs.

    `if_document_name` makes it compare-and-set: the rename happens only if
    the name is still that, so an automatic name can never replace one a
    person typed meanwhile. A mismatch answers 409 with the current name.
    No audit row (a pool document belongs to no chart yet); the change is
    logged on `smallbrain.unassigned_docs` without the names, which a person
    may have typed a patient into.
    """
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    name = (body.get('document_name') or '').strip()
    expected = body.get('if_document_name')
    if not name:
        return JsonResponse({'error': 'document_name is required'}, status=400)
    if len(name) > 255:
        return JsonResponse({'error': 'document_name is too long'}, status=400)

    with transaction.atomic():
        try:
            doc = Document.objects.select_for_update().get(
                id=document_id, patient__isnull=True, team__isnull=False)
        except Document.DoesNotExist:
            return JsonResponse({'error': 'Document not found'}, status=404)
        if not _assert_team_access(request.user, doc.team_id):
            return JsonResponse({'error': 'Document not found'}, status=404)
        if expected is not None and (doc.document_name or '') != expected:
            return JsonResponse({
                'success': False, 'reason': 'name_changed',
                'document_name': doc.document_name or '',
            }, status=409)
        if (doc.document_name or '') == name:
            return JsonResponse({'success': True, 'document_name': name, 'changed': False})
        doc.document_name = name
        doc.save(update_fields=['document_name'])
        team_id = doc.team_id

    _UNASSIGNED_DOCS_LOGGER.info(json.dumps({
        'severity': 'INFO',
        'message': 'unassigned_document_renamed',
        'document_id': int(document_id),
        'team_id': team_id,
        'actor_id': request.user.id,
        'compare_and_set': expected is not None,
        'serviceContext': {'service': 'smallbrain-api'},
    }))
    return JsonResponse({'success': True, 'document_name': name, 'changed': True})


@csrf_exempt
@login_required
def mobile_document_text(request, patient_id, document_id):
    """POST {extracted_text, extracted_text_version?} -> store the client's
    OCR/text-layer extraction for one document.

    Extraction runs client-side (Vision OCR is local, free, and scores
    ~0.97 on this fax corpus); this endpoint is only the shared store, so
    a document is extracted ONCE for the whole clinic instead of once per
    Mac per chart. Pages arrive joined by form feed — see
    `emr.Document.extracted_text`.

    NOT stamped, deliberately (ALLOWLIST in StampCoverageSweepTests). The
    text is excluded from patient_full by design, so a stamp bump would
    trigger a full pull that fetches nothing new — and a backfill pass
    would bump once per document, turning the poll into a pull storm on
    every other machine. Liveness comes from clients refetching
    `mobile_patient_document_texts` when a search runs, the same shape as
    the deliberately-unstamped My Story entry save.

    No audit row either: this is a derived index, not a clinical edit, and
    a per-document row would bury the real timeline during a backfill.

    Empty text is MEANINGFUL — "extracted, genuinely blank" (an unreadable
    fax) — and is stored so the page is not re-OCR'd forever. But an empty
    body never overwrites existing non-empty text: a failed extraction on
    one machine must not blank a good one from another.
    """
    from django.utils import timezone

    if request.method not in ('POST', 'PATCH'):
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Document not found'}, status=404)

    try:
        doc = Document.objects.get(id=document_id, patient_id=patient_id)
    except Document.DoesNotExist:
        return JsonResponse({'error': 'Document not found'}, status=404)

    body = _parse_body(request)
    if 'extracted_text' not in body:
        return JsonResponse({'error': 'extracted_text is required'}, status=400)

    text = body.get('extracted_text')
    if text is None:
        text = ''
    if not isinstance(text, str):
        return JsonResponse({'error': 'extracted_text must be a string'}, status=400)
    # An emoji read off a page made this save throw (emr.storable).
    text = storable_text(text)

    # Never let a blank result clobber a good one (see docstring).
    if text == '' and doc.extracted_text:
        return JsonResponse({
            'success': True, 'stored': False, 'reason': 'kept_existing_text',
        })

    raw_version = body.get('extracted_text_version')
    version = None
    if raw_version not in (None, ''):
        try:
            version = int(raw_version)
        except (TypeError, ValueError):
            return JsonResponse(
                {'error': 'extracted_text_version must be an integer'},
                status=400)
        if version < 0:
            return JsonResponse(
                {'error': 'extracted_text_version must be non-negative'},
                status=400)

    doc.extracted_text = text
    doc.extracted_text_at = timezone.now()
    doc.extracted_text_version = version
    doc.save(update_fields=[
        'extracted_text', 'extracted_text_at', 'extracted_text_version',
    ])

    return JsonResponse({
        'success': True,
        'stored': True,
        'characters': len(text),
        'extracted_text_at': _iso_z(doc.extracted_text_at),
    })


@csrf_exempt
@login_required
def mobile_patient_document_texts(request, patient_id):
    """GET ?since=<ISO8601> -> extracted text for this patient's documents.

    Returns only rows that HAVE been extracted; the client diffs this
    against the chart's document list (which it already has from
    patient_full) to decide what still needs extracting locally. `since`
    filters on `extracted_text_at` so a warm chart re-fetches almost
    nothing.

    This is the reason `extracted_text` is absent from patient_full: the
    payload is fetched only when a search actually runs, instead of riding
    every chart open.
    """
    from django.utils import timezone

    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    # Captured BEFORE the query, same contract as patient_full / changed:
    # a client using this as its next `since` can only over-fetch, never
    # skip a write that landed mid-query.
    server_time = timezone.now()

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    qs = (Document.objects
          .filter(patient_id=patient_id)
          .exclude(extracted_text__isnull=True))

    since_raw = request.GET.get('since')
    if since_raw:
        from django.utils.dateparse import parse_datetime
        # A '+' offset arrives as a space when the client forgot to
        # percent-encode it; the check endpoint has the same lenient
        # reparse.
        parsed = parse_datetime(since_raw) or parse_datetime(
            since_raw.replace(' ', '+'))
        if parsed is None:
            return JsonResponse({'error': 'invalid since'}, status=400)
        qs = qs.filter(extracted_text_at__gt=parsed)

    rows = qs.values(
        'id', 'extracted_text', 'extracted_text_at', 'extracted_text_version',
    ).order_by('id')

    documents = [{
        'id': r['id'],
        'extracted_text': r['extracted_text'] or '',
        'extracted_text_at': (
            _iso_z(r['extracted_text_at']) if r['extracted_text_at'] else None
        ),
        'extracted_text_version': r['extracted_text_version'],
    } for r in rows]

    return JsonResponse({
        'success': True,
        'documents': documents,
        'server_time': _iso_z(server_time),
    })


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_document_problem_link(request, patient_id, document_id, problem_id):
    """POST -> link a document to a problem; DELETE -> unlink.

    URL-coordinate identity: a link is fully described by (document_id,
    problem_id), so POST is naturally idempotent via `get_or_create`.
    Repeat calls return the same row id with `created=False`. Audit is
    written directly to the target problem (not via the fan-out helper)
    because the action is intrinsically a problem-level annotation.
    """
    if request.method not in ('POST', 'DELETE'):
        return JsonResponse({'error': 'POST or DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        doc = Document.objects.get(id=document_id, patient_id=patient_id)
    except Document.DoesNotExist:
        return JsonResponse({'error': 'Document not found'}, status=404)

    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    document_name = doc.document_name or 'document'

    if request.method == 'DELETE':
        deleted, _ = DocumentProblem.objects.filter(
            document=doc, problem=problem,
        ).delete()
        if deleted:
            add_problem_activity(
                problem, request.user,
                f"Unlinked document: {document_name}"
            )
        apply_problem_authentication(request, problem)
        return JsonResponse({'success': True})

    # POST -> get_or_create
    link, created = DocumentProblem.objects.get_or_create(
        document=doc, problem=problem,
        defaults={'author': request.user},
    )
    if created:
        add_problem_activity(
            problem, request.user,
            f"Linked document: {document_name}"
        )
    # Only the document<->PROBLEM link counts. Its sibling endpoint links a
    # document to a TODO, which is a second-level write and deliberately
    # leaves the parent problem's flag alone.
    apply_problem_authentication(request, problem)
    return JsonResponse({'success': True, 'id': link.id, 'created': created})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_document_todo_link(request, patient_id, document_id, todo_id):
    """POST -> link a document to a todo; DELETE -> unlink.

    URL-coordinate identity, idempotent via `get_or_create` on POST. Audit
    is written to the todo's parent problem when one exists, falling back
    to `problem=None` for problemless todos — same patient-scope-legal-
    trail policy as the unpinned-observation case in PR-3 — and, since
    2026-10-09, to the todo's own activity as well ("Linked document: …" /
    "Unlinked document: …"), so the todo's Activity list shows it on every
    Mac. A repeat POST or DELETE that changes nothing writes neither row.
    """
    if request.method not in ('POST', 'DELETE'):
        return JsonResponse({'error': 'POST or DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        doc = Document.objects.get(id=document_id, patient_id=patient_id)
    except Document.DoesNotExist:
        return JsonResponse({'error': 'Document not found'}, status=404)

    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    document_name = doc.document_name or 'document'
    # Todo audit lands on the todo's parent problem (if any), else null.
    audit_problem = todo.problem if todo.problem_id else None

    if request.method == 'DELETE':
        deleted, _ = DocumentTodo.objects.filter(
            document=doc, todo=todo,
        ).delete()
        if deleted:
            add_problem_activity(
                audit_problem, request.user,
                f"Unlinked document from todo: {document_name}"
            )
            # ...and on the todo's own log (2026-10-09). Before this a todo's
            # Activity list never said a document had been attached or taken
            # off, except on the one Mac that did it.
            add_todo_activity(todo, request.user, f"Unlinked document: {document_name}")
        return JsonResponse({'success': True})

    # POST -> get_or_create
    link, created = DocumentTodo.objects.get_or_create(
        document=doc, todo=todo,
        defaults={'author': request.user},
    )
    if created:
        add_problem_activity(
            audit_problem, request.user,
            f"Linked document to todo: {document_name}"
        )
        add_todo_activity(todo, request.user, f"Linked document: {document_name}")
    return JsonResponse({'success': True, 'id': link.id, 'created': created})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_todo_problem_link(request, patient_id, todo_id, problem_id):
    """POST -> say a todo is also for another problem; DELETE -> take it off.

    The extra-problem link (`TodoProblem`, 2026-10-16). URL-coordinate
    identity like the document links: POST is idempotent through
    `get_or_create` (a repeat returns the same id with `created: False`) and
    DELETE of a link that is not there succeeds.

    Linking the todo's own HOME problem changes nothing and answers
    `{success, id: None, home: True}` — the home problem is never also an
    extra, and the app drops a local link that comes back without an id.

    Deliberately silent (owner decisions 2026-10-16): no ProblemActivity or
    TodoActivity row on either end, and no `apply_problem_authentication` —
    an extra link is a tag on the order, not a write to any problem, so it
    neither authenticates nor de-authenticates one, the home problem
    included. The patient stamp still moves so other Macs pull the link.
    """
    if request.method not in ('POST', 'DELETE'):
        return JsonResponse({'error': 'POST or DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    if request.method == 'DELETE':
        TodoProblem.objects.filter(todo=todo, problem=problem).delete()
        return JsonResponse({'success': True})

    if todo.problem_id == problem.id:
        return JsonResponse({'success': True, 'id': None, 'created': False, 'home': True})

    link, created = TodoProblem.objects.get_or_create(
        todo=todo, problem=problem,
        defaults={'author': request.user},
    )
    return JsonResponse({'success': True, 'id': link.id, 'created': created})


# ---------- Document Label endpoints (2026-09-08) ----------

@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_document_label(request, patient_id, document_id, label_id=None):
    """POST {name, css_class?} -> attach a Label to a document;
    DELETE .../label/<label_id> -> detach it.

    Closes the last write-back gap in the document family. `DocumentLabel`
    was PULL-ONLY on iOS: `upsertDocument` materialised labels from the
    server and nothing ever pushed one back, so a label applied on a Mac
    stayed on that Mac forever — and because the pull is insert-only, it
    was never reconciled away either. That is the per-machine divergence
    class this codebase has already been bitten by three times (stale team
    links, ghost documents, stale tagged todos). The client comment at
    `DocumentDetailView.removeLabel` calls the gap out as "deferred to
    PR-5"; this is that deferral being paid.

    Both verbs are idempotent, which matters more here than on the sibling
    link endpoints: the first caller is auto-labelling at import, so a
    retried POST must not mint a second Label row or a second audit line.

    **Reuses the canonical Label row rather than creating one per call.**
    Production accumulated 15 Label rows for 6 real categories (Imaging x5,
    Laboratory x3, Referral x2...) precisely because the old
    `mobile_create_label` / `mobile_create_todo_label` created
    unconditionally; `consolidate_labels` cleaned that up and the endpoints
    were fixed to prefer `is_all=True` then lowest id. An automated caller
    would have re-created the mess an order of magnitude faster, so the
    same ordering is used here. An existing label's `css_class` / `is_all`
    are deliberately left alone — one document acquiring a label must not
    recolour it for everyone.

    **Deliberately does NOT call `apply_problem_authentication`.** Physician
    attestation reaches one level from the problem, and a label on a
    document is the document's own child — second level. The 2026-08-31
    rule also states outright that adding a label is not a change a
    physician would need to re-read. An automated labeller flipping
    attestation on every fax would be exactly the wrong outcome.

    **Audit is patient-scope, NOT fanned out to the linked problems** (owner
    decision 2026-09-08: "adding a label does not need to generate a note in a
    problem"). The first version called `_emit_document_audit`, which writes
    one `ProblemActivity` per linked problem — right for linking, renaming and
    deleting a document, wrong for a label: a label is document metadata, and
    a problem timeline is read back years later as a clinical record. It
    matters more here than it would elsewhere because the caller is an
    automated labeller, so fanning out would spray machine-authored rows
    across every chart. This writes a single `problem=None` row instead — the
    same patient-scope trail `_emit_document_audit` falls back to for an
    unlinked document. The change is recorded; no problem timeline is touched.

    Audit strings match what iOS wrote locally before the cutover
    (`Added label: <name>` / `Removed label: <name>`); the client's local
    `ActivityLogEntry` writes were removed in the same change, per the
    surgical-deletion pattern in `SBR1@be937a9`.
    """
    if request.method not in ('POST', 'DELETE'):
        return JsonResponse({'error': 'POST or DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        doc = Document.objects.get(id=document_id, patient_id=patient_id)
    except Document.DoesNotExist:
        return JsonResponse({'error': 'Document not found'}, status=404)

    if request.method == 'DELETE':
        if label_id is None:
            return JsonResponse({'error': 'label_id is required'}, status=400)
        label = Label.objects.filter(id=label_id).first()
        # Retry-safe: a label already detached (or deleted outright) is a
        # success, not a 404. Same contract as the document DELETE.
        if label is None or not doc.labels.filter(id=label.id).exists():
            return JsonResponse({'success': True})
        doc.labels.remove(label)
        add_problem_activity(
            None, request.user, f"Removed label: {label.name or 'label'}"
        )
        return JsonResponse({'success': True})

    body = _parse_body(request)
    name = (body.get('name') or '').strip()
    if not name:
        return JsonResponse({'error': 'name is required'}, status=400)

    label = (
        Label.objects.filter(name__iexact=name)
        .order_by('-is_all', 'id')
        .first()
    )
    if label is None:
        label = Label.objects.create(
            name=name,
            css_class=body.get('css_class', ''),
            author=request.user,
        )

    already_attached = doc.labels.filter(id=label.id).exists()
    if not already_attached:
        doc.labels.add(label)
        add_problem_activity(
            None, request.user, f"Added label: {label.name or 'label'}"
        )
    return JsonResponse({
        'success': True,
        'id': label.id,
        'created': not already_attached,
    })


# ---------- Problem Image endpoints (PR-2, 2026-06-08) ----------

@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_upload_problem_image(request, patient_id, problem_id):
    """POST multipart -> upload a PatientImage attached to a Problem.

    Body (form-data):
      file         (required)  the JPEG binary (client must convert HEIC/PNG)
      client_uuid  (required)  macOS-side `ProblemImage.syncID` for idempotent
                               retry. get_or_create keyed on this; a retry
                               returns the same row id without re-saving
                               the file or emitting a duplicate audit row.
      file_name    (optional)  original filename for display
      caption      (optional)  freeform clinical context
      image_width  (optional)  pixels
      image_height (optional)  pixels

    PHI: gated by `_assert_patient_access`. GCS path is UUID-keyed via
    `set_problem_image_path` — no patient/problem IDs in the object key.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    from django.contrib.auth.models import User
    try:
        patient_user = User.objects.get(id=patient_id)
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except (User.DoesNotExist, Problem.DoesNotExist):
        return JsonResponse({'error': 'Patient or problem not found'}, status=404)

    image_file = request.FILES.get('file')
    if not image_file:
        return JsonResponse({'error': 'No image file provided'}, status=400)

    client_uuid = request.POST.get('client_uuid')
    if not client_uuid:
        # Required so retries can no-op rather than create duplicate rows.
        # Matches the encounter-audio upload contract from earlier work.
        return JsonResponse({'error': 'client_uuid is required'}, status=400)

    caption = request.POST.get('caption') or None
    file_name = request.POST.get('file_name') or image_file.name

    def _parse_int(key):
        try:
            val = int(request.POST.get(key, ''))
            return val if val > 0 else None
        except (TypeError, ValueError):
            return None

    image_width = _parse_int('image_width')
    image_height = _parse_int('image_height')

    img, created = PatientImage.objects.get_or_create(
        client_uuid=client_uuid,
        defaults={
            'patient': patient_user,
            'problem': problem,
            'image': image_file,
            'caption': caption,
            'file_name': file_name,
            'image_width': image_width,
            'image_height': image_height,
            'author': request.user,
        },
    )

    if created:
        add_problem_activity(
            problem, request.user,
            f"Added image: {file_name}"
        )

    apply_problem_authentication(request, problem)
    return JsonResponse({'success': True, 'id': img.id, 'created': created})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_delete_problem_image(request, patient_id, image_id):
    """DELETE -> remove a PatientImage row + its GCS object.

    Idempotent: a retried DELETE after a lost response returns 200 success
    even if the row is already gone, so the macOS soft-delete queue clears
    cleanly. Matches the ProblemNote / ObservationValue DELETE contract
    from PR-1 / PR-3.
    """
    if request.method != 'DELETE':
        return JsonResponse({'error': 'DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Image not found'}, status=404)

    try:
        img = PatientImage.objects.get(id=image_id, patient_id=patient_id)
    except PatientImage.DoesNotExist:
        # Genuinely gone — retry-safe success.
        return JsonResponse({'success': True})

    file_name = img.file_name or (
        os.path.basename(img.image.name) if img.image else 'image'
    )
    problem = img.problem

    if img.image:
        # Triggers the django-storages GCS backend delete, removing the
        # object. Set save=False since we follow with img.delete() right
        # after — no point persisting the cleared FileField.
        img.image.delete(save=False)
    img.delete()

    if problem is not None:
        add_problem_activity(
            problem, request.user,
            f"Removed image: {file_name}"
        )

    apply_problem_authentication(request, problem)
    return JsonResponse({'success': True})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_save_my_story_entry(request, patient_id, component_id):
    """POST {text} -> create a new MyStoryTextComponentEntry."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from django.contrib.auth.models import User

    try:
        patient_user = User.objects.get(id=patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        # This chart's own component, or one every chart shares.
        component = MyStoryTextComponent.objects.get(
            Q(patient_id=patient_id) | Q(is_all=True), id=component_id)
    except MyStoryTextComponent.DoesNotExist:
        return JsonResponse({'error': 'Component not found'}, status=404)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        body = request.POST

    text = body.get('text', '')
    if not text.strip():
        return JsonResponse({'error': 'Text is required'}, status=400)

    from emr import code_status as code_status_rules
    if code_status_rules.is_component(component):
        # Code status has its own rules about who may write it (2026-12-15).
        from .code_status import my_story_refusal
        refusal = my_story_refusal(request, patient_id, text.strip())
        if refusal:
            return JsonResponse({'error': refusal}, status=400)

    entry = MyStoryTextComponentEntry(
        component=component,
        text=text.strip(),
        patient=patient_user,
        author=request.user,
    )
    entry.save()

    return JsonResponse({'success': True, 'id': entry.id})


def _parse_body(request):
    try:
        return json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return request.POST


def _get_patient(patient_id):
    from django.contrib.auth.models import User
    return User.objects.get(id=patient_id)


def _assert_patient_access(user, patient_id):
    """Returns True if `user` has clinical access to `patient_id`'s data.

    PHI gate for the media proxy endpoints (audio, document, image) per the
    PR-2 RBAC requirement. Mirrors the role-by-role logic in `mobile_patients`
    (kept in lockstep — any change to one MUST flow to the other or the proxy
    will leak relative to the patient-list endpoint).

    Roles:
      admin                            -> any User row whose profile.role == 'patient'
      physician                        -> own PatientController patients
      secretary / mid-level / nurse    -> team physicians' PatientController patients
      patient                          -> themselves only
      other (no profile, no role, etc) -> deny

    Returns a plain bool. Callers translate False into a 404 (uniform with
    "not found", to avoid leaking the existence of an ID the user can't see).
    Currently used by `mobile_encounter_audio`, `mobile_document_file`,
    `mobile_image_file`, and the new `mobile_upload_problem_image` /
    `mobile_delete_problem_image` endpoints. Until PR-2 these proxy paths had
    NO patient-relationship verification — a classic IDOR. Do NOT remove the
    `_assert_patient_access` call from any of those endpoints.
    """
    try:
        patient_id = int(patient_id)
    except (TypeError, ValueError):
        return False

    try:
        role = user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return False

    if role == 'admin':
        return UserProfile.objects.filter(user_id=patient_id, role='patient').exists()
    elif role == 'physician':
        return PatientController.objects.filter(physician=user, patient_id=patient_id).exists()
    elif role in ('secretary', 'mid-level', 'nurse'):
        physician_ids = PhysicianTeam.objects.filter(member=user).values_list('physician_id', flat=True)
        return PatientController.objects.filter(physician_id__in=physician_ids, patient_id=patient_id).exists()
    elif role == 'patient':
        return user.id == patient_id
    return False


def _accessible_patient_ids(user):
    """The patient ids `user` has clinical access to, as a queryset/list, or
    `None` meaning "every patient".

    Set-wise twin of `_assert_patient_access`, for the one endpoint that has
    to filter a CROSS-PATIENT queryset rather than answer a single id: calling
    the per-id gate once per row would be one query per encounter.

    **These two must stay in lockstep** — the same lockstep rule
    `_assert_patient_access` already carries with `mobile_patients`. The
    agreement is not left to review: `UntranscribedEncounterAccessTests`
    asserts, role by role, that a patient id is in this set if and only if
    `_assert_patient_access` allows it.
    """
    try:
        role = user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return []

    if role == 'admin':
        return None
    elif role == 'physician':
        return PatientController.objects.filter(
            physician=user).values_list('patient_id', flat=True)
    elif role in ('secretary', 'mid-level', 'nurse'):
        physician_ids = PhysicianTeam.objects.filter(
            member=user).values_list('physician_id', flat=True)
        return PatientController.objects.filter(
            physician_id__in=physician_ids).values_list('patient_id', flat=True)
    elif role == 'patient':
        return [user.id]
    return []


# Cloud Run's non-streamed response cap. Files at or above it cannot be
# relayed, so they are redirected instead. Deliberately a little under 32 MiB:
# headers count toward the cap, and the margin costs nothing.
_AUDIO_REDIRECT_THRESHOLD = 30 * 1024 * 1024

# How long a redirect URL stays usable. Long enough for a slow download of a
# 40 MB file, short enough that a leaked link is stale almost immediately.
_SIGNED_URL_TTL = datetime.timedelta(minutes=15)


def _media_url_signer():
    """`sign(storage, name)` -> a time-limited direct URL for a stored
    object, or None.

    NOT `field_file.url`: django-storages asks the credentials to sign
    themselves, and on Cloud Run those are compute credentials holding only a
    token — it raises "you need a private key to sign credentials". Signing
    has to go through the IAM SignBlob API instead, which needs the runtime
    service account to hold roles/iam.serviceAccountTokenCreator ON ITSELF
    (granted 2026-09-20).

    One signer refreshes the credentials once, however many names it signs,
    so a batch (`offline/file-urls`) costs one refresh and a SignBlob per
    file. `sign` returns None rather than raising: a signing outage must not
    take an endpoint down.
    """
    held = {}

    def sign(storage, name):
        try:
            import google.auth
            from google.auth.transport import requests as google_requests

            blob = storage.bucket.blob(name)
            if 'credentials' not in held:
                credentials, _ = google.auth.default()
                credentials.refresh(google_requests.Request())
                held['credentials'] = credentials
            credentials = held['credentials']
            return blob.generate_signed_url(
                version='v4',
                expiration=_SIGNED_URL_TTL,
                method='GET',
                service_account_email=credentials.service_account_email,
                access_token=credentials.token,
            )
        except Exception as exc:
            logging.getLogger('smallbrain.encounter_audio').warning(json.dumps({
                'event': 'signed_url_failed',
                'name': name,
                'error': type(exc).__name__,
                'detail': str(exc)[:200],
            }))
            return None

    return sign


def _signed_media_url(field_file):
    """One stored file's direct URL (see `_media_url_signer`), or None, in
    which case the caller serves the bytes itself."""
    return _media_url_signer()(
        getattr(field_file, 'storage', None), getattr(field_file, 'name', None))


@csrf_exempt
@login_required
def mobile_untranscribed_encounters(request):
    """GET ?limit=<n> -> the CALLER'S OWN finished recordings that have audio
    and no transcript, newest first. Drives the app's Settings -> Transcribe
    pass.

    **Own recordings only** (`physician=request.user`, owner decision
    2026-09-19). A transcript is produced from a recording of a visit the
    caller conducted; a colleague's untranscribed visits are their own to run.

    **Also access-gated**, set-wise, and that is not belt-and-braces: a
    physician who recorded a visit for a patient since transferred to another
    physician fails `_assert_patient_access`, so `mobile_encounter_audio`
    would 404 the download. Listing such a row would hand the client work it
    can never complete, and the pass would meet it again on every run.

    **Newest first**, the opposite of the document text backfill's oldest
    first: a recent visit is the one still clinically live, and it is the one
    a physician is waiting on. The pass runs until exhausted, so the order
    decides what gets done if it is stopped early, not what gets done at all.

    `total` counts every match, not just the page — the app shows it as the
    work remaining.

    Read-only: no patient stamp, and it stays in
    StampCoverageSweepTests.GET_ONLY.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    try:
        limit = int(request.GET.get('limit') or 200)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'limit must be an integer'}, status=400)
    limit = max(1, min(limit, 1000))

    rows = Encounter.objects.filter(
        physician=request.user,
        recorder_status=2,
        transcript='',
    ).exclude(audio='')

    accessible = _accessible_patient_ids(request.user)
    if accessible is not None:
        rows = rows.filter(patient_id__in=accessible)

    total = rows.count()
    page = rows.order_by('-starttime', '-id')[:limit]

    encounters = [{
        'id': enc.id,
        'patient_id': enc.patient_id,
        'start_time': _iso_z(enc.starttime),
        'stop_time': _iso_z(enc.stoptime) if enc.stoptime else None,
        'audio_end_offset': enc.audio_end_offset,
        # Basename only. The client writes the downloaded bytes to a temp file
        # and opens it with AVAudioFile, which reads the extension — guessing
        # ".m4a" would mis-open the legacy recordings that are not.
        'audio_name': os.path.basename(enc.audio.name) if enc.audio else None,
    } for enc in page]

    return JsonResponse({
        'success': True,
        'total': total,
        'encounters': encounters,
    })


@csrf_exempt
@login_required
def mobile_encounter_transcripts(request):
    """GET ?ids=1,2,3 -> {id: transcript} for those encounters, for the ones
    the caller may see that actually have a transcript.

    **Why this exists.** The bulk transcription pass writes straight to the
    server and never touches the app's local store, so a Mac's own copy of an
    encounter keeps its empty transcript. `upsertEncounter` already safe-merges
    a server transcript into a local row that has none — but only when that
    patient's chart is pulled, one at a time, and the background roster walk
    was retired in July. With ~2,000 charts, most transcripts would never
    arrive. This lets a client fill them in directly.

    **Only rows WITH a transcript come back.** Absence means the server has
    none either, which is the answer a client needs to stop asking. Returning
    thousands of empty strings would be noise measured in megabytes.

    Not filtered to the caller's own recordings, unlike
    `mobile_untranscribed_encounters`: producing a transcript is an action only
    the recording clinician should spend effort on, but READING one is
    ordinary chart access, and a colleague's visit on a shared chart is part of
    that record. Access is gated per patient exactly as the media proxies are.

    Read-only: no patient stamp, no writes. Stays in
    StampCoverageSweepTests.GET_ONLY.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    raw = (request.GET.get('ids') or '').strip()
    if not raw:
        return JsonResponse({'error': 'ids required'}, status=400)
    try:
        ids = [int(part) for part in raw.split(',') if part.strip()]
    except (TypeError, ValueError):
        return JsonResponse({'error': 'ids must be integers'}, status=400)
    if not ids:
        return JsonResponse({'error': 'ids required'}, status=400)
    # A transcript is ~18 KB, so the cap is about response size, not database
    # cost. The client batches well below it.
    if len(ids) > _TRANSCRIPT_BATCH_LIMIT:
        return JsonResponse(
            {'error': 'too many ids', 'limit': _TRANSCRIPT_BATCH_LIMIT},
            status=400,
        )

    rows = Encounter.objects.filter(id__in=ids).exclude(transcript='')
    accessible = _accessible_patient_ids(request.user)
    if accessible is not None:
        rows = rows.filter(patient_id__in=accessible)

    transcripts = [
        {'id': enc.id, 'transcript': enc.transcript}
        for enc in rows.only('id', 'transcript')
    ]
    return JsonResponse({'success': True, 'transcripts': transcripts})


_TRANSCRIPT_BATCH_LIMIT = 200


# ---------- Transcript word timing ----------

# Far above any real visit (the longest recording on file is a few hours;
# ~160 words a minute) and low enough that a malformed body cannot make the
# server hold millions of strings.
_TIMING_MAX_WORDS = 200000

# How many ids one request may name. The `meta=1` form returns three small
# values per row, so it can take many; the full form returns the words.
_TIMING_META_BATCH_LIMIT = 500
_TIMING_BATCH_LIMIT = 50

# Ceiling on the words returned by one response. Cloud Run refuses a
# non-streamed response over 32 MiB (and answers 500 while Django logs 200),
# and this container has 512 MiB of memory. A typical visit is ~70 KB, so 8 MiB
# is a full batch with room to spare; rows that do not fit are named in
# `deferred` and the client asks again.
_TIMING_RESPONSE_BYTE_BUDGET = 8 * 1024 * 1024

_timing_logger = logging.getLogger('smallbrain.transcript_timing')


def _drop_transcript_timing(enc, reason):
    """Delete an encounter's timing row because something it was true of has
    changed. No-op (one cheap DELETE) when there is none.

    Called by every write that changes the transcript, the end mark or the
    audio without supplying new timings. Deleting — rather than keeping the row
    and flagging it — is what makes a misaligned timing impossible to serve:
    the visit simply goes back on the untimed list.
    """
    deleted, _ = EncounterTranscriptTiming.objects.filter(encounter=enc).delete()
    if deleted:
        _timing_logger.info(json.dumps({
            'event': 'timing_dropped',
            'encounter_id': enc.id,
            'patient_id': enc.patient_id,
            'reason': reason,
        }))


def _same_audio_end_offset(a, b):
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 0.001
    except (TypeError, ValueError):
        return False


def _encounter_audio_is_missing(enc):
    """True when the encounter names no audio, or names an object the storage
    does not have. Same test `mobile_encounter_audio` uses to answer 404."""
    if not enc.audio:
        return True
    try:
        enc.audio.size
    except Exception:
        return True
    return False


def _int_list(value, low, high):
    """`value` as a list of plain ints within [low, high], or None."""
    if not isinstance(value, list):
        return None
    for item in value:
        # bool is an int subclass; True/False are not timings.
        if isinstance(item, bool) or not isinstance(item, int):
            return None
        if item < low or item > high:
            return None
    return value


@csrf_exempt
@login_required
def mobile_untimed_encounters(request):
    """GET ?limit=<n> -> the CALLER'S OWN finished recordings that have audio
    and no word-timing row yet, newest first. Drives Settings -> Transcribe.

    The same list as `mobile_untranscribed_encounters` with one difference in
    what "done" means: there it is a non-empty transcript, here it is an
    `EncounterTranscriptTiming` row. So a visit that already has a transcript
    IS listed — it is re-transcribed to get its timings, and its transcript is
    replaced by the one the timings belong to (owner decision 2026-10-04:
    overwriting is acceptable; the audio is never touched).

    Because `silent` and `no_audio` are rows too, a visit that can never be
    timed leaves this list once that is known, and `total` reaches zero when
    the work is done. The older list could not do that — a silent recording
    came back forever.

    Own recordings only and access-gated set-wise, for the reasons given on
    `mobile_untranscribed_encounters`.

    Read-only: no patient stamp; stays in StampCoverageSweepTests.GET_ONLY.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    try:
        limit = int(request.GET.get('limit') or 200)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'limit must be an integer'}, status=400)
    limit = max(1, min(limit, 1000))

    rows = Encounter.objects.filter(
        physician=request.user,
        recorder_status=2,
        transcript_timing__isnull=True,
    ).exclude(audio='')

    accessible = _accessible_patient_ids(request.user)
    if accessible is not None:
        rows = rows.filter(patient_id__in=accessible)

    total = rows.count()
    # `.only(...)`: unlike the untranscribed list, these rows mostly HAVE a
    # transcript (~18 KB each), and a page of 1,000 must not read 18 MB of
    # text it is not going to send.
    page = rows.order_by('-starttime', '-id').only(
        'id', 'patient_id', 'starttime', 'stoptime', 'audio_end_offset', 'audio',
    )[:limit]

    encounters = [{
        'id': enc.id,
        'patient_id': enc.patient_id,
        'start_time': _iso_z(enc.starttime),
        'stop_time': _iso_z(enc.stoptime) if enc.stoptime else None,
        'audio_end_offset': enc.audio_end_offset,
        'audio_name': os.path.basename(enc.audio.name) if enc.audio else None,
    } for enc in page]

    return JsonResponse({
        'success': True,
        'total': total,
        'encounters': encounters,
    })


@csrf_exempt
@login_required
@transaction.atomic
@touches_patient_stamp
def mobile_encounter_transcript_timing(request, patient_id, encounter_id):
    """POST the result of timing one visit. Three outcomes:

    `{outcome: "timed", transcript, words, starts_ms, durations_ms,
      confidences, audio_end_offset?, audio_duration_ms?, engine?}`
        Replaces the encounter's transcript with `transcript` and stores the
        word timings, in one transaction. Refused unless the arrays are the
        same length and `' '.join(words) == transcript` exactly — that
        equality is what lets every reader treat word N of the transcript as
        timing N.

    `{outcome: "silent", audio_end_offset?, audio_duration_ms?, engine?}`
        The recording transcribed cleanly to no words. Recorded so the visit
        leaves the untimed list. **The existing transcript is left alone**: a
        transcript is never cleared without a replacement in hand.

    `{outcome: "no_audio"}`
        The client could not download the audio. Recorded only if the SERVER
        also finds the object missing; otherwise 409, because the client's
        failure was something else.

    Gated like the media proxies (404 for a patient the caller cannot see)
    and restricted to the physician who recorded the visit, the same person
    `mobile_untimed_encounters` offers it to.

    `audio_end_offset` is the mark the client transcribed under. If the
    encounter's mark has changed since the client read the list, the result
    describes the wrong stretch of audio and is refused with 409 — otherwise a
    transcript made from the whole file could overwrite one the physician had
    just cut short.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Encounter not found'}, status=404)

    try:
        enc = Encounter.objects.select_for_update().get(
            id=encounter_id, patient_id=patient_id)
    except Encounter.DoesNotExist:
        return JsonResponse({'error': 'Encounter not found'}, status=404)

    if request.user.id != enc.physician_id:
        return JsonResponse({
            'error': 'transcript_timing_forbidden',
            'detail': 'Only the physician who recorded this encounter can '
                      'replace its transcript.',
        }, status=403)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'invalid JSON'}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({'error': 'invalid JSON'}, status=400)

    outcome = body.get('outcome')
    if outcome not in (EncounterTranscriptTiming.OUTCOME_TIMED,
                       EncounterTranscriptTiming.OUTCOME_SILENT,
                       EncounterTranscriptTiming.OUTCOME_NO_AUDIO):
        return JsonResponse({'error': 'unknown outcome'}, status=400)

    # The outcome only — a timed row's payload is tens of kilobytes this
    # request has no use for.
    existing_outcome = EncounterTranscriptTiming.objects.filter(
        encounter=enc).values_list('outcome', flat=True).first()

    engine = body.get('engine') or ''
    if not isinstance(engine, str):
        return JsonResponse({'error': 'engine must be a string'}, status=400)
    engine = engine[:120]

    audio_duration_ms = body.get('audio_duration_ms')
    if audio_duration_ms is not None:
        if (isinstance(audio_duration_ms, bool)
                or not isinstance(audio_duration_ms, int)
                or audio_duration_ms < 0 or audio_duration_ms > 2147483647):
            return JsonResponse(
                {'error': 'audio_duration_ms must be a non-negative integer'},
                status=400)

    if outcome == EncounterTranscriptTiming.OUTCOME_NO_AUDIO:
        if existing_outcome == EncounterTranscriptTiming.OUTCOME_TIMED:
            return JsonResponse({'error': 'already_timed'}, status=409)
        if not _encounter_audio_is_missing(enc):
            return JsonResponse({'error': 'audio_present'}, status=409)
        EncounterTranscriptTiming.objects.update_or_create(
            encounter=enc,
            defaults={
                'outcome': outcome, 'transcript_sha256': '', 'word_count': 0,
                'payload': '', 'audio_duration_ms': None, 'engine': engine,
                'created_by': request.user,
            })
        _timing_logger.info(json.dumps({
            'event': 'timing_recorded', 'outcome': outcome,
            'encounter_id': enc.id, 'patient_id': enc.patient_id,
        }))
        return JsonResponse({'success': True, 'outcome': outcome, 'word_count': 0})

    if not _same_audio_end_offset(body.get('audio_end_offset'), enc.audio_end_offset):
        return JsonResponse({
            'error': 'audio_end_offset_changed',
            'audio_end_offset': enc.audio_end_offset,
        }, status=409)

    if outcome == EncounterTranscriptTiming.OUTCOME_SILENT:
        if existing_outcome == EncounterTranscriptTiming.OUTCOME_TIMED:
            return JsonResponse({'error': 'already_timed'}, status=409)
        EncounterTranscriptTiming.objects.update_or_create(
            encounter=enc,
            defaults={
                'outcome': outcome, 'transcript_sha256': '', 'word_count': 0,
                'payload': '', 'audio_duration_ms': audio_duration_ms,
                'engine': engine, 'created_by': request.user,
            })
        _timing_logger.info(json.dumps({
            'event': 'timing_recorded', 'outcome': outcome,
            'encounter_id': enc.id, 'patient_id': enc.patient_id,
            'kept_transcript_chars': len(enc.transcript or ''),
        }))
        return JsonResponse({'success': True, 'outcome': outcome, 'word_count': 0})

    # ---- timed ----
    transcript = body.get('transcript')
    words = body.get('words')
    if not isinstance(transcript, str) or not transcript:
        return JsonResponse({'error': 'transcript required'}, status=400)
    if not isinstance(words, list) or not words:
        return JsonResponse({'error': 'words required'}, status=400)
    if len(words) > _TIMING_MAX_WORDS:
        return JsonResponse(
            {'error': 'too many words', 'limit': _TIMING_MAX_WORDS}, status=400)
    for word in words:
        # A word with a space in it would still satisfy the join below while
        # making "word N of the transcript" ambiguous for every reader.
        if not isinstance(word, str) or not word or any(ch.isspace() for ch in word):
            return JsonResponse(
                {'error': 'each word must be a non-empty string with no whitespace'},
                status=400)

    starts = _int_list(body.get('starts_ms'), -1, 2147483647)
    durations = _int_list(body.get('durations_ms'), -1, 2147483647)
    confidences = _int_list(body.get('confidences'), -1, 100)
    if starts is None or durations is None or confidences is None:
        return JsonResponse({
            'error': 'starts_ms, durations_ms and confidences must be lists of integers',
        }, status=400)
    if not (len(starts) == len(durations) == len(confidences) == len(words)):
        return JsonResponse({'error': 'array lengths differ'}, status=400)

    if ' '.join(words) != transcript:
        return JsonResponse({'error': 'transcript_words_mismatch'}, status=400)

    payload = json.dumps({
        'words': words,
        'starts_ms': starts,
        'durations_ms': durations,
        'confidences': confidences,
    }, separators=(',', ':'), ensure_ascii=False)

    previous = enc.transcript or ''
    replaced = previous != transcript
    if replaced:
        enc.transcript = transcript
        enc.save(update_fields=['transcript'])

    EncounterTranscriptTiming.objects.update_or_create(
        encounter=enc,
        defaults={
            'outcome': outcome,
            'format_version': 1,
            'transcript_sha256': hashlib.sha256(transcript.encode('utf-8')).hexdigest(),
            'word_count': len(words),
            'payload': payload,
            'audio_duration_ms': audio_duration_ms,
            'engine': engine,
            'created_by': request.user,
        })

    # Counts only — never the words. This is the record of how much each
    # re-transcription changed, across the whole archive.
    _timing_logger.info(json.dumps({
        'event': 'timing_recorded', 'outcome': outcome,
        'encounter_id': enc.id, 'patient_id': enc.patient_id,
        'word_count': len(words),
        'previous_word_count': len(previous.split()),
        'had_transcript': bool(previous),
        'transcript_replaced': replaced,
    }))
    return JsonResponse({
        'success': True, 'outcome': outcome, 'word_count': len(words),
        'transcript_replaced': replaced,
    })


@csrf_exempt
@login_required
def mobile_encounter_transcript_timings(request):
    """GET ?ids=1,2,3[&meta=1] -> word timings for those encounters, for the
    ones the caller may see that have a `timed` row.

    Two forms, because a Mac checking what it already holds must not download
    it all again to find out:

    `meta=1`  -> `{timings: [{id, transcript_sha256, word_count}]}`. Tiny. The
        client compares the hash with the copy it holds; an id it asked about
        that is ABSENT has no timing on the server, which is its signal to
        drop a copy that has since been invalidated.

    without   -> the same rows plus `audio_duration_ms`, `engine`,
        `format_version` and `payload` (the four parallel arrays described on
        `EncounterTranscriptTiming`). Rows are added until
        `_TIMING_RESPONSE_BYTE_BUDGET` is reached; ids that did not fit are
        returned in `deferred` for the client to ask for again. At least one
        row is always returned, so a single very long visit cannot stall.

    Not restricted to the caller's own recordings: producing timings is the
    recording physician's job, reading them is ordinary chart access (the
    same split as the transcript endpoints).

    Read-only: no patient stamp; stays in StampCoverageSweepTests.GET_ONLY.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    meta_only = (request.GET.get('meta') or '') in ('1', 'true')
    batch_limit = _TIMING_META_BATCH_LIMIT if meta_only else _TIMING_BATCH_LIMIT

    raw = (request.GET.get('ids') or '').strip()
    if not raw:
        return JsonResponse({'error': 'ids required'}, status=400)
    try:
        ids = [int(part) for part in raw.split(',') if part.strip()]
    except (TypeError, ValueError):
        return JsonResponse({'error': 'ids must be integers'}, status=400)
    if not ids:
        return JsonResponse({'error': 'ids required'}, status=400)
    if len(ids) > batch_limit:
        return JsonResponse(
            {'error': 'too many ids', 'limit': batch_limit}, status=400)

    rows = EncounterTranscriptTiming.objects.filter(
        encounter_id__in=ids, outcome=EncounterTranscriptTiming.OUTCOME_TIMED)
    accessible = _accessible_patient_ids(request.user)
    if accessible is not None:
        rows = rows.filter(encounter__patient_id__in=accessible)

    if meta_only:
        timings = [
            {'id': encounter_id, 'transcript_sha256': sha, 'word_count': count}
            for encounter_id, sha, count in rows.order_by('encounter_id').values_list(
                'encounter_id', 'transcript_sha256', 'word_count')
        ]
        return JsonResponse({'success': True, 'timings': timings})

    # Decide what fits BEFORE reading any payload, from the lengths alone, so
    # an over-budget batch never pulls megabytes out of MySQL to discard them.
    from django.db.models.functions import Length
    sized = list(rows.annotate(payload_chars=Length('payload')).order_by(
        'encounter_id').values_list('encounter_id', 'payload_chars'))
    chosen, deferred, used = [], [], 0
    for encounter_id, chars in sized:
        # 4 bytes per character is UTF-8's worst case; transcripts are almost
        # entirely ASCII, so this over-counts slightly, in the safe direction.
        cost = (chars or 0) * 4
        if chosen and used + cost > _TIMING_RESPONSE_BYTE_BUDGET:
            deferred.append(encounter_id)
            continue
        chosen.append(encounter_id)
        used += cost

    parts = []
    for row in rows.filter(encounter_id__in=chosen).order_by('encounter_id').only(
            'encounter_id', 'transcript_sha256', 'word_count', 'payload',
            'audio_duration_ms', 'engine', 'format_version').iterator(chunk_size=10):
        head = json.dumps({
            'id': row.encounter_id,
            'transcript_sha256': row.transcript_sha256,
            'word_count': row.word_count,
            'audio_duration_ms': row.audio_duration_ms,
            'engine': row.engine,
            'format_version': row.format_version,
        }, separators=(',', ':'))
        # The stored payload is JSON this module serialised itself, so it is
        # spliced in as text: decoding and re-encoding megabytes of arrays on
        # a one-CPU container, to produce the same bytes, would be pure cost.
        parts.append(head[:-1] + ',"payload":' + row.payload + '}')

    body = ('{"success":true,"timings":[' + ','.join(parts)
            + '],"deferred":' + json.dumps(deferred) + '}')
    return HttpResponse(body, content_type='application/json')


# ---------- Chart search feed ----------
#
# Two read-only endpoints that fill the app's local chart search index
# (`chart_text.sqlite`, kept outside SwiftData): the charts a login may search,
# with when each last changed, and one chart's searchable text.
#
# A feed rather than a search endpoint (owner decision 2026-10-21): the search
# runs on the Mac so it is instant and works offline, and it has to be
# complete — a Mac holds only the charts it has opened, each as of its last
# pull, so searching its own store would silently miss charts and everything
# added since. Searching here instead would mean scanning ~300 MB of
# transcripts per query, or building FULLTEXT indexes over them, on a
# db-f1-micro.

# Roles that may search. Patients are refused: a chart's search text includes
# staff-side records (Activity rows, visit transcripts, colleagues' comments)
# that the patient app does not show.
_SEARCH_STAFF_ROLES = ('physician', 'mid-level', 'nurse', 'secretary', 'admin')

# Ceiling on the document text one search-text response carries. Everything
# else on a chart is small next to it (the largest chart on a clinic Mac holds
# ~1 MB of transcripts and ~0.6 MB of Activity rows); document text is what
# grows, a page of OCR at a time. Same figure and reasons as
# `_TIMING_RESPONSE_BYTE_BUDGET`: Cloud Run refuses a non-streamed response
# over 32 MiB, and the container has 512 MiB of memory.
_SEARCH_DOCUMENT_TEXT_BUDGET = 8 * 1024 * 1024


def _search_display_name(user):
    if user is None:
        return ''
    return user.get_full_name() or user.username


def _search_changed_at(patient_ids):
    """{patient_id: when its searchable text last changed}, for `patient_ids`
    (a list or a values queryset). A patient with no signal is absent.

    The newest of three signals, because two writes that change searchable
    text deliberately do not move the patient stamp:
      - `PatientMutationStamp`: every stamped mobile write (problems, notes,
        todos, comments, visits, transcripts, documents, the profile).
      - `Document.extracted_text_at`: `mobile_document_text` is on the stamp
        sweep's ALLOWLIST, so text read from a fax moves no stamp.
      - My Story entries: `mobile_save_my_story_entry` is ALLOWLISTed too.

    Coarse on purpose. Recording a vital also moves the stamp and costs one
    needless re-download of that chart's text; missing a change would leave
    search silently wrong.
    """
    from django.db.models import Max

    latest = {}

    def note(patient_id, at):
        if at is not None and (patient_id not in latest or at > latest[patient_id]):
            latest[patient_id] = at

    for patient_id, at in PatientMutationStamp.objects.filter(
            patient_id__in=patient_ids).values_list('patient_id', 'last_mutation_at'):
        note(patient_id, at)
    for row in (Document.objects
                .filter(patient_id__in=patient_ids, extracted_text_at__isnull=False)
                .order_by().values('patient_id').annotate(at=Max('extracted_text_at'))):
        note(row['patient_id'], row['at'])
    for row in (MyStoryTextComponentEntry.objects
                .filter(patient_id__in=patient_ids, datetime__isnull=False)
                .order_by().values('patient_id').annotate(at=Max('datetime'))):
        note(row['patient_id'], row['at'])
    return latest


def _search_chart_text(patient_id):
    """Everything searchable on one chart except its documents.

    Text is sent RAW, legacy markup and all; the app renders it with
    `String.strippingLegacyFormatting` before indexing. Not `_strip_html`,
    which patient_full applies to visit timeline rows: a blanket `<[^>]*>`
    strip deletes clinical text such as "bp < 120 or dbp < 70>".

    Visibility follows what the app is sent and shows, so search can never
    surface text the chart itself hides:
      - Activity rows are the ones patient_full sends (rows on this chart's
        problems and todos). Patient-scope rows with no problem reach no
        chart, here or in the app.
      - My Story uses `get_my_story`'s staff rule: the patient's own tabs and
        components plus shared ones (`is_all`) written by the patient's
        physicians, private ones excluded.
      - Visits with no transcript, note or timeline row are left out; they
        carry no text.
    """
    from django.contrib.auth.models import User
    from django.db.models import Prefetch

    is_active = User.objects.filter(id=patient_id).values_list(
        'is_active', flat=True).first()
    summary = UserProfile.objects.filter(user_id=patient_id).values_list(
        'summary', flat=True).first()

    problems = [{
        'id': problem.id,
        'name': problem.problem_name or '',
        'old_name': problem.old_problem_name or '',
        'concept_id': problem.concept_id or '',
        'icd10_code': problem.icd10_code or '',
        'is_active': problem.is_active,
        'start_date': _iso_z(problem.start_date) if problem.start_date else None,
        'labels': [label.name for label in problem.labels.all() if label.name],
    } for problem in Problem.objects.filter(
        patient_id=patient_id).prefetch_related('labels').order_by('id')]

    notes = [{
        'id': note.id,
        'problem_id': note.problem_id,
        'note_type': note.note_type or 'wiki',
        'text': note.note or '',
        'author_name': _search_display_name(note.author),
        'created_on': _iso_z(note.created_on) if note.created_on else None,
    } for note in ProblemNote.objects.filter(
        problem__patient_id=patient_id).select_related('author').order_by('id')]

    todos = [{
        'id': todo.id,
        'problem_id': todo.problem_id,
        'text': todo.todo or '',
        'accomplished': todo.accomplished,
        'created_on': _iso_z(todo.created_on) if todo.created_on else None,
        'labels': [label.name for label in todo.labels.all() if label.name],
    } for todo in ToDo.objects.filter(
        patient_id=patient_id).prefetch_related('labels').order_by('id')]

    comments = [{
        'id': comment.id,
        'todo_id': comment.todo_id,
        'text': comment.comment or '',
        'author_name': _search_display_name(comment.user),
        'datetime': _iso_z(comment.datetime) if comment.datetime else None,
    } for comment in ToDoComment.objects.filter(
        todo__patient_id=patient_id).select_related('user').order_by('id')]

    encounters = []
    for encounter in (Encounter.objects
                      .filter(patient_id=patient_id)
                      .only('id', 'starttime', 'transcript', 'note')
                      .prefetch_related(Prefetch(
                          'encounter_events',
                          queryset=EncounterEvent.objects.order_by('datetime', 'id'),
                      ))
                      .order_by('id')):
        events = [{
            'id': event.id,
            'datetime': _iso_z(event.datetime),
            'summary': event.summary,
        } for event in encounter.encounter_events.all() if event.summary]
        if not (encounter.transcript or encounter.note or events):
            continue
        encounters.append({
            'id': encounter.id,
            'start_time': _iso_z(encounter.starttime),
            'transcript': encounter.transcript or '',
            'note': encounter.note or '',
            'events': events,
        })

    # One list for both server tables. Their ids are separate sequences, so
    # the app keys a row by (kind, id), never by id alone.
    activities = [{
        'kind': 'problem',
        'id': row.id,
        'problem_id': row.problem_id,
        'todo_id': None,
        'text': row.activity or '',
        'author_name': _search_display_name(row.author),
        'created_on': _iso_z(row.created_on) if row.created_on else None,
    } for row in ProblemActivity.objects.filter(
        problem__patient_id=patient_id).select_related('author').order_by('id')]
    activities += [{
        'kind': 'todo',
        'id': row.id,
        'problem_id': None,
        'todo_id': row.todo_id,
        'text': row.activity or '',
        'author_name': _search_display_name(row.author),
        'created_on': _iso_z(row.created_on) if row.created_on else None,
    } for row in TodoActivity.objects.filter(
        todo__patient_id=patient_id).select_related('author').order_by('id')]

    physicians = PatientController.objects.filter(
        patient_id=patient_id).values_list('physician_id', flat=True)
    own_or_shared = Q(patient_id=patient_id) | (Q(author_id__in=physicians) & Q(is_all=True))
    visible_tabs = MyStoryTab.objects.filter(own_or_shared, private=False)
    visible_components = MyStoryTextComponent.objects.filter(
        own_or_shared, private=False, tab__in=visible_tabs)
    my_story = [{
        'id': entry.id,
        'component_id': entry.component_id,
        'component_name': entry.component.name or '',
        'tab_name': entry.component.tab.name if entry.component.tab else '',
        'text': entry.text or '',
        'author_name': _search_display_name(entry.author),
        'datetime': _iso_z(entry.datetime) if entry.datetime else None,
    } for entry in MyStoryTextComponentEntry.objects.filter(
        patient_id=patient_id, component__in=visible_components,
    ).select_related('component', 'component__tab', 'author').order_by('id')]

    return {
        'is_active': bool(is_active),
        'summary': summary or '',
        'problems': problems,
        'notes': notes,
        'todos': todos,
        'comments': comments,
        'encounters': encounters,
        'activities': activities,
        'my_story': my_story,
    }


def _search_documents(patient_id, after=None):
    """This chart's documents in id order with their extracted text, as many
    as fit `_SEARCH_DOCUMENT_TEXT_BUDGET` -> (documents, next_after).

    `next_after` is the id to send back as `documents_after`, or None when
    this page ends the list. Pages are cut in id order, never by skipping a
    large document for smaller ones behind it, or the cursor would pass over
    it. At least one document is always returned, so a single very large
    fax cannot stall the paging.

    `text` is null for a document nobody has read yet and "" for one read and
    found blank; the app counts the first kind as "not read" in its results.
    """
    from django.db.models.functions import Length

    rows = Document.objects.filter(patient_id=patient_id)
    if after is not None:
        rows = rows.filter(id__gt=after)

    # Decide what fits from the lengths alone, before any text leaves MySQL.
    sized = list(rows.annotate(text_chars=Length('extracted_text')).order_by(
        'id').values_list('id', 'text_chars'))
    chosen, used = [], 0
    for document_id, chars in sized:
        # 4 bytes per character is UTF-8's worst case; OCR text is nearly all
        # ASCII, so this over-counts, in the safe direction.
        cost = (chars or 0) * 4
        if chosen and used + cost > _SEARCH_DOCUMENT_TEXT_BUDGET:
            break
        chosen.append(document_id)
        used += cost
    next_after = chosen[-1] if len(chosen) < len(sized) else None

    documents = [{
        'id': document.id,
        'name': document.document_name or '',
        'original_file_name': document.original_file_name or '',
        'created_on': _iso_z(document.created_on) if document.created_on else None,
        'labels': [label.name for label in document.labels.all() if label.name],
        'text': document.extracted_text,
    } for document in (Document.objects
                       .filter(id__in=chosen)
                       .only('id', 'document_name', 'original_file_name',
                             'created_on', 'extracted_text')
                       .prefetch_related('labels')
                       .order_by('id'))]
    return documents, next_after


@csrf_exempt
@login_required
@gzip_page
def mobile_search_charts(request):
    """GET -> every patient this login may search, whether the account is
    active, and when the chart's searchable text last changed.

    `{success, server_time, patients: [{id, is_active, changed_at}]}`: one row
    per patient in `_accessible_patient_ids` (every patient, for an admin).
    `changed_at` is null when nothing has been recorded for the chart since
    the stamp system shipped; a Mac that has never indexed that chart
    downloads it anyway.

    **The list is also the access list.** The app answers a search only from
    charts on it, so a clinic Mac shared by two logins never shows one login's
    patients to the other, and a chart this login loses access to leaves its
    search at the next check.

    Inactive patients are listed with `is_active: false` rather than left
    out: the home search covers active accounts only (owner decision
    2026-10-21), but a chart's own Search tab works for an inactive patient
    too, and a patient made active again must appear without waiting for a
    change to their chart.

    Read-only: no patient stamp; stays in StampCoverageSweepTests.GET_ONLY.
    """
    from django.contrib.auth.models import User
    from django.utils import timezone

    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    if _role_of(request.user) not in _SEARCH_STAFF_ROLES:
        return JsonResponse({'error': 'staff_only'}, status=403)

    # Captured BEFORE the reads, the same contract as patient_full: a client
    # comparing answers can only re-download, never miss a write.
    server_time = timezone.now()

    accessible = _accessible_patient_ids(request.user)
    if accessible is None:
        accessible = UserProfile.objects.filter(role='patient').values_list(
            'user_id', flat=True)

    changed = _search_changed_at(accessible)
    patients = [{
        'id': patient_id,
        'is_active': is_active,
        'changed_at': _iso_z(changed[patient_id]) if patient_id in changed else None,
    } for patient_id, is_active in User.objects.filter(
        id__in=accessible).order_by('id').values_list('id', 'is_active')]

    return JsonResponse({
        'success': True,
        'server_time': _iso_z(server_time),
        'patients': patients,
    })


@csrf_exempt
@login_required
@gzip_page
def mobile_patient_search_text(request, patient_id):
    """GET [?documents_after=<id>] -> one chart's searchable text, for the
    app's local search index.

    `{success, server_time, changed_at, patient_id, is_active, summary,
    problems, notes, todos, comments, encounters, activities, my_story,
    documents, documents_next}`. See `_search_chart_text` for what each list
    holds and why, and `_search_documents` for the document pages: when
    `documents_next` is not null the app asks again with
    `documents_after=<documents_next>`, and that answer carries ONLY the
    documents (plus `server_time`, `changed_at`, `patient_id`).

    `changed_at` is the same value `mobile_search_charts` lists for this
    patient, read BEFORE the chart is: the app stores it with the text, so a
    write landing mid-read makes the chart look changed again at the next
    check rather than vanishing from search.

    Gzip-compressed for clients that accept it (URLSession does): this is the
    largest payload in the API, and text compresses about fourfold.

    Read-only: no patient stamp; stays in StampCoverageSweepTests.GET_ONLY.
    """
    from django.utils import timezone

    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    if _role_of(request.user) not in _SEARCH_STAFF_ROLES:
        return JsonResponse({'error': 'staff_only'}, status=403)
    if not _assert_patient_access(request.user, patient_id):
        # 403 for unknown and inaccessible ids alike, revealing nothing. 404
        # stays the answer of a server without this route, which the app
        # reads as "no search feed on this server".
        return JsonResponse({'error': 'patient_unavailable'}, status=403)
    patient_id = int(patient_id)

    documents_after = None
    raw_after = (request.GET.get('documents_after') or '').strip()
    if raw_after:
        try:
            documents_after = int(raw_after)
        except ValueError:
            return JsonResponse(
                {'error': 'documents_after must be an integer'}, status=400)

    server_time = timezone.now()
    changed_at = _search_changed_at([patient_id]).get(patient_id)

    documents, documents_next = _search_documents(patient_id, after=documents_after)
    body = {
        'success': True,
        'server_time': _iso_z(server_time),
        'changed_at': _iso_z(changed_at) if changed_at else None,
        'patient_id': patient_id,
        'documents': documents,
        'documents_next': documents_next,
    }
    if documents_after is None:
        body.update(_search_chart_text(patient_id))
    return JsonResponse(body)


# ---------- OpenEMR patient link ----------

_OPENEMR_LINKS_LOGGER = logging.getLogger('smallbrain.openemr_links')

_OPENEMR_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _openemr_link_body(link):
    if link is None:
        return {'success': True, 'linked': False}
    by = link.confirmed_by
    return {
        'success': True,
        'linked': True,
        'openemr_patient_uuid': link.openemr_patient_uuid,
        'confirmed_at': _iso_z(link.confirmed_at),
        'confirmed_by_id': by.id if by else None,
        'confirmed_by_name': (by.get_full_name() or by.username) if by else None,
    }


def _log_openemr_link(message, request, patient_id, uuid, previous_uuid=None):
    _OPENEMR_LINKS_LOGGER.info(json.dumps({
        'severity': 'INFO',
        'message': message,
        'patient_id': int(patient_id),
        'actor_id': request.user.id,
        'openemr_patient_uuid': uuid,
        'previous_openemr_patient_uuid': previous_uuid,
        'serviceContext': {'service': 'smallbrain-api'},
    }))


@csrf_exempt
@login_required
def mobile_openemr_patient_link(request, patient_id):
    """Which OpenEMR chart this patient is (emr.OpenEMRPatientLink).

    GET    -> `{success, linked}`, plus `openemr_patient_uuid`,
              `confirmed_at`, `confirmed_by_id`, `confirmed_by_name` when
              linked.
    PUT    `{openemr_patient_uuid}` -> confirm the link; same body back.
    DELETE -> remove a wrong link; `{success, linked: false}`.

    The app reads this when ⌃O runs or the check-in sheet opens, and writes
    it only after a staff member has picked the OpenEMR chart from a list of
    candidates (⌃O's sheet, or the check-in sheet from 2026-12-04). Patients
    may read their own link but never write one.

    PUT on an already-linked patient replaces the link (the old uuid is
    logged); PUT of the uuid it already holds changes nothing. An OpenEMR
    chart already linked to ANOTHER Small Brain patient is refused with 409
    `openemr_chart_already_linked`, which does not say whose it is: the
    caller may not have access to that patient.

    Removing a link, or replacing it with another chart, also forgets what
    registration brought in from the old chart and nobody confirmed
    (`emr.registration.forget_openemr`, in the same transaction): a wrong
    link must never put another person's address or insurance in front of
    this patient on the check-in iPad.

    The link itself is not stamped (StampCoverageSweepTests.ALLOWLIST): it is
    not part of patient_full and the app reads it fresh. When forgetting
    removed or changed registration rows, the stamp moves, as it does for
    every other registration write.
    """
    from django.db import IntegrityError
    from django.utils import timezone
    from emr import registration as registration_rules
    from emr.models import OpenEMRPatientLink

    if request.method not in ('GET', 'PUT', 'DELETE'):
        return JsonResponse({'error': 'GET, PUT or DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    link = (OpenEMRPatientLink.objects
            .select_related('confirmed_by')
            .filter(patient_id=patient_id)
            .first())

    if request.method == 'GET':
        return JsonResponse(_openemr_link_body(link))

    if _role_of(request.user) == 'patient':
        return JsonResponse({'error': 'Staff only'}, status=403)

    if request.method == 'DELETE':
        if link is not None:
            removed = link.openemr_patient_uuid
            patient = link.patient
            with transaction.atomic():
                link.delete()
                forgot = registration_rules.forget_openemr(patient, request.user)
            if any(forgot.values()):
                touch_patient_stamp(patient.id)
            _log_openemr_link('openemr_link_removed', request, patient_id, None, removed)
        return JsonResponse(_openemr_link_body(None))

    body = _parse_body(request)
    raw = body.get('openemr_patient_uuid')
    uuid = raw.strip().lower() if isinstance(raw, str) else ''
    if not _OPENEMR_UUID_RE.match(uuid):
        return JsonResponse(
            {'error': 'openemr_patient_uuid must be a UUID'}, status=400)

    if link is not None and link.openemr_patient_uuid == uuid:
        return JsonResponse(_openemr_link_body(link))

    if (OpenEMRPatientLink.objects
            .filter(openemr_patient_uuid=uuid)
            .exclude(patient_id=patient_id)
            .exists()):
        return JsonResponse(
            {'error': 'openemr_chart_already_linked'}, status=409)

    previous = link.openemr_patient_uuid if link is not None else None
    if link is None:
        link = OpenEMRPatientLink(patient_id=int(patient_id))
    link.openemr_patient_uuid = uuid
    link.confirmed_by = request.user
    link.confirmed_at = timezone.now()
    forgot = {}
    try:
        with transaction.atomic():
            link.save()
            if previous is not None:
                # Another chart replaces the old one: its imports go too.
                forgot = registration_rules.forget_openemr(link.patient, request.user)
    except IntegrityError:
        # Another request linked this chart (or this patient) in between.
        return JsonResponse(
            {'error': 'openemr_chart_already_linked'}, status=409)
    if any(forgot.values()):
        touch_patient_stamp(link.patient_id)

    _log_openemr_link('openemr_link_set', request, patient_id, uuid, previous)
    return JsonResponse(_openemr_link_body(link))


# ---------- Problem endpoints ----------

def _yesno_status(value, on_label, off_label):
    """Format a boolean as a human-readable status string for activity rows.
    Centralized so wording stays consistent across the mobile-API mutation
    endpoints; matches what the macOS app used to write locally pre-Bug-B."""
    return on_label if value else off_label


_USUAL_VITALS_LOGGER = logging.getLogger('smallbrain.usual_vitals')


def _role_of(user):
    try:
        return user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return None


def _apply_usual_vitals_safely(problem):
    """Pin the problem's usual vitals (`emr.usual_vitals`); returns how many.

    Best-effort by contract. It runs after the problem write has already
    succeeded, and the create endpoint has no client_uuid: an error escaping
    here would make the app retry a create the server already did and mint a
    duplicate problem. A failure costs the pins, never the problem.
    """
    try:
        return len(apply_usual_vitals(problem).pinned)
    except Exception:
        _USUAL_VITALS_LOGGER.exception('usual vitals failed for problem %s', problem.id)
        return 0


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_problem(request, patient_id):
    """POST {problem_name, concept_id?, icd10_code?, is_active?, is_controlled?} -> create Problem.

    Responds {success, id, auto_pinned}: `auto_pinned` counts the usual vitals
    pinned on creation, so the app knows to pull the chart's vitals now rather
    than at its next poll.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        patient_user = _get_patient(patient_id)
    except Exception:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    body = _parse_body(request)
    problem_name = body.get('problem_name', '').strip()
    if not problem_name:
        return JsonResponse({'error': 'problem_name is required'}, status=400)

    concept_id = body.get('concept_id', '') or ''
    icd10_code = body.get('icd10_code', '') or ''

    # Resolve a RETIRED concept to its active successor before anything else.
    #
    # The app creates problems from a bundled SNOMED core subset dated 202511,
    # while the current US release is 20260301. Sixteen of the 6,185 concepts it
    # offers were retired in between, and NONE of them map to an ICD — so
    # picking one (Active tuberculosis, Acute angle-closure glaucoma,
    # Endometriosis of pelvic peritoneum ...) produced a problem with no code,
    # the same shape as the 2026-08-21 field incident. Six of those sixteen have
    # a successor that does map.
    #
    # Storing the successor rather than merely borrowing its ICD is the point:
    # it stops new rows entering the database on dead concepts, so
    # `remap_retired_concepts` has nothing to clean up later and creation,
    # updating and the heal all agree on what "retired" means. The real fix for
    # the remaining ten is refreshing the bundled subset.
    if concept_id:
        from emr.retired_concepts import SnomedRetiredConcept
        successor = SnomedRetiredConcept.replacement_for(concept_id)
        if successor:
            concept_id = successor

    # The server decides what code is stored, not the client (2026-10-06).
    # This used to keep whatever non-empty code the client sent and only map
    # when it sent none — and every app build stamps a code locally from a
    # bundled map, so a build carrying a bad map wrote bad codes straight into
    # the database: category headers, WHO ICD-10 codes, `?` placeholders. A
    # billable code that is not an old map's pick is still kept as sent; that
    # is a deliberate choice (a staged Common Problem code). See emr.icd_codes.
    icd10_code = resolve_incoming_icd(
        concept_id, icd10_code, current='', concept_changed=True,
        context={
            'endpoint': 'create_problem',
            'patient_id': patient_user.id,
            'user_agent': request.META.get('HTTP_USER_AGENT', '')[:80],
        },
    )

    problem = Problem(
        patient=patient_user,
        problem_name=problem_name,
        concept_id=concept_id,
        icd10_code=icd10_code,
        is_active=body.get('is_active', True),
        is_controlled=body.get('is_controlled', False),
        # Derived, never read from the body: a physician creating a problem
        # has by definition vouched for it. This endpoint used to ignore the
        # field entirely, so a physician-created problem was always false
        # server-side however the client set it locally — the app showed
        # "Authenticated" until the next pull took it away.
        authenticated=is_attesting_actor(request.user),
    )
    problem.save()
    add_problem_activity(problem, request.user, f"Added problem: {problem_name}")
    auto_pinned = _apply_usual_vitals_safely(problem)
    return JsonResponse({'success': True, 'id': problem.id, 'auto_pinned': auto_pinned})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_update_problem(request, patient_id, problem_id):
    """PATCH {problem_name?, concept_id?, icd10_code?, is_active?, is_controlled?, old_problem_name?}.

    `authenticated` is NOT accepted here — see the comment at the field loop.
    """
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH required'}, status=405)
    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    body = _parse_body(request)

    # Snapshot pre-change values so we can emit accurate activity rows
    # comparing requested change against the prior state. Required because
    # `setattr` below overwrites the instance attributes before save.
    old_problem_name = problem.problem_name
    old_is_active = problem.is_active
    old_is_controlled = problem.is_controlled
    old_concept_id = (problem.concept_id or '').strip()

    from emr.retired_concepts import SnomedRetiredConcept

    for field in ('problem_name', 'old_problem_name'):
        if field in body:
            setattr(problem, field, body[field])

    # ---- Diagnosis codes: the server owns what the client cannot know ----
    #
    # A stale client silently reverted a server-side data heal on 2026-08-21.
    # `remap_retired_concepts` had advanced problem 25071 from the RETIRED
    # concept 64593003 to 271737000 (D64.9) at 11:17 EDT. At 17:28 a todo was
    # saved on that problem — `TodoFormView.save()` marks the parent problem
    # dirty — and the client pushed the pre-heal values it still held
    # (concept 64593003, icd10 ""). This loop wrote both verbatim, undoing the
    # heal, and the order requisition printed 17 seconds later with no ICD.
    # 292 of 293 sibling problems stayed healed; this one did not.
    #
    # The old auto-reheal below could not rescue it: a retired concept has no
    # map entry, so the blanking stuck. Hence two guards.

    # Guard 1: never let a client REGRESS an active concept to a retired one.
    # A client that has not pulled since a remap is not proposing a clinical
    # change, it is echoing a stale copy.
    if 'concept_id' in body:
        incoming_concept = (body.get('concept_id') or '').strip()
        current_concept = (problem.concept_id or '').strip()
        regressing = (
            incoming_concept
            and current_concept
            and incoming_concept != current_concept
            and SnomedRetiredConcept.replacement_for(incoming_concept) == current_concept
        )
        if not regressing:
            problem.concept_id = body['concept_id']

    # Guard 2: never let an EMPTY incoming code blank a code the server holds.
    # Clients send `icd10Code ?? ""` on every problem update, so an empty value
    # means "I have nothing", never "delete what you have".
    #
    # Guard 3 (2026-10-06): never STORE a code that is not billable ICD-10-CM,
    # and never let an old map's pick overwrite a repaired one. A non-empty
    # incoming code used to be honoured verbatim as "a real edit" — but the
    # client sends its locally-held code on every update, so a Mac that had
    # not pulled since a repair pushed the old code straight back (the same
    # stale-echo shape as the concept regression above). A billable code that
    # is not an old map's pick is still honoured.
    #
    # One more case lives in the helper: when the concept really changed and
    # the client sent no usable code, the code held here belongs to the OLD
    # concept, so it is replaced with the new concept's code (or blanked)
    # instead of being kept as a mismatched pair. A concept that was CLEARED
    # does not count as a change — clients also send `conceptId ?? ""`, and a
    # code-less shell problem pushed dirty must not take the code with it.
    new_concept = (problem.concept_id or '').strip()
    concept_really_changed = bool(new_concept) and new_concept != old_concept_id
    if 'icd10_code' in body or 'concept_id' in body:
        problem.icd10_code = resolve_incoming_icd(
            new_concept,
            body.get('icd10_code'),
            current=problem.icd10_code,
            concept_changed=concept_really_changed,
            context={
                'endpoint': 'update_problem',
                'problem_id': problem.id,
                'patient_id': problem.patient_id,
                'user_agent': request.META.get('HTTP_USER_AGENT', '')[:80],
            },
        )

    # `authenticated` is deliberately NOT in this list and must never be
    # added back. The flag is derived server-side from the actor's role
    # (emr.problem_authentication); the manual physician chip has its own
    # endpoint, `mobile_authenticate_problem`. The client sent this key on
    # EVERY problem update, so honouring it here meant a client that had not
    # pulled since a de-authentication would silently re-assert the flag —
    # the same stale-echo shape that reverted a concept_id heal on
    # 2026-08-21. Any value supplied here is ignored.
    for field in ('is_active', 'is_controlled'):
        if field in body:
            setattr(problem, field, body[field])
    problem.save()

    # Activity rows — one per changed field. Mirrors what the macOS app used
    # to write locally before Bug B made the server authoritative.
    if 'problem_name' in body and problem.problem_name != old_problem_name:
        add_problem_activity(
            problem, request.user,
            f'Problem renamed from "{old_problem_name}" to "{problem.problem_name}"'
        )
    if 'is_active' in body and problem.is_active != old_is_active:
        add_problem_activity(
            problem, request.user,
            f"Changed status to {_yesno_status(problem.is_active, 'Active', 'Inactive')}"
        )
    if 'is_controlled' in body and problem.is_controlled != old_is_controlled:
        add_problem_activity(
            problem, request.user,
            f"Changed control status to {_yesno_status(problem.is_controlled, 'Controlled', 'Not Controlled')}"
        )
    # A problem edit is a write to the problem itself, so it re-derives the
    # flag. No activity row for the derived flip — only the manual chip
    # writes one.
    apply_problem_authentication(request, problem)

    # A re-coded problem is, for its vitals, a new problem: pin what the new
    # concept usually carries. Compared after the guards above, so a stale
    # client echoing the concept it already had changes nothing here.
    auto_pinned = 0
    new_concept_id = (problem.concept_id or '').strip()
    if new_concept_id and new_concept_id != old_concept_id:
        auto_pinned = _apply_usual_vitals_safely(problem)
    return JsonResponse({'success': True, 'auto_pinned': auto_pinned})


# ---------- Problem Note endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@transaction.atomic
@touches_patient_stamp
def mobile_create_problem_note(request, patient_id, problem_id):
    """POST {note, note_type, client_uuid?} -> create ProblemNote."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    body = _parse_body(request)
    client_uuid = body.get('client_uuid')
    if client_uuid:
        if _key_held_by_another_chart(
                ProblemNote, client_uuid, patient_id, 'problem__patient_id'):
            return JsonResponse({'error': 'client_uuid_reused'}, status=409)
        existing = ProblemNote.objects.filter(client_uuid=client_uuid).first()
        if existing:
            return JsonResponse({'success': True, 'id': existing.id})

    note_text = body.get('note', '').strip()
    if not note_text:
        return JsonResponse({'error': 'note is required'}, status=400)

    note = ProblemNote(
        problem=problem,
        note=note_text,
        note_type=body.get('note_type', 'wiki'),
        client_uuid=client_uuid,
        author=request.user,
    )
    note.save()
    add_problem_activity(
        problem, request.user,
        f"Added {note.note_type} note: {note_text}"
    )

    if request.user.profile.role != 'physician':
        physician_controller = problem.patient.patient_physicians.first()
        physician = physician_controller.physician if physician_controller else None

        todo = ToDo(
            todo="Note added",
            patient=problem.patient,
            problem=problem,
            user=request.user,
        )
        todo.save()

        if physician:
            TaggedToDoOrder.objects.create(todo=todo, user=physician)

    # One of the three de-authenticating actions: a note written by anyone
    # other than a physician means the problem now reads differently than
    # when a physician last vouched for it. A physician's own note
    # authenticates instead. (The "Note added" alert todo minted just above
    # is part of this same write, not a second one.)
    apply_problem_authentication(request, problem, non_physician_clears=True)

    return JsonResponse({'success': True, 'id': note.id})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_update_problem_note(request, patient_id, problem_id, note_id):
    """PATCH {note?, note_type?} -> update; DELETE -> remove ProblemNote.

    Activity audit row is emitted on every successful mutation (mirrors what
    the macOS app used to write locally pre-Bug-B). Excerpt truncated to 200
    chars to keep the ProblemActivity row from ballooning on paste-heavy notes.
    """
    if request.method not in ('PATCH', 'POST', 'DELETE'):
        return JsonResponse({'error': 'PATCH or DELETE required'}, status=405)

    try:
        note = ProblemNote.objects.get(
            id=note_id,
            problem_id=problem_id,
            problem__patient_id=patient_id,
        )
    except ProblemNote.DoesNotExist:
        # DELETE on an already-gone row is success — lets the client retry safely
        # if its first DELETE response was lost mid-network.
        if request.method == 'DELETE':
            return JsonResponse({'success': True})
        return JsonResponse({'error': 'Note not found'}, status=404)

    problem = note.problem

    if request.method == 'DELETE':
        old_text = note.note or ''
        old_type = note.note_type or 'wiki'
        note.delete()
        excerpt = old_text[:200]
        suffix = '...' if len(old_text) > 200 else ''
        add_problem_activity(
            problem, request.user,
            f"Deleted {old_type} note: {excerpt}{suffix}"
        )
        # A delete is a write. Editing or removing a note is NOT one of the
        # three de-authenticating actions, so a non-physician doing it leaves
        # the flag exactly as it was; only creating a note clears it.
        apply_problem_authentication(request, problem)
        return JsonResponse({'success': True})

    # PATCH path
    body = _parse_body(request)
    has_note = 'note' in body
    has_type = 'note_type' in body
    if not has_note and not has_type:
        return JsonResponse({'error': 'At least one of note or note_type required'}, status=400)

    if has_note:
        new_text = (body.get('note') or '').strip()
        if not new_text:
            return JsonResponse({'error': 'note must be non-empty'}, status=400)
        note.note = new_text
    if has_type:
        # wiki↔history transitions are accepted; the audit row records the new type
        note.note_type = body.get('note_type') or 'wiki'
    note.save()

    excerpt = note.note[:200]
    suffix = '...' if len(note.note) > 200 else ''
    add_problem_activity(
        problem, request.user,
        f"Edited {note.note_type} note: {excerpt}{suffix}"
    )
    apply_problem_authentication(request, problem)
    return JsonResponse({'success': True})


# ---------- Problem Label endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_problem_label(request, patient_id, problem_id):
    """POST {name, css_class?} -> create ProblemLabel and add to problem."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        patient_user = _get_patient(patient_id)
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)
    except Exception:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    body = _parse_body(request)
    name = body.get('name', '').strip()
    if not name:
        return JsonResponse({'error': 'name is required'}, status=400)

    label = ProblemLabel(
        name=name,
        css_class=body.get('css_class', ''),
        author=request.user,
        patient=patient_user,
    )
    label.save()
    problem.labels.add(label)
    apply_problem_authentication(request, problem)
    return JsonResponse({'success': True, 'id': label.id})


# ---------- Problem Relationship endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_problem_relationship(request, patient_id):
    """POST {source_id, target_id} -> create ProblemRelationship."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    body = _parse_body(request)
    source_id = body.get('source_id')
    target_id = body.get('target_id')
    if not source_id or not target_id:
        return JsonResponse({'error': 'source_id and target_id are required'}, status=400)

    try:
        source = Problem.objects.get(id=source_id, patient_id=patient_id)
        target = Problem.objects.get(id=target_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    rel = ProblemRelationship(source=source, target=target)
    rel.save()
    # Both ends: the write changed how each problem reads, and a physician
    # who related them looked at both. Mirrors how `add_problem_activity`
    # fans out over a relationship's two endpoints in the legacy web path.
    apply_problem_authentication(request, source, target)
    return JsonResponse({'success': True, 'id': rel.id})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_delete_problem_relationship(request, patient_id, relationship_id):
    """DELETE -> remove one ProblemRelationship.

    Added 2026-08-30. Until now relationships could only be CREATED server-
    side, so a client-side removal was purely local and `upsert_relationship`
    re-materialised the row on the very next pull — the removal silently
    reverted within one poll cycle. The macOS app's new manage sheet makes
    removal a first-class action, so it needs a real path.

    Both endpoints of the relationship are verified to belong to `patient_id`,
    so a caller cannot delete another chart's row by guessing an id.

    Deliberately emits NO ProblemActivity row: relationship add/remove is one
    of the few audit categories the client still writes locally (see the
    activity-audit section of the app's CLAUDE.md). Emitting here too would
    produce two rows for one action.

    A DELETE on an already-gone row is success, so a client whose first
    response was lost can retry safely.
    """
    if request.method != 'DELETE':
        return JsonResponse({'error': 'DELETE required'}, status=405)

    try:
        rel = ProblemRelationship.objects.get(
            id=relationship_id,
            source__patient_id=patient_id,
            target__patient_id=patient_id,
        )
    except ProblemRelationship.DoesNotExist:
        return JsonResponse({'success': True})

    source, target = rel.source, rel.target
    rel.delete()
    apply_problem_authentication(request, source, target)
    return JsonResponse({'success': True})


# ---------- Todo endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_todo(request, patient_id):
    """POST {todo, problem_id?, due_date?, order?} -> create ToDo."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        patient_user = _get_patient(patient_id)
    except Exception:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    body = _parse_body(request)
    todo_text = body.get('todo', '').strip()
    if not todo_text:
        return JsonResponse({'error': 'todo is required'}, status=400)

    # Server-side belt for the todo->problem invariant (2026-08-07, the
    # c. diff orphan — todo 97702 arrived with no problem_id ten seconds
    # after its problem was created). Every client UI has required a problem
    # since 2026-07-02, so a create arriving without a resolvable problem_id
    # is always a client-side defect (the false-nil relationship read), and
    # an accepted orphan is PERMANENT: nothing re-links a null row, and every
    # pull propagates it to every machine. Rejecting is retryable — the
    # client keeps the todo dirty and re-pushes next cycle, by which time
    # the link is normally readable. iOS builds with the client-side fix
    # defer before ever sending this shape; the belt covers older builds.
    #
    # The lookup is patient-scoped (matching mobile_create_problem_relationship):
    # the previous unscoped get() could silently link another patient's
    # problem, and its DoesNotExist fallthrough silently orphaned the todo.
    problem_id = body.get('problem_id')
    if not problem_id:
        return JsonResponse(
            {'error': 'problem_id is required - every todo must be linked to a problem'},
            status=400,
        )
    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    from django.utils.dateparse import parse_datetime

    todo = ToDo(
        todo=todo_text,
        patient=patient_user,
        user=request.user,
        problem=problem,
    )
    due_date = body.get('due_date')
    if due_date:
        todo.due_date = parse_datetime(due_date)
    if 'order' in body:
        todo.order = body['order']
    todo.save()

    # Todo-side activity row + mirrored row on the linked problem if any.
    # Matches macOS pre-Bug-B behavior that wrote both rows locally.
    add_todo_activity(todo, request.user, f"Added todo: {todo_text}")
    if todo.problem is not None:
        add_problem_activity(
            todo.problem, request.user,
            f"Added todo: {todo_text}"
        )
    # One of the three de-authenticating actions.
    apply_problem_authentication(request, todo.problem, non_physician_clears=True)
    return JsonResponse({'success': True, 'id': todo.id})


def _todo_due_day(value):
    """A todo's due date as the calendar day the clinic reads it on. A due
    date is a day, not an instant; this is what its activity row compares
    and prints."""
    if value is None:
        return None
    from django.utils import timezone
    if timezone.is_naive(value):
        return value.date()
    return timezone.localtime(value).date()


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_update_todo(request, patient_id, todo_id):
    """PATCH {todo?, accomplished?, due_date?, order?, problem_id?}.

    Writes one TodoActivity row for each thing that actually changed — the
    text, the status, the due day, the problem — and none for a value sent
    again unchanged, which the app does for most of them on every edit.
    A changed `order` writes nothing.
    """
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH required'}, status=405)
    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    from django.utils.dateparse import parse_datetime

    body = _parse_body(request)

    # Snapshot fields that produce activity rows on change. Required so the
    # "renamed from X to Y" + accomplished-toggle rows reference the prior
    # state, not the post-save value.
    old_todo_title = todo.todo
    old_accomplished = todo.accomplished
    old_due_day = _todo_due_day(todo.due_date)
    # A todo can be MOVED between problems by this endpoint, and both ends
    # changed: one lost an order, the other gained one. Captured before the
    # write because `todo.problem` is reassigned below.
    old_problem = todo.problem

    if 'todo' in body:
        todo.todo = body['todo']
    if 'accomplished' in body:
        todo.accomplished = body['accomplished']
    if 'due_date' in body:
        todo.due_date = parse_datetime(body['due_date']) if body['due_date'] else None
    if 'order' in body:
        todo.order = body['order']
    if 'problem_id' in body:
        if body['problem_id']:
            try:
                # Scoped to this chart (2026-10-09): the lookup took any
                # patient's problem, and the move row below prints the
                # problem's name. Another chart's id is treated like an
                # unknown one — the todo stays where it was.
                todo.problem = Problem.objects.get(
                    id=body['problem_id'], patient_id=patient_id)
            except (Problem.DoesNotExist, TypeError, ValueError):
                pass
        else:
            todo.problem = None
    todo.save()

    # Title change -> todo-side rename row. No problem-side mirror, matching
    # macOS pre-Bug-B asymmetry (only the toggle mirrored onto the problem).
    if 'todo' in body and todo.todo != old_todo_title:
        add_todo_activity(
            todo, request.user,
            f'Todo name changed from "{old_todo_title}" to "{todo.todo}"'
        )

    # Accomplished toggle -> todo-side row + mirrored row on the linked
    # problem. Matches macOS pre-Bug-B behavior.
    if 'accomplished' in body and todo.accomplished != old_accomplished:
        status_word = 'accomplished' if todo.accomplished else 'not accomplished'
        add_todo_activity(
            todo, request.user,
            f"Updated status to {status_word}"
        )
        if todo.problem is not None:
            add_problem_activity(
                todo.problem, request.user,
                f'Todo "{todo.todo}" marked {status_word}'
            )

    # Due date -> todo-side row, as the legacy web wrote one. Compared as
    # calendar DAYS, not instants: the app sends the due date with every edit
    # of the todo, and a re-sent date that differs only in sub-day precision
    # must not write "changed" on each of them.
    if 'due_date' in body:
        new_due_day = _todo_due_day(todo.due_date)
        if new_due_day != old_due_day:
            if new_due_day is None:
                add_todo_activity(todo, request.user, "Removed due date")
            else:
                add_todo_activity(
                    todo, request.user,
                    f"Changed due date to {new_due_day:%b} {new_due_day.day}, {new_due_day.year}"
                )

    # Moved to another problem -> todo-side row naming both ends. (Reorder is
    # deliberately not logged: the legacy web's "Updated order of this todo."
    # rows said nothing a reader could use.)
    old_problem_id = old_problem.id if old_problem is not None else None
    # A todo moved onto a problem it was already ALSO for: that problem is
    # its home now, and the home problem is never also an extra. The old
    # home is not kept as an extra — a move is a move.
    if 'problem_id' in body and todo.problem_id and todo.problem_id != old_problem_id:
        TodoProblem.objects.filter(todo=todo, problem_id=todo.problem_id).delete()
    if 'problem_id' in body and todo.problem_id != old_problem_id:
        if old_problem is None:
            activity = f'Linked to problem "{todo.problem.problem_name}"'
        elif todo.problem is None:
            activity = f'Removed from problem "{old_problem.problem_name}"'
        else:
            activity = (
                f'Moved from problem "{old_problem.problem_name}" '
                f'to problem "{todo.problem.problem_name}"'
            )
        add_todo_activity(todo, request.user, activity)

    # An accomplished flip is the third de-authenticating action. Every OTHER
    # todo edit here — retitle, due date, reorder, moving it to another
    # problem — is a write that a physician's role authenticates but that a
    # non-physician's leaves untouched.
    accomplished_changed = (
        'accomplished' in body and todo.accomplished != old_accomplished
    )
    apply_problem_authentication(
        request, old_problem, todo.problem,
        non_physician_clears=accomplished_changed,
    )
    return JsonResponse({'success': True})


def _log_todo_requisition_output(request, patient_id, todo_id, verb):
    """Write the TodoActivity row for one order leaving the app on a
    requisition: '<verb> requisition signed by <provider>', or
    '<verb> requisition' when no provider resolves.

    The ROUTE picks the verb, never the body. A server that predates the
    download route answers 404 for it, so a download can go unrecorded
    there but can never be written down as a print.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    body = _parse_body(request)
    provider_id = body.get('provider_id')

    provider_name = ''
    if provider_id:
        provider = _staff_user(provider_id)
        if provider is not None:
            provider_name = provider.get_full_name() or provider.username

    if provider_name:
        activity = f"{verb} requisition signed by {provider_name}"
    else:
        activity = f"{verb} requisition"

    add_todo_activity(todo, request.user, activity)
    return JsonResponse({'success': True})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_log_todo_print(request, patient_id, todo_id):
    """POST {provider_id?: int} -> emits a 'Printed requisition' TodoActivity
    row. The app sends one per order on the paper after an Order Requisition
    print, so the audit trail stays server-authoritative (vs. an app-local
    ActivityLogEntry write).
    """
    return _log_todo_requisition_output(request, patient_id, todo_id, 'Printed')


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_log_todo_download(request, patient_id, todo_id):
    """POST {provider_id?: int} -> emits a 'Downloaded requisition'
    TodoActivity row. The app sends one per order in the file after the
    requisition's "Save document" has written the PDF. Same body, checks and
    wording as the print route; only the verb differs.
    """
    return _log_todo_requisition_output(request, patient_id, todo_id, 'Downloaded')


# ---------- Todo Comment endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_todo_comment(request, patient_id, todo_id):
    """POST {comment} -> create ToDoComment."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    body = _parse_body(request)
    comment_text = body.get('comment', '').strip()
    if not comment_text:
        return JsonResponse({'error': 'comment is required'}, status=400)

    comment = ToDoComment(
        todo=todo,
        user=request.user,
        comment=comment_text,
    )
    comment.save()
    # Link the activity row to the comment FK so legacy web-app activity
    # feeds can render the comment body inline. macOS ignores the FK
    # (RemoteTodoActivity has no `comment` field) — harmless either way.
    add_todo_activity(todo, request.user, "Added comment", comment=comment)
    return JsonResponse({'success': True, 'id': comment.id})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_update_todo_comment(request, patient_id, todo_id, comment_id):
    """PATCH {comment} -> change the text of a todo comment.

    The app has always let a comment be edited on screen, and nothing carried
    the edit here: it stayed on the Mac that made it (2026-10-09). This is
    the route it now comes through.

    Who may edit: a staff member who can see the chart may edit any comment
    on it, as the legacy web allowed; a patient may edit only their own. The
    todo's activity names whoever made the edit. Anything else answers 404 -
    never 403, which the app reads as "signed out" and would stop its whole
    push pass for.

    The comment keeps its original time. `ToDoComment.datetime` is `auto_now`,
    so a plain save would restamp it and move the comment to the bottom of
    the thread on every Mac that had not seen it yet; only the text column is
    written. The same text sent again is a success that writes nothing.
    """
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        comment = ToDoComment.objects.select_related('todo').get(
            id=comment_id, todo_id=todo_id, todo__patient_id=patient_id)
    except ToDoComment.DoesNotExist:
        return JsonResponse({'error': 'Comment not found'}, status=404)

    if _role_of(request.user) == 'patient' and comment.user_id != request.user.id:
        return JsonResponse({'error': 'Comment not found'}, status=404)

    body = _parse_body(request)
    new_text = (body.get('comment') or '').strip()
    if not new_text:
        return JsonResponse({'error': 'comment is required'}, status=400)

    if new_text == (comment.comment or ''):
        return JsonResponse({'success': True, 'updated': False})

    comment.comment = new_text
    comment.save(update_fields=['comment'])
    add_todo_activity(comment.todo, request.user, "Edited comment", comment=comment)
    return JsonResponse({'success': True, 'updated': True})


# ---------- Todo Label endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_todo_label(request, patient_id, todo_id):
    """POST {name, css_class?} -> create Label and add to todo."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    body = _parse_body(request)
    name = body.get('name', '').strip()
    if not name:
        return JsonResponse({'error': 'name is required'}, status=400)

    # Reuse an existing label rather than minting a new row every call. The old
    # unconditional create is why production accumulated 15 Label rows for 6
    # real categories (Imaging x5, Laboratory x3, Referral x2 ...), and it would
    # have multiplied once labelling was automated. Prefer the canonical global
    # row (is_all=True), then the lowest id, so every client converges on one.
    label = (
        Label.objects.filter(name__iexact=name)
        .order_by('-is_all', 'id')
        .first()
    )
    if label is None:
        label = Label.objects.create(
            name=name,
            css_class=body.get('css_class', ''),
            author=request.user,
        )
    # An existing label's css_class/is_all are left alone on purpose: one user
    # attaching a label must not recolour it for everyone.
    todo.labels.add(label)
    return JsonResponse({'success': True, 'id': label.id})


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_remove_todo_label(request, patient_id, todo_id, label_id):
    """DELETE -> take a label off ONE todo.

    There was no way to do this from the app: a label removed on screen was
    deleted locally, the server kept it, and the next pull put it back
    (2026-10-09).

    A `Label` is a shared vocabulary row - "Imaging" is one row for every todo
    in the practice - so this removes the link between this todo and the
    label and never the label itself. Idempotent: taking off a label the todo
    does not carry is a success, so a retried request cannot fail.

    Writes no activity row, like the route that adds one.
    """
    if request.method != 'DELETE':
        return JsonResponse({'error': 'DELETE required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    removed = todo.labels.filter(id=label_id).exists()
    if removed:
        todo.labels.remove(label_id)
    return JsonResponse({'success': True, 'removed': removed})


# ---------- Todo Member endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_add_todo_member(request, patient_id, todo_id):
    """POST {user_id} -> tag a staff member on a todo."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    body = _parse_body(request)
    user_id = body.get('user_id')
    if not user_id:
        return JsonResponse({'error': 'user_id is required'}, status=400)

    from django.contrib.auth.models import User
    try:
        member = User.objects.get(id=int(user_id))
    except User.DoesNotExist:
        return JsonResponse({'error': 'User not found'}, status=404)

    if member.id != int(patient_id) and _role_of(member) not in _SEARCH_STAFF_ROLES:
        # Tagging writes the person's name into this chart: staff, or the
        # chart's own patient, never another patient.
        return JsonResponse({'error': 'User not found'}, status=404)
    tto, created = TaggedToDoOrder.objects.get_or_create(todo=todo, user=member)
    # Only write the activity row on a fresh tag — get_or_create returning
    # an existing row means the member was already tagged, and emitting a
    # row in that case would be a phantom audit event.
    #
    # Wording (owner decision 2026-10-15): the app says "tagged", never
    # "member" or "joined", and the row's author already says who did it, so
    # the row names only the person tagged. Rows written before this keep
    # their old text ("<Name> - <role> joined this todo") — the activity
    # table is an audit record.
    if created:
        member_name = member.get_full_name() or member.username
        add_todo_activity(todo, request.user, f"Tagged {member_name}")
    return JsonResponse({'success': True, 'id': tto.id})


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_remove_todo_member(request, patient_id, todo_id, user_id):
    """DELETE -> untag a staff member from a todo."""
    if request.method != 'DELETE':
        return JsonResponse({'error': 'DELETE required'}, status=405)
    try:
        todo = ToDo.objects.get(id=todo_id, patient_id=patient_id)
    except ToDo.DoesNotExist:
        return JsonResponse({'error': 'Todo not found'}, status=404)

    # Fetch the row first so we can capture the member's display name for
    # the activity row. The previous bulk-filter-delete didn't load the
    # User, leaving us no way to write a meaningful audit string.
    try:
        tto = TaggedToDoOrder.objects.get(todo=todo, user_id=user_id)
    except TaggedToDoOrder.DoesNotExist:
        # Idempotent: same observable response as the old bulk-delete path
        # when the row doesn't exist — success, deleted=0, no activity row.
        return JsonResponse({'success': True, 'deleted': 0})

    member = tto.user
    member_name = member.get_full_name() or member.username
    tto.delete()
    # Was "Unpinned <Name>" before 2026-10-15 — see mobile_add_todo_member.
    # Not to be confused with the "Unpinned <vital>" PROBLEM activity that
    # apply_usual_vital_pins reads as an opt-out; that one is unchanged.
    add_todo_activity(todo, request.user, f"Untagged {member_name}")
    return JsonResponse({'success': True, 'deleted': 1})


# ---------- Observation Value endpoints ----------

@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_create_observation_value(request, patient_id, component_id):
    """POST {value_quantity, effective_datetime?} -> create ObservationValue."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        # Scoped to the URL's patient (Wave 2 hardening): previously an
        # unscoped global component lookup, so a value could land on a
        # different patient's chart while the stamp decorator bumped the
        # URL patient — cross-patient write + wrong change signal.
        component = ObservationComponent.objects.get(
            id=component_id, observation__subject_id=patient_id)
    except ObservationComponent.DoesNotExist:
        return JsonResponse({'error': 'Component not found'}, status=404)

    from django.utils.dateparse import parse_datetime

    body = _parse_body(request)
    value_quantity = body.get('value_quantity')
    if value_quantity is None:
        return JsonResponse({'error': 'value_quantity is required'}, status=400)

    # Idempotent retry (build 37+ clients send client_uuid = the value's
    # syncID): if this exact create already landed but the response was
    # lost, return the existing row instead of minting a duplicate clinical
    # reading. Scoped to the URL's patient like the component lookup above.
    # Absent/invalid client_uuid falls through to a plain create.
    import uuid as uuid_lib
    client_uuid = None
    raw_uuid = body.get('client_uuid')
    if raw_uuid:
        try:
            client_uuid = uuid_lib.UUID(str(raw_uuid))
        except (ValueError, AttributeError, TypeError):
            client_uuid = None
    if client_uuid:
        existing = ObservationValue.objects.filter(
            client_uuid=client_uuid,
            component__observation__subject_id=patient_id,
        ).first()
        if existing is not None:
            return JsonResponse({'success': True, 'id': existing.id, 'created': False})

    val = ObservationValue(
        component=component,
        value_quantity=value_quantity,
        author=request.user,
        client_uuid=client_uuid,
    )
    effective = body.get('effective_datetime')
    if effective:
        val.effective_datetime = parse_datetime(effective)
    from django.db import IntegrityError
    try:
        val.save()
    except IntegrityError:
        # Concurrent retry lost the unique-index race — the winner's row is
        # the idempotent answer.
        if client_uuid:
            existing = ObservationValue.objects.filter(
                client_uuid=client_uuid,
                component__observation__subject_id=patient_id,
            ).first()
            if existing is not None:
                return JsonResponse({'success': True, 'id': existing.id, 'created': False})
        raise
    return JsonResponse({'success': True, 'id': val.id, 'created': True})


def _emit_observation_audit(observation, user, activity):
    """Fan out a ProblemActivity row per pinned problem for the given
    observation. If the observation has no pins, write a single
    `problem=None` row to maintain the patient-scope legal trail.

    Per the PR-3 audit-routing decision (2026-06-08). Migration
    `0173_allow_null_problem_on_problem_activity` made the FK nullable
    specifically to support the unpinned case.
    """
    pins = list(ObservationPinToProblem.objects.filter(observation=observation))
    if pins:
        for pin in pins:
            add_problem_activity(pin.problem, user, activity)
    else:
        add_problem_activity(None, user, activity)


@csrf_exempt
@login_required
@transaction.atomic
@touches_patient_stamp
def mobile_create_observation(request, patient_id):
    """POST {name, code?, client_uuid?, components?: [{name, code?}],
    color?, graph?} -> get-or-create the patient's Observation (Wave 2,
    stranded-vitals fix).

    The server never had a create-observation endpoint — only create-VALUE,
    which needs the parent component's server id — so vitals entered against
    a locally-seeded parent could never acquire a server identity and were
    silently stranded on the entering machine (2026-07-09 incident). This
    endpoint is the parent-push target for the iOS pre-pass.

    Resolution order (never duplicates): client_uuid hit -> (patient, code)
    lowest-id -> case-insensitive name match (healing the code onto a
    legacy code-less row) -> create. The prod copy holds 19 duplicate
    (patient, code) groups from the legacy web era; lowest-id is the
    deterministic read rule for all of them.

    Safely callable as ENSURE-COMPONENTS: posting for an observation the
    client already knows resolves it and returns the full component map
    even when no row needed work — compound types recovered from legacy
    component-less records need exactly this.

    Concurrency: the whole body runs inside @transaction.atomic with a
    select_for_update() on the PATIENT row as the resolve-or-create mutex.
    Observation-row locks can't serialize the brand-new-create race (no row
    to lock; InnoDB gap-lock behavior is deadlock-prone), and a DB
    UniqueConstraint on (patient, code) is unimplementable here (MySQL has
    no partial indexes; custom observations legitimately share empty codes;
    the existing duplicate rows would block the migration).
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    body = _parse_body(request)
    name = (body.get('name') or '').strip()
    if not name:
        return JsonResponse({'error': 'name is required'}, status=400)
    code = (body.get('code') or '').strip() or None
    client_uuid = (body.get('client_uuid') or '').strip() or None

    from django.contrib.auth.models import User

    # Patient-row lock: the mutex around resolve-or-create. Held to the end
    # of the atomic block, so two concurrent POSTs for the same patient
    # serialize and the second resolves what the first created.
    try:
        patient_user = User.objects.select_for_update().get(id=patient_id)
    except User.DoesNotExist:
        return JsonResponse({'error': 'Patient not found'}, status=404)

    observation = None
    if client_uuid:
        observation = Observation.objects.filter(client_uuid=client_uuid).first()
        if observation is not None and observation.subject_id != int(patient_id):
            # A retried uuid must never resolve across patients.
            return JsonResponse({'error': 'Observation not found'}, status=404)
    if observation is None and code:
        observation = (Observation.objects
                       .filter(subject_id=patient_id, code=code)
                       .order_by('id').first())
    if observation is None:
        observation = (Observation.objects
                       .filter(subject_id=patient_id, name__iexact=name)
                       .order_by('id').first())
        if observation is not None and code and not (observation.code or '').strip():
            # Heal the LOINC code onto a legacy code-less row so the next
            # resolve takes the fast path (mirrors the iOS-side stamping in
            # upsertObservation).
            observation.code = code
            observation.save(update_fields=['code'])

    created = observation is None
    if created:
        observation = Observation(
            subject=patient_user,
            name=name,
            code=code,
            author=request.user,
            color=(body.get('color') or None),
            graph=(body.get('graph') or 'Line'),
            client_uuid=client_uuid,
        )
        observation.save()
    elif client_uuid and not observation.client_uuid:
        # Stamp the uuid onto the resolved row so a retried create resolves
        # by uuid even if the code/name later changes client-side.
        observation.client_uuid = client_uuid
        observation.save(update_fields=['client_uuid'])

    # Ensure-components: match requested components by code, then by
    # case-insensitive name containment (the iOS matching rules in
    # upsertObservationComponent); create the misses. With no components
    # requested and none existing, create one default mirroring the parent
    # so the response always carries a pushable component id.
    requested = body.get('components') or []
    if not isinstance(requested, list):
        return JsonResponse({'error': 'components must be a list'}, status=400)
    if not requested and not observation.observation_components.exists():
        requested = [{'name': name, 'code': code}]

    existing_components = list(observation.observation_components.all())
    for req in requested:
        req_name = (req.get('name') or '').strip()
        req_code = (req.get('code') or '').strip() or None
        match = None
        if req_code:
            match = next(
                (c for c in existing_components
                 if (c.component_code or '').strip() == req_code), None)
        if match is None and req_name:
            lower = req_name.lower()
            match = next(
                (c for c in existing_components
                 if c.name and (c.name.lower() == lower
                                or lower in c.name.lower()
                                or c.name.lower() in lower)), None)
        if match is None:
            match = ObservationComponent(
                observation=observation,
                name=req_name or name,
                component_code=req_code,
                author=request.user,
            )
            match.save()
            existing_components.append(match)
        elif req_code and not (match.component_code or '').strip():
            match.component_code = req_code
            match.save(update_fields=['component_code'])

    return JsonResponse({
        'success': True,
        'id': observation.id,
        'created': created,
        'components': [
            {'id': c.id, 'name': c.name or '', 'code': c.component_code or ''}
            for c in observation.observation_components.all().order_by('id')
        ],
    })


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_update_observation(request, patient_id, observation_id):
    """PATCH {comments?} -> update parent Observation fields.

    Today this only carries the `comments` field — the macOS UI surfaces it
    as "Note" for clinical context (e.g. "Left arm, sitting"). Empty string
    or null clears the note. Fans out audit rows per pinned problem (or
    problem=None if unpinned).
    """
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH required'}, status=405)

    try:
        observation = Observation.objects.get(id=observation_id, subject_id=patient_id)
    except Observation.DoesNotExist:
        return JsonResponse({'error': 'Observation not found'}, status=404)

    body = _parse_body(request)
    if 'comments' not in body:
        return JsonResponse({'error': 'comments field required'}, status=400)

    # Accept "" and null as the "clear" signal — both store as null in the DB
    # so a re-pull doesn't carry a phantom empty-string value back to the
    # client (which would defeat the preserveLocal guard on the macOS side).
    new_comments = body.get('comments')
    if new_comments == '':
        new_comments = None
    observation.comments = new_comments
    observation.save()

    if new_comments is None:
        msg = f"Cleared note on {observation.name or 'observation'}"
    else:
        excerpt = new_comments[:200]
        suffix = '...' if len(new_comments) > 200 else ''
        msg = f"Edited note on {observation.name or 'observation'}: {excerpt}{suffix}"
    _emit_observation_audit(observation, request.user, msg)

    return JsonResponse({'success': True})


def _observation_value_audit_row(value, observation, actor, action, old, new=None):
    """Durable record of an edit or delete — see ObservationValueAudit.

    `old` and `new` are (quantity, unit, effective_datetime) tuples; `new` is
    None for a delete. Called INSIDE the endpoint's transaction and, for a
    delete, BEFORE `value.delete()` (which nulls the instance's pk), so the
    row carries the value's id and a delete without its record can't commit.
    """
    author = value.author
    return ObservationValueAudit.objects.create(
        patient_id=observation.subject_id,
        observation_id_snapshot=observation.id,
        observation_code=(observation.code or '')[:10],
        observation_name=(observation.name or '')[:255],
        component_id_snapshot=value.component_id,
        value_id_snapshot=value.id,
        client_uuid=value.client_uuid,
        action=action,
        old_quantity=old[0],
        old_unit=(old[1] or '')[:45],
        old_effective_datetime=old[2],
        new_quantity=new[0] if new else None,
        new_unit=((new[1] or '')[:45]) if new else '',
        new_effective_datetime=new[2] if new else None,
        original_author=author,
        original_author_name=(author.get_full_name() or author.username) if author else '',
        actor=actor,
        actor_name=actor.get_full_name() or actor.username,
    )


@csrf_exempt
@login_required
@requires_patient_access
@transaction.atomic
@touches_patient_stamp
def mobile_update_observation_value(request, patient_id, value_id):
    """PATCH {value_quantity?, value_unit?, effective_datetime?} -> update;
    DELETE -> hard-remove ObservationValue.

    Auth chain: value -> component -> observation, with the observation's
    subject_id matching patient_id. Two audit records per change, both
    inside this transaction: the ProblemActivity fan-out per pinned problem
    (or problem=None) as before, and an ObservationValueAudit row with the
    old and new quantity/unit/time, the original author and the actor —
    the durable one, and the source of `deleted_observation_value_ids` in
    patient_full.
    """
    if request.method not in ('PATCH', 'POST', 'DELETE'):
        return JsonResponse({'error': 'PATCH or DELETE required'}, status=405)

    try:
        value = ObservationValue.objects.select_related(
            'component__observation', 'author',
        ).get(
            id=value_id,
            component__observation__subject_id=patient_id,
        )
    except ObservationValue.DoesNotExist:
        # DELETE on already-gone row is idempotent success — matches the
        # ProblemNote contract from PR-1.
        if request.method == 'DELETE':
            return JsonResponse({'success': True})
        return JsonResponse({'error': 'Value not found'}, status=404)

    observation = value.component.observation
    old = (value.value_quantity, value.value_unit, value.effective_datetime)

    if request.method == 'DELETE':
        # Snapshot for audit before destroy.
        old_quantity = value.value_quantity
        old_unit = value.value_unit or ''
        _observation_value_audit_row(
            value, observation, request.user, ObservationValueAudit.ACTION_DELETED, old=old,
        )
        value.delete()
        msg = f"Deleted {observation.name or 'observation'} reading: {old_quantity}{old_unit}"
        _emit_observation_audit(observation, request.user, msg)
        return JsonResponse({'success': True})

    # PATCH path
    from django.utils.dateparse import parse_datetime

    body = _parse_body(request)
    touched = False

    if 'value_quantity' in body:
        new_q = body.get('value_quantity')
        if new_q is None:
            return JsonResponse({'error': 'value_quantity cannot be null'}, status=400)
        value.value_quantity = new_q
        touched = True
    if 'value_unit' in body:
        value.value_unit = body.get('value_unit') or ''
        touched = True
    if 'effective_datetime' in body:
        effective = body.get('effective_datetime')
        if effective:
            value.effective_datetime = parse_datetime(effective)
            touched = True

    if not touched:
        return JsonResponse({'error': 'At least one field required'}, status=400)

    value.save()
    _observation_value_audit_row(
        value, observation, request.user, ObservationValueAudit.ACTION_EDITED, old=old,
        new=(value.value_quantity, value.value_unit, value.effective_datetime),
    )

    quantity_label = f"{value.value_quantity}{value.value_unit or ''}".strip()
    msg = f"Edited {observation.name or 'observation'} reading: {quantity_label}"
    _emit_observation_audit(observation, request.user, msg)

    return JsonResponse({'success': True})


@csrf_exempt
@login_required
def mobile_observation_value_audit(request, patient_id):
    """GET ?code=<LOINC> | ?observation_id=<id> -> this patient's edited and
    deleted readings on that observation, newest first, from
    ObservationValueAudit (the app's "Deleted & edited readings" section).

    Keyed by LOINC code first because one local record in the app can stand
    for several server observations sharing a code. Access-gated like the
    media proxies: a patient the caller can't see answers 404, uniform with
    not-found. Read-only — it stays in StampCoverageSweepTests.GET_ONLY.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    rows = ObservationValueAudit.objects.filter(patient_id=patient_id)
    code = (request.GET.get('code') or '').strip()
    observation_id = request.GET.get('observation_id')
    if code:
        rows = rows.filter(observation_code=code)
    elif observation_id:
        try:
            rows = rows.filter(observation_id_snapshot=int(observation_id))
        except (TypeError, ValueError):
            return JsonResponse({'error': 'observation_id must be an integer'}, status=400)
    else:
        return JsonResponse({'error': 'code or observation_id required'}, status=400)

    def quantity(q):
        return str(q) if q is not None else None

    def when(dt):
        return dt.isoformat() if dt else None

    entries = [{
        'id': row.id,
        'action': row.action,
        'value_id': row.value_id_snapshot,
        'observation_id': row.observation_id_snapshot,
        'observation_code': row.observation_code,
        'observation_name': row.observation_name,
        'old_quantity': quantity(row.old_quantity),
        'new_quantity': quantity(row.new_quantity),
        'old_unit': row.old_unit,
        'new_unit': row.new_unit,
        'old_effective_datetime': when(row.old_effective_datetime),
        'new_effective_datetime': when(row.new_effective_datetime),
        'original_author_name': row.original_author_name,
        'actor_name': row.actor_name,
        'created_on': _iso_z(row.created_on),
    } for row in rows.order_by('-created_on', '-id')[:500]]
    return JsonResponse({'success': True, 'entries': entries})


@csrf_exempt
@login_required
def mobile_todo_suggestions(request, patient_id, problem_id):
    """GET -> the todo titles the calling physician most often orders on this
    kind of problem, most often first, for the app's suggested todos.

    The rule and the owner's decisions are in `emr.todo_suggestions`; the rows
    come from `TodoSuggestionStat`, rebuilt by `build_todo_suggestion_stats`.
    This view only reads.

      * A patient the caller cannot see answers 404, uniform with not-found.
      * The CALLER's own habits, and physicians only: any other role gets an
        empty list, not an error, so the app needs no role logic of its own
        to stay quiet.
      * `settings.TODO_SUGGESTIONS_ENABLED = False` answers every request with
        an empty list and `enabled: false`: a switch for the whole practice
        that needs no app update.

    Each suggestion carries its rate (`orders` of the `opens` of this kind of
    problem) and two facts about THIS patient, so the app can decide what is
    worth showing: when they last had a todo with that title, and since when
    one has been open. Deciding is the app's job; nothing is filtered here
    beyond the evidence floor the table was built with.

    `due_months` is how many calendar months after the visit this physician
    usually makes the title due, or null when their due dates for it are not
    consistent (`emr.todo_suggestions.usual_due_months`). The app fills the
    1st of that month into the Add Todo sheet; for A1C it applies its own
    rule from the patient's last A1C instead. An older app ignores the key.

    A coded problem with no titles of its own gets those of the nearest
    broader diagnosis that has some (2026-12-15, `emr.snomed_hierarchy`):
    `based_on` names that diagnosis's key, null when the problem's own titles
    were used. `problem_key` is always the problem's own.

    Read-only: it stays in StampCoverageSweepTests.GET_ONLY.
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)
    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    if not getattr(settings, 'TODO_SUGGESTIONS_ENABLED', True):
        return JsonResponse({'success': True, 'enabled': False, 'suggestions': []})
    if _role_of(request.user) != 'physician':
        return JsonResponse({'success': True, 'enabled': True, 'suggestions': []})

    key, rows, based_on = suggestions_with_fallback(request.user.id, problem)
    history = patient_title_history(patient_id, [row.title_key for row in rows])

    def when(dt):
        return _iso_z(dt.astimezone(datetime.timezone.utc)) if dt else None

    suggestions = []
    for row in rows:
        last_ordered_on, pending_since = history.get(row.title_key, (None, None))
        suggestions.append({
            'title': row.title,
            'key': row.title_key,
            'orders': row.n_orders,
            'opens': row.n_opens,
            'patients': row.n_patients,
            'probability': round(row.n_orders / row.n_opens, 4),
            'last_ordered_on': when(last_ordered_on),
            'pending_since': when(pending_since),
            'due_months': row.usual_due_months,
        })
    return JsonResponse({
        'success': True,
        'enabled': True,
        'problem_key': key,
        'based_on': based_on,
        'built_on': when(rows[0].built_on) if rows else None,
        'suggestions': suggestions,
    })


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_observation_pin(request, patient_id, observation_id, problem_id):
    """POST -> create (or no-op if already pinned) ObservationPinToProblem;
    DELETE -> remove the pin.

    URL-coordinate identity: a pin is fully described by
    (observation_id, problem_id), so POST is naturally idempotent — repeat
    calls return the same row id with success=True. Audit is written
    directly to the target problem (NOT via the helper) because the action
    is intrinsically a problem-level annotation, not a value mutation.
    """
    if request.method not in ('POST', 'DELETE'):
        return JsonResponse({'error': 'POST or DELETE required'}, status=405)

    try:
        observation = Observation.objects.get(id=observation_id, subject_id=patient_id)
    except Observation.DoesNotExist:
        return JsonResponse({'error': 'Observation not found'}, status=404)

    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    if request.method == 'DELETE':
        # Idempotent delete: 200 success whether the row exists or not. The
        # macOS soft-delete queue depends on this so a retried DELETE after
        # a lost response doesn't strand the tombstone.
        deleted, _ = ObservationPinToProblem.objects.filter(
            observation=observation, problem=problem,
        ).delete()
        if deleted:
            add_problem_activity(
                problem, request.user,
                f"Unpinned {observation.name or 'observation'}"
            )
        # Even on a retry that finds nothing to delete: the intent is the same,
        # and without this the usual-vitals rule would put the pin back.
        record_opt_out(problem, observation, request.user)
        apply_problem_authentication(request, problem)
        return JsonResponse({'success': True})

    # POST path — get_or_create makes this idempotent. If the pin already
    # exists, no new ProblemActivity row is emitted (avoids audit noise from
    # client retries).
    pin, created = ObservationPinToProblem.objects.get_or_create(
        observation=observation,
        problem=problem,
        defaults={'author': request.user},
    )
    if created:
        add_problem_activity(
            problem, request.user,
            f"Pinned {observation.name or 'observation'} to this problem"
        )
    clear_opt_out(problem, observation)
    if created and _role_of(request.user) == 'physician':
        # A physician's pin may be the third chart that makes this pairing a
        # usual one; if so every chart with the problem gets it now.
        try:
            propagate_if_newly_qualified(pin)
        except Exception:
            _USUAL_VITALS_LOGGER.exception('usual vitals propagation failed for pin %s', pin.id)
    # The PIN is a direct child of the problem. Writing the observation or
    # its values is not — that is a chart-level write, not a problem one.
    apply_problem_authentication(request, problem)
    return JsonResponse({'success': True, 'id': pin.id, 'created': created})


PROBLEM_ORDER_MAX_IDS = 1000


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_problem_order(request, patient_id):
    """POST {"problem_ids": [...]} -> the chart's problem order (2026-11-24).

    The app's physician drags the Active list and sends that list, top to
    bottom. Each listed problem on THIS chart gets its position as
    `sort_order` (0, 1, 2, ...). Owner decisions:

    - **One order per chart**, shared by everyone, kept on the problems
      themselves. The legacy web's per-user `ProblemOrder` rows are not read
      or written.
    - **Physician only.** Anyone else gets JSON 404 `problem_order_forbidden`
      (never 403, which the app reads as signed out and retries forever).
    - **Problems not listed keep their place.** A problem added since the
      caller's list was made stays NULL, which the app shows at the top,
      newest first; inactive problems keep the place they had.
    - Ids that are not problems on this chart are ignored and returned in
      `ignored`, so another chart's ids in the body change nothing.
    - **Nothing else changes**: no activity row, no `authenticated` flag, no
      visit timeline. Reordering says nothing about the problems.

    A retry is harmless: the same list writes the same positions.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    if getattr(getattr(request.user, 'profile', None), 'role', None) != 'physician':
        return JsonResponse({'error': 'problem_order_forbidden'}, status=404)

    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'invalid_json'}, status=400)
    raw = body.get('problem_ids') if isinstance(body, dict) else None
    if not isinstance(raw, list) or len(raw) > PROBLEM_ORDER_MAX_IDS:
        return JsonResponse({'error': 'problem_ids_required'}, status=400)
    if any(isinstance(i, bool) or not isinstance(i, int) for i in raw):
        return JsonResponse({'error': 'problem_ids_required'}, status=400)

    ids = list(dict.fromkeys(raw))
    with transaction.atomic():
        found = {
            p.id: p for p in
            Problem.objects.select_for_update().filter(patient_id=patient_id, id__in=ids)
        }
        placed = [i for i in ids if i in found]
        changed = []
        for position, problem_id in enumerate(placed):
            problem = found[problem_id]
            if problem.sort_order != position:
                problem.sort_order = position
                changed.append(problem)
        if changed:
            Problem.objects.bulk_update(changed, ['sort_order'])

    return JsonResponse({
        'success': True,
        'order': placed,
        'ignored': [i for i in ids if i not in found],
        'updated': len(changed),
    })


@csrf_exempt
@login_required
@requires_patient_access
@touches_patient_stamp
def mobile_authenticate_problem(request, patient_id, problem_id):
    """POST -> a physician vouches for this problem as it currently reads.

    The manual half of the attestation rule in `emr.problem_authentication`.
    Everything else derives the flag from the actor's role on writes they
    were making anyway; this endpoint exists for the case with no other
    write behind it — a physician who READ the problem, found it correct,
    and wants to say so.

    Rules:
    - **Physician only.** 403 `authenticate_forbidden` for anyone else. The
      client hides the control for non-physicians, so a 403 here means a
      stale build or a hand-rolled request, not a normal flow.
    - **One-way.** There is no un-authenticate, by owner decision
      (2026-08-31): a physician has no reason to assert "I have NOT reviewed
      this." The flag comes off only when the rule clears it — a
      non-physician creating a note, creating a todo, or flipping a todo's
      accomplished status.
    - **Idempotent.** A repeat POST is success with `updated: False` and
      writes no second activity row.
    - **This is the ONLY path that writes an activity row for the flag.**
      Derived flips are silent; see the module docstring for why.

    Deliberately its own route rather than a field on
    `mobile_update_problem`: that endpoint no longer accepts `authenticated`
    at all, because the client sent the key on every problem update and a
    client that had not pulled since a de-authentication would silently
    re-assert the flag — the stale-echo shape that reverted a concept_id
    heal on 2026-08-21. A separate route means the intent has to be
    deliberate and cannot ride along with an unrelated edit.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        problem = Problem.objects.get(id=problem_id, patient_id=patient_id)
    except Problem.DoesNotExist:
        return JsonResponse({'error': 'Problem not found'}, status=404)

    if not is_attesting_actor(request.user):
        return JsonResponse({'error': 'authenticate_forbidden'}, status=403)

    if problem.authenticated:
        return JsonResponse({'success': True, 'authenticated': True, 'updated': False})

    problem.authenticated = True
    problem.save(update_fields=['authenticated'])
    add_problem_activity(
        problem, request.user,
        f"Changed authentication to {_yesno_status(True, 'Authenticated', 'Not Authenticated')}"
    )
    return JsonResponse({'success': True, 'authenticated': True, 'updated': True})


# ---------- My Tagged Todos endpoint ----------

@csrf_exempt
@login_required
def mobile_my_tagged_todos(request):
    """GET -> all non-accomplished todos where the current user is tagged."""
    import sys
    import traceback as tb
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    last_todo_id = None
    try:
        tagged_orders = (
            TaggedToDoOrder.objects
            .filter(user=request.user, todo__accomplished=False, todo__isnull=False)
            .select_related('todo', 'todo__patient', 'todo__patient__profile', 'todo__problem')
            .prefetch_related('todo__labels', 'todo__comments', 'todo__comments__user',
                              'todo__extra_problem_links')
        )

        accessible = _accessible_patient_ids(request.user)
        if accessible is not None:
            # A tag is not access to the chart it sits on.
            tagged_orders = tagged_orders.filter(todo__patient_id__in=accessible)
        todos = []
        for tto in tagged_orders:
            t = tto.todo
            last_todo_id = t.id if t else None
            members = []
            for m in TaggedToDoOrder.objects.filter(todo=t).select_related('user', 'user__profile'):
                member_role = ''
                member_username = ''
                member_full_name = ''
                if m.user_id:
                    try:
                        if m.user:
                            member_username = m.user.username
                            member_full_name = m.user.get_full_name()
                            if hasattr(m.user, 'profile'):
                                member_role = m.user.profile.role
                    except Exception:
                        pass
                members.append({
                    'id': m.id,
                    'user_id': m.user_id,
                    'username': member_username,
                    'user_name': member_full_name,
                    'role': member_role,
                    'status': m.status,
                    'created_on': m.created_on.isoformat() if m.created_on else None,
                })
            patient_name = ''
            if t.patient:
                try:
                    patient_name = t.patient.get_full_name()
                except Exception:
                    patient_name = ''
            problem_name = None
            if t.problem:
                try:
                    problem_name = t.problem.problem_name
                except Exception:
                    problem_name = None
            todos.append({
                'id': t.id,
                'todo': t.todo or '',
                'accomplished': t.accomplished,
                'accomplished_at': t.accomplished_at.isoformat() if t.accomplished_at else None,
                'due_date': t.due_date.isoformat() if t.due_date else None,
                'problem_id': t.problem_id if t.problem_id else None,
                'extra_problem_ids': [
                    x.problem_id for x in t.extra_problem_links.all()
                    if x.problem_id != t.problem_id
                ],
                'problem_name': problem_name,
                'patient_id': t.patient_id,
                'patient_name': patient_name,
                'order': t.order,
                'created_on': t.created_on.isoformat() if t.created_on else None,
                'labels': [{'id': l.id, 'name': l.name or '', 'css_class': l.css_class or ''} for l in t.labels.all()],
                'comments': [],
            })
            for c in t.comments.order_by('-datetime'):
                c_user_name = ''
                if c.user_id:
                    try:
                        c_user_name = c.user.get_full_name() if c.user else ''
                    except Exception:
                        pass
                todos[-1]['comments'].append({
                    'id': c.id,
                    'comment': c.comment or '',
                    'user_id': c.user_id,
                    'user_name': c_user_name,
                    'datetime': c.datetime.isoformat() if c.datetime else None,
                })
            todos[-1]['members'] = members

        return JsonResponse({'success': True, 'todos': todos})
    except Exception as exc:
        trace = tb.format_exc()
        # Make sure the traceback hits stderr so Cloud Run captures it.
        print(f"mobile_my_tagged_todos failed (last todo id={last_todo_id}): {exc}\n{trace}", file=sys.stderr, flush=True)
        return JsonResponse({
            'success': False,
            'error': str(exc),
            'last_todo_id': last_todo_id,
            'trace': trace,
        }, status=500)


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_mark_tagged_todo_viewed(request, patient_id, tagged_id):
    """POST -> mark the caller's own TaggedToDoOrder row viewed (status 1).

    First mobile write path for TaggedToDoOrder.status: until 2026-08 the
    iOS `markAsViewed` flip never left the device (no push path, and the
    web UI's status=1 line has been commented out for years), so prod held
    ZERO status=1 rows ever and the mobile home list's Viewed/Accomplished
    sections were unreachable (BUG_STALE_TAGGED_TODOS_2026-08.md addendum
    in the SBR1 repo).

    Rules:
    - Authorization is ownership: the row must belong to request.user.
      The patient_id URL kwarg exists for @touches_patient_stamp and is
      validated against the row's todo so the stamp can't bump a chart the
      write didn't touch (mobile_create_observation_value precedent).
    - Only the 0 ("new") -> 1 ("viewed") transition writes. Status 2
      (legacy web "completed") is never downgraded. A repeat POST is an
      idempotent no-op success with updated=False.
    - No activity row: viewing a todo is not a clinical action.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    try:
        tto = TaggedToDoOrder.objects.get(
            id=tagged_id, user=request.user, todo__patient_id=patient_id)
    except TaggedToDoOrder.DoesNotExist:
        return JsonResponse({'error': 'Tagged todo not found'}, status=404)

    if tto.status == 0:
        tto.status = 1
        tto.save(update_fields=['status'])
        return JsonResponse({'success': True, 'status': tto.status, 'updated': True})
    return JsonResponse({'success': True, 'status': tto.status, 'updated': False})


# ---------- Label Catalog endpoints ----------

@csrf_exempt
@login_required
def mobile_create_label(request):
    """POST {name, css_class?, is_all?} -> create a catalog Label."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    body = _parse_body(request)
    name = body.get('name', '').strip()
    if not name:
        return JsonResponse({'error': 'name is required'}, status=400)

    # Idempotent by name: a catalog is a set, so "create Laboratory" when one
    # already exists must return that one, not mint a rival row. Same converge
    # rule as mobile_create_todo_label (global first, then lowest id).
    label = (
        Label.objects.filter(name__iexact=name)
        .order_by('-is_all', 'id')
        .first()
    )
    if label is None:
        label = Label.objects.create(
            name=name,
            css_class=body.get('css_class', ''),
            author=request.user,
            is_all=bool(body.get('is_all', False)),
        )
    return JsonResponse({
        'success': True,
        'id': label.id,
        'name': label.name,
        'css_class': label.css_class,
        'is_all': label.is_all,
        'author_id': label.author_id,
    })


@csrf_exempt
@login_required
def mobile_update_label(request, label_id):
    """PATCH {name?, css_class?, is_all?} -> update a catalog Label."""
    if request.method not in ('PATCH', 'POST'):
        return JsonResponse({'error': 'PATCH or POST required'}, status=405)

    try:
        label = Label.objects.get(id=label_id)
    except Label.DoesNotExist:
        return JsonResponse({'error': 'Label not found'}, status=404)

    if label.is_all and not _has_clinic_standing(request.user):
        # A shared label appears on every chart that carries it.
        return JsonResponse({'error': 'Label not found'}, status=404)
    if not label.is_all and label.author_id != request.user.id:
        return JsonResponse({'error': 'Permission denied'}, status=403)

    body = _parse_body(request)
    shown_before = (label.name, label.css_class)
    if 'name' in body:
        label.name = body['name'].strip()
    if 'css_class' in body:
        label.css_class = body['css_class']
    if 'is_all' in body:
        label.is_all = bool(body['is_all'])
    label.save()
    if (label.name, label.css_class) != shown_before:
        # A rename or new colour shows on every chart carrying the label, and
        # each Mac's copy learns of changes from the stamp alone (2026-11-22).
        carrying = set(ToDo.objects.filter(labels=label).order_by()
                       .values_list('patient_id', flat=True))
        carrying.update(Document.objects.filter(labels=label, patient__isnull=False).order_by()
                        .values_list('patient_id', flat=True))
        touch_patient_stamps(carrying)
    return JsonResponse({
        'success': True,
        'id': label.id,
        'name': label.name,
        'css_class': label.css_class,
        'is_all': label.is_all,
        'author_id': label.author_id,
    })


# ---------------------------------------------------------------------------
# Analytics: batch event ingestion
# ---------------------------------------------------------------------------

@csrf_exempt
@login_required
def mobile_batch_events(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    from apps.analytics_app.models import UserEvent
    from dateutil.parser import isoparse

    body = json.loads(request.body)
    events_data = body.get('events', [])

    if not events_data:
        return JsonResponse({'success': True, 'count': 0})

    objects = []
    for e in events_data:
        meta = e.get('metadata')
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (json.JSONDecodeError, TypeError):
                pass

        objects.append(UserEvent(
            timestamp=isoparse(e['timestamp']),
            user=request.user,
            action=e['action'],
            entity_type=e.get('entity_type'),
            entity_id=e.get('entity_id'),
            metadata=meta,
            patient_session_id=e['patient_session_id'],
            sequence=e['sequence'],
            event_schema_version=e.get('event_schema_version', 1),
            app_version=e.get('app_version', 'unknown'),
        ))

    UserEvent.objects.bulk_create(objects)

    return JsonResponse({'success': True, 'count': len(objects)})


# ---------------------------------------------------------------------------
# Error reporting: batch ingestion → Cloud Logging → Cloud Error Reporting
# ---------------------------------------------------------------------------

# PHI scrub policy: the macOS client buffers caught errors locally and ships
# them here. We are the single redaction point before structured logs hit
# Cloud Logging. Stack traces, app/OS versions, and the hardware model are
# preserved verbatim — symbolication and grouping in Cloud Error Reporting
# need those intact. The `message` field and any URL paths inside it are
# scrubbed: numeric path components on /api/patient/<id>/... become
# <redacted>, and any standalone 5+ digit number is dropped (the macOS user
# id is 1-4 digits, and 5+ digit numbers are almost always patient/record
# remoteIDs). `recordPersistentID` is SHA-256 hashed because it's an
# opaque SwiftData identifier with no analytical value but could
# theoretically correlate back to a row in someone's local DB.

_ERROR_LOGGER = logging.getLogger('smallbrain.error_reporter')

_PATIENT_PATH_RE = re.compile(r'(/api/patient/)\d+')
_LONG_NUMERIC_RE = re.compile(r'\b\d{5,}\b')


def _scrub_phi_message(message):
    if not message:
        return message
    scrubbed = _PATIENT_PATH_RE.sub(r'\1<redacted>', message)
    scrubbed = _LONG_NUMERIC_RE.sub('<redacted>', scrubbed)
    return scrubbed


def _hash_persistent_id(pid):
    if not pid:
        return None
    return hashlib.sha256(pid.encode('utf-8')).hexdigest()[:16]


@csrf_exempt
@login_required
def mobile_batch_errors(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, TypeError):
        return JsonResponse({'error': 'invalid JSON'}, status=400)

    errors_data = body.get('errors', [])
    if not errors_data:
        return JsonResponse({'success': True, 'received': 0})

    for e in errors_data:
        app_version = e.get('app_version', 'unknown')
        payload = {
            'severity': 'ERROR',
            'message': _scrub_phi_message(e.get('message', '')),
            'errorType': e.get('error_type', 'unknown'),
            'recordType': e.get('record_type'),
            'recordPersistentIDHash': _hash_persistent_id(e.get('record_persistent_id')),
            'timestamp': e.get('timestamp'),
            'userId': e.get('user_id'),
            'appVersion': app_version,
            'osVersion': e.get('os_version'),
            'deviceModel': e.get('device_model'),
            'errorSchemaVersion': e.get('error_schema_version', 1),
            # serviceContext drives Cloud Error Reporting grouping. The
            # stackTrace is preserved verbatim — CER pattern-matches the
            # message field for stack frames, so we surface any trace text
            # into `message` (already scrubbed above) and keep the raw
            # `stackTrace` alongside for engineer review.
            'serviceContext': {
                'service': 'smallbrain-macos',
                'version': app_version,
            },
            'stackTrace': e.get('stack_trace'),
        }
        _ERROR_LOGGER.error(json.dumps(payload))

    return JsonResponse({'success': True, 'received': len(errors_data)})


# ---------------------------------------------------------------------------
# Terminology mapping
# ---------------------------------------------------------------------------

_ADVICE_NOISE = {
    'DESCENDANTS NOT EXHAUSTIVELY MAPPED',
    'MAP OF SOURCE CONCEPT IS CONTEXT DEPENDENT',
    'CONSIDER ADDITIONAL CODE TO IDENTIFY SPECIFIC CONDITION OR DISEASE',
    'POSSIBLE REQUIREMENT FOR AN EXTERNAL CAUSE CODE',
    'POSSIBLE REQUIREMENT FOR PLACE OF OCCURRENCE',
}


def _humanize_map_advice(advice):
    """Convert raw NLM map_advice strings into a short, clinician-friendly hint.
    Returns None when there's nothing useful to surface (e.g. plain 'ALWAYS X' defaults)."""
    if not advice:
        return None

    import re
    upper = advice.upper()

    # Age-based conditional rules
    m = re.search(r'AGE AT ONSET[^|]*BEFORE\s+(\d+(?:\.\d+)?)\s+DAYS', upper)
    if m:
        days = int(float(m.group(1)))
        return f'Neonatal (< {days} days)' if days <= 29 else f'Onset before {days} days'
    m = re.search(r'AGE AT ONSET[^|]*BEFORE\s+(\d+(?:\.\d+)?)\s+YEARS', upper)
    if m:
        return f'Onset before {int(float(m.group(1)))} years'
    m = re.search(r'AGE AT ONSET[^|]*OVER\s+(\d+(?:\.\d+)?)\s+YEARS', upper)
    if m:
        return f'Onset after {int(float(m.group(1)))} years'

    # Sex-based conditional rules
    if 'FEMALE' in upper and 'MALE' not in re.sub(r'FEMALE', '', upper):
        return 'Female only'
    if re.search(r'\bMALE\b', upper) and 'FEMALE' not in upper:
        return 'Male only'

    # Trimester / pregnancy rules
    if 'TRIMESTER' in upper:
        if 'FIRST' in upper:
            return 'First trimester'
        if 'SECOND' in upper:
            return 'Second trimester'
        if 'THIRD' in upper:
            return 'Third trimester'

    # Plain "ALWAYS X" defaults → drop standard noise modifiers
    if upper.startswith('ALWAYS'):
        return None

    return None


@login_required
def get_snomed_to_icd10(request):
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)

    concept_id = request.GET.get('concept_id', '').strip()
    if not concept_id:
        return JsonResponse({'error': 'concept_id query parameter is required'}, status=400)

    from emr.models import SnomedIcd10Map

    rows = SnomedIcd10Map.objects.filter(
        snomed_concept_id=concept_id
    ).exclude(
        map_advice__icontains='NON-BILLABLE'
    ).exclude(
        map_advice__icontains='ADDITIONAL DIGITS REQUIRED'
    ).order_by('map_group', 'map_priority')

    # Offer only codes that can be stored. This feeds the Settings -> Common
    # Problems picker, whose choice is then sent as a problem's code on create;
    # before 2026-10-06 it listed category headers, WHO codes and `?`
    # placeholders straight from the table. No reference list -> no filtering.
    billable = billable_codes()

    # Dedupe by icd10_code: keep the first (lowest map_group/map_priority) per unique target.
    seen = set()
    result = []
    for row in rows:
        if row.icd10_code in seen:
            continue
        if billable is not None and row.icd10_code not in billable:
            continue
        seen.add(row.icd10_code)
        result.append({
            'code': row.icd10_code,
            'name': row.icd10_code,
            'advice': _humanize_map_advice(row.map_advice),
        })

    return JsonResponse(result, safe=False)


@csrf_exempt
@login_required
def mobile_patient_changed(request, patient_id):
    """GET ?cursor=<ISO8601> -> {changed, server_time}.

    Check-mode poll for the active-patient live sync. `changed` is True when
    the patient's PatientMutationStamp postdates `cursor` (see the stamp
    model docstring for why this is a stamp read, not a MAX() over activity
    tables). One indexed point read per poll.

    Contract details the client relies on:
    - Missing cursor -> changed=True (pull and establish one).
    - Missing stamp row -> changed=False (nothing recorded since the stamp
      system shipped; the client's initial full pull covers history).
    - `server_time` is captured before the stamp read; the client feeds it
      back as the next cursor, so it can only over-pull, never miss. Emitted
      Z-suffixed (not +00:00) so it survives a query string un-encoded.
    - No access / unknown patient -> 403 `patient_unavailable` (uniform, so
      nothing about the id is revealed). 404/410 are RESERVED for the
      route-level kill switch (Bucket G) — a patient-level denial must
      never masquerade as the route being disabled.
    """
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime
    from datetime import timezone as dt_timezone

    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    if not _assert_patient_access(request.user, patient_id):
        # 403, deliberately NOT 404 (Step 0.7 discriminator, 2026-07-17):
        # the client's poll kill switch keys on 404/410 to detect the ROUTE
        # being disabled server-side (Bucket G rollback). A patient-level
        # denial answering 404 would silently kill polling for the whole
        # session over one bad selection. Uniform 403 for both nonexistent
        # and inaccessible ids (reveals nothing about which), which current
        # clients route to the harmless transient-backoff path; Phase 3
        # classifies it explicitly.
        return JsonResponse({'error': 'patient_unavailable'}, status=403)

    server_time = timezone.now()

    cursor_raw = request.GET.get('cursor')
    if not cursor_raw:
        return JsonResponse({'changed': True, 'server_time': _iso_z(server_time)})

    cursor = parse_datetime(cursor_raw)
    if cursor is None and ' ' in cursor_raw and 'T' in cursor_raw:
        # A '+' in an un-percent-encoded query string decodes to a space; a
        # T-separated ISO8601 string can't legitimately contain one.
        cursor = parse_datetime(cursor_raw.replace(' ', '+'))
    if cursor is None:
        return JsonResponse({'error': 'invalid cursor'}, status=400)
    if timezone.is_naive(cursor):
        cursor = timezone.make_aware(cursor, dt_timezone.utc)

    stamp_at = PatientMutationStamp.objects.filter(
        patient_id=patient_id,
    ).values_list('last_mutation_at', flat=True).first()

    changed = bool(stamp_at is not None and stamp_at > cursor)
    return JsonResponse({'changed': changed, 'server_time': _iso_z(server_time)})


# ---------- Fax (RingCentral) ----------
#
# Orders go out by fax from the requisition sheet (2026-11-12). The app
# uploads the PDF it would have printed with a recipient picked from the
# practice's directory; this server hands it to RingCentral with the one
# clinic credential (`emr.ringcentral_fax`), keeps a row per transmission,
# and writes the todo Activity rows.
#
# A fax settles minutes after it is accepted, and nothing schedules work on
# this service, so status is refreshed LAZILY: the sender's app asks for its
# recent transmissions, and each one still queued is checked with RingCentral
# then (at most every `_FAX_RECHECK_SECONDS`).

_FAX_LOGGER = logging.getLogger('smallbrain.fax')
_FAX_MAX_BYTES = 20 * 1024 * 1024
_FAX_RECHECK_SECONDS = 10
_FAX_RECENT_HOURS = 48
# How long a row may sit in `sending` before another request may take it
# over: longer than the RingCentral call's own timeout, so a slow first
# request is never raced.
_FAX_SENDING_GRACE_SECONDS = 90


def _fax_caller_is_staff(user):
    return _role_of(user) in _SEARCH_STAFF_ROLES


def _normalize_fax_number(raw):
    """Digits with the US country code ("15865551234"), or None when `raw`
    is not a North American fax number. Never guesses: a number with the
    wrong count of digits is refused, not padded or trimmed."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if len(digits) == 10:
        digits = '1' + digits
    if len(digits) != 11 or digits[0] != '1':
        return None
    # Area code and exchange both start 2-9.
    if digits[1] in '01' or digits[4] in '01':
        return None
    return digits


def _display_fax_number(digits):
    if len(digits) == 11 and digits[0] == '1':
        return '%s-%s-%s' % (digits[1:4], digits[4:7], digits[7:])
    return digits


def _fax_recipient_json(recipient):
    return {
        'id': recipient.id,
        'name': recipient.name,
        'fax_number': recipient.fax_number,
        'display_number': _display_fax_number(recipient.fax_number),
        'note': recipient.note,
        'is_active': recipient.is_active,
        'delivered_count': recipient.delivered_count,
        # Where this place's records requests go (2026-12-03): null = not
        # known, its own id = this number, another id = that entry.
        'records_recipient_id': recipient.records_recipient_id,
    }


def _json_int_list(raw):
    try:
        values = json.loads(raw or '[]')
    except ValueError:
        return []
    return [v for v in values if isinstance(v, int)] if isinstance(values, list) else []


def _fax_transmission_json(row):
    try:
        todo_ids = json.loads(row.todo_ids or '[]')
    except ValueError:
        todo_ids = []
    return {
        'id': row.id,
        'client_uuid': row.client_uuid,
        'patient_id': row.patient_id,
        'status': row.status,
        'recipient_name': row.recipient_name,
        'fax_number': row.fax_number,
        'display_number': _display_fax_number(row.fax_number),
        'todo_ids': todo_ids,
        # An Office document faxed out (2026-11-18); None for a requisition.
        'document_id': row.document_id,
        # Chart documents faxed out together (2026-11-18); empty otherwise.
        'document_ids': _json_int_list(row.document_ids),
        'error': row.error,
        'page_count': row.page_count,
        'created_on': _iso_z(row.created_on) if row.created_on else None,
        'settled_on': _iso_z(row.settled_on) if row.settled_on else None,
    }


def _read_recipient_fields(body, existing=None):
    """(fields, error). The number must be typed twice and match: a single
    mistyped digit is the whole risk of this table."""
    fields = {}
    if 'name' in body or existing is None:
        name = str(body.get('name') or '').strip()
        if not name:
            return None, 'name_required'
        fields['name'] = name[:255]
    if 'note' in body:
        fields['note'] = str(body.get('note') or '').strip()[:255]
    if 'fax_number' in body or existing is None:
        number = _normalize_fax_number(body.get('fax_number'))
        if number is None:
            return None, 'invalid_fax_number'
        if existing is None or number != existing.fax_number:
            if _normalize_fax_number(body.get('fax_number_confirm')) != number:
                return None, 'fax_numbers_differ'
        fields['fax_number'] = number
    return fields, None


@csrf_exempt
@login_required
def mobile_fax_recipients(request):
    """GET -> {configured, recipients: [active entries], sets: [active sets]}.
    POST {name, fax_number, fax_number_confirm, note?} -> the new entry.

    Any staff role may read and add (owner decision 2026-11-12). A number
    already in the table answers 409 with the entry that has it — brought
    back into use if it had been retired — and never a second row.
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    from emr import ringcentral_fax
    from emr.models import FaxRecipient

    if request.method == 'GET':
        rows = FaxRecipient.objects.filter(is_active=True).order_by('name', 'id')
        answer = {
            'success': True,
            'configured': ringcentral_fax.is_configured(),
            'recipients': [_fax_recipient_json(r) for r in rows],
        }
        # Fax sets (2026-11-25). Absent, not empty, when switched off: an
        # app reads "no `sets`" as a server without sets and hides them.
        if _fax_sets_enabled():
            answer['sets'] = [_fax_set_json(fax_set) for fax_set in _active_fax_sets()]
        return JsonResponse(answer)
    if request.method != 'POST':
        return JsonResponse({'error': 'GET or POST required'}, status=405)

    fields, error = _read_recipient_fields(_parse_body(request))
    if error:
        return JsonResponse({'error': error}, status=400)
    existing = FaxRecipient.objects.filter(fax_number=fields['fax_number']).first()
    if existing is not None:
        if not existing.is_active:
            existing.is_active = True
            existing.updated_by = request.user
            existing.save(update_fields=['is_active', 'updated_by', 'updated_on'])
            _FAX_LOGGER.info(json.dumps({
                'event': 'fax_recipient_restored', 'recipient_id': existing.id,
                'actor_id': request.user.id}))
        return JsonResponse({
            'error': 'duplicate_fax_number',
            'existing': _fax_recipient_json(existing)}, status=409)
    recipient = FaxRecipient.objects.create(
        created_by=request.user, updated_by=request.user,
        note=fields.get('note', ''), name=fields['name'],
        fax_number=fields['fax_number'])
    _FAX_LOGGER.info(json.dumps({
        'event': 'fax_recipient_added', 'recipient_id': recipient.id,
        'name': recipient.name, 'fax_number': recipient.fax_number,
        'actor_id': request.user.id}))
    return JsonResponse({'success': True, 'recipient': _fax_recipient_json(recipient)})


@csrf_exempt
@login_required
def mobile_fax_recipient(request, recipient_id):
    """PATCH {name?, note?, fax_number?+fax_number_confirm,
    records_recipient_id?} -> the entry.
    DELETE -> retires it (kept so old transmissions still name it).

    A changed number starts the entry's delivered count again: the count
    says "this number has been proven", and a new number has not been.
    `records_recipient_id` says where this place's records requests go
    (2026-12-03): its own id, another active entry's, or null for not known.
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    from emr.models import FaxRecipient
    try:
        recipient = FaxRecipient.objects.get(id=recipient_id)
    except FaxRecipient.DoesNotExist:
        return JsonResponse({'error': 'Recipient not found'}, status=404)

    if request.method == 'DELETE':
        if recipient.is_active:
            recipient.is_active = False
            recipient.updated_by = request.user
            recipient.save(update_fields=['is_active', 'updated_by', 'updated_on'])
            _FAX_LOGGER.info(json.dumps({
                'event': 'fax_recipient_retired', 'recipient_id': recipient.id,
                'actor_id': request.user.id}))
        return JsonResponse({'success': True})
    if request.method != 'PATCH':
        return JsonResponse({'error': 'PATCH or DELETE required'}, status=405)

    body = _parse_body(request)
    fields, error = _read_recipient_fields(body, existing=recipient)
    if error:
        return JsonResponse({'error': error}, status=400)
    if 'records_recipient_id' in body:
        desk_id = body.get('records_recipient_id')
        if desk_id is None:
            fields['records_recipient'] = None
        else:
            desk = None
            if not isinstance(desk_id, bool):
                try:
                    desk = FaxRecipient.objects.filter(id=int(desk_id), is_active=True).first()
                except (TypeError, ValueError):
                    desk = None
            if desk is None:
                return JsonResponse({'error': 'records_recipient_not_found'}, status=400)
            fields['records_recipient'] = desk
    new_number = fields.get('fax_number', recipient.fax_number)
    if new_number != recipient.fax_number:
        clash = FaxRecipient.objects.filter(fax_number=new_number).exclude(id=recipient.id).first()
        if clash is not None:
            return JsonResponse({
                'error': 'duplicate_fax_number',
                'existing': _fax_recipient_json(clash)}, status=409)
        fields['delivered_count'] = 0
    before = {'name': recipient.name, 'fax_number': recipient.fax_number}
    for key, value in fields.items():
        setattr(recipient, key, value)
    recipient.updated_by = request.user
    recipient.save()
    _FAX_LOGGER.info(json.dumps({
        'event': 'fax_recipient_edited', 'recipient_id': recipient.id,
        'before': before,
        'after': {'name': recipient.name, 'fax_number': recipient.fax_number},
        'actor_id': request.user.id}))
    return JsonResponse({'success': True, 'recipient': _fax_recipient_json(recipient)})


# Fax sets (2026-11-25; PLAN_FAX_SETS_2026-11.md in the app's repository).
# A set is a name for several directory entries, so one fax can go to all of
# them: "Corewell lab" and its three numbers. Sending is unchanged; the app
# sends one fax per member through the ordinary routes, each its own
# FaxTransmission. Owner decisions: shared by the whole practice, every staff
# role maintains them, at most 5 numbers, and an entry joins a set only once
# a fax to it has been delivered.
_FAX_SET_MAX_MEMBERS = 5


def _fax_sets_enabled():
    return bool(getattr(settings, 'FAX_SETS_ENABLED', True))


def _fax_person(user):
    return (user.get_full_name() or user.username) if user else ''


def _active_fax_sets():
    from emr.models import FaxSet
    return (FaxSet.objects.filter(is_active=True)
            .select_related('created_by', 'updated_by')
            .prefetch_related('members__recipient')
            .order_by('name', 'id'))


def _fax_set_json(fax_set):
    """A set with its members as directory entries, retired ones included:
    the directory list holds active entries only, so each member carries its
    own `is_active` and `delivered_count`, and the app decides from those
    which members a fax goes to."""
    members = sorted((m.recipient for m in fax_set.members.all()),
                     key=lambda r: (r.name.lower(), r.id))
    return {
        'id': fax_set.id,
        'name': fax_set.name,
        'members': [_fax_recipient_json(r) for r in members],
        'created_by_name': _fax_person(fax_set.created_by),
        'created_on': _iso_z(fax_set.created_on) if fax_set.created_on else None,
        'updated_by_name': _fax_person(fax_set.updated_by),
        'updated_on': _iso_z(fax_set.updated_on) if fax_set.updated_on else None,
    }


def _fax_set_refused(error, status=400, **extra):
    return JsonResponse(dict({'error': error}, **extra), status=status)


def _read_fax_set_ids(body):
    """The ids asked for, in order and without repeats, or None when the
    body holds no list of ids."""
    raw = body.get('recipient_ids')
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(raw, list):
        return None
    ids = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        if value not in ids:
            ids.append(value)
    return ids


def _check_fax_set_members(ids, current_ids=()):
    """(recipients, refusal). Every entry ADDED must be active and have had a
    fax delivered (owner decision 2026-11-25: a typo saved in a set would
    send every later fax to a stranger). An entry already in the set keeps
    its place when it is later retired or its number reset; the app lists
    it and skips it."""
    from emr.models import FaxRecipient
    if not ids:
        return None, _fax_set_refused('set_needs_a_number')
    if len(ids) > _FAX_SET_MAX_MEMBERS:
        return None, _fax_set_refused('set_too_many_numbers', limit=_FAX_SET_MAX_MEMBERS)
    found = {r.id: r for r in FaxRecipient.objects.filter(id__in=ids)}
    for recipient_id in ids:
        recipient = found.get(recipient_id)
        if recipient is None:
            return None, _fax_set_refused('recipient_not_found', recipient_id=recipient_id)
        if recipient_id in current_ids:
            continue
        if not recipient.is_active:
            return None, _fax_set_refused('recipient_retired', recipient_id=recipient_id)
        if recipient.delivered_count <= 0:
            return None, _fax_set_refused('recipient_not_proven', recipient_id=recipient_id)
    return [found[i] for i in ids], None


def _fax_set_name_clash(name, exclude_id=None):
    """The active set already called `name`, ignoring case, if any."""
    from emr.models import FaxSet
    clash = FaxSet.objects.filter(is_active=True, name__iexact=name)
    if exclude_id is not None:
        clash = clash.exclude(id=exclude_id)
    return clash.first()


@csrf_exempt
@login_required
def mobile_fax_sets(request):
    """POST {name, recipient_ids} -> the new set (2026-11-25).

    Any staff role (the directory's rule); anyone else gets a JSON 404. The
    sets themselves are listed with the directory (GET /api/fax/recipients).
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    if not _fax_sets_enabled():
        return _fax_set_refused('fax_sets_off', 503)
    from emr.models import FaxSet, FaxSetMember

    body = _parse_body(request)
    name = str(body.get('name') or '').strip()[:100]
    if not name:
        return _fax_set_refused('name_required')
    ids = _read_fax_set_ids(body)
    recipients, refusal = _check_fax_set_members(ids or [])
    if refusal is not None:
        return refusal
    with transaction.atomic():
        clash = _fax_set_name_clash(name)
        if clash is not None:
            return _fax_set_refused('set_name_taken', 409, existing=_fax_set_json(clash))
        fax_set = FaxSet.objects.create(name=name, created_by=request.user, updated_by=request.user)
        FaxSetMember.objects.bulk_create([
            FaxSetMember(fax_set=fax_set, recipient=r, added_by=request.user) for r in recipients])
    _FAX_LOGGER.info(json.dumps({
        'event': 'fax_set_added', 'set_id': fax_set.id, 'name': fax_set.name,
        'recipient_ids': [r.id for r in recipients], 'actor_id': request.user.id}))
    fax_set = _active_fax_sets().get(id=fax_set.id)
    return JsonResponse({'success': True, 'set': _fax_set_json(fax_set)})


@csrf_exempt
@login_required
def mobile_fax_set(request, set_id):
    """PATCH {name?, recipient_ids?} -> the set; `recipient_ids` is the whole
    member list. DELETE -> retires the set (kept, never deleted, like
    entries). Any staff role; anyone else gets a JSON 404. The last change
    wins: sets change rarely, and the app shows a set's members before every
    send."""
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    if request.method not in ('PATCH', 'DELETE'):
        return JsonResponse({'error': 'PATCH or DELETE required'}, status=405)
    if not _fax_sets_enabled():
        return _fax_set_refused('fax_sets_off', 503)
    from emr.models import FaxSet, FaxSetMember
    try:
        fax_set = FaxSet.objects.get(id=set_id)
    except FaxSet.DoesNotExist:
        return _fax_set_refused('set_not_found', 404)

    if request.method == 'DELETE':
        if fax_set.is_active:
            fax_set.is_active = False
            fax_set.updated_by = request.user
            fax_set.save(update_fields=['is_active', 'updated_by', 'updated_on'])
            _FAX_LOGGER.info(json.dumps({
                'event': 'fax_set_removed', 'set_id': fax_set.id, 'name': fax_set.name,
                'actor_id': request.user.id}))
        return JsonResponse({'success': True})

    if not fax_set.is_active:
        return _fax_set_refused('set_not_found', 404)
    body = _parse_body(request)
    before = {'name': fax_set.name,
              'recipient_ids': sorted(fax_set.members.values_list('recipient_id', flat=True))}
    name = fax_set.name
    if 'name' in body:
        name = str(body.get('name') or '').strip()[:100]
        if not name:
            return _fax_set_refused('name_required')
    recipients = None
    if 'recipient_ids' in body:
        ids = _read_fax_set_ids(body)
        recipients, refusal = _check_fax_set_members(ids or [], current_ids=set(before['recipient_ids']))
        if refusal is not None:
            return refusal
    with transaction.atomic():
        if name.lower() != fax_set.name.lower():
            clash = _fax_set_name_clash(name, exclude_id=fax_set.id)
            if clash is not None:
                return _fax_set_refused('set_name_taken', 409, existing=_fax_set_json(clash))
        fax_set.name = name
        fax_set.updated_by = request.user
        fax_set.save(update_fields=['name', 'updated_by', 'updated_on'])
        if recipients is not None:
            wanted = {r.id for r in recipients}
            fax_set.members.exclude(recipient_id__in=wanted).delete()
            have = set(fax_set.members.values_list('recipient_id', flat=True))
            FaxSetMember.objects.bulk_create([
                FaxSetMember(fax_set=fax_set, recipient=r, added_by=request.user)
                for r in recipients if r.id not in have])
    fax_set = _active_fax_sets().get(id=fax_set.id)
    after = {'name': fax_set.name,
             'recipient_ids': sorted(m.recipient_id for m in fax_set.members.all())}
    _FAX_LOGGER.info(json.dumps({
        'event': 'fax_set_edited', 'set_id': fax_set.id, 'before': before, 'after': after,
        'actor_id': request.user.id}))
    return JsonResponse({'success': True, 'set': _fax_set_json(fax_set)})


_FAX_CANDIDATE_CACHE = {'at': 0.0, 'value': None}
_FAX_CANDIDATE_CACHE_SECONDS = 300


def _fax_import_candidates(fresh=False):
    """Fax numbers the clinic already has in RingCentral, merged from two
    places: the credential owner's contacts, and where faxes were sent in the
    last year. One entry per number. Returns (candidates by number, problems).

    Each source is read on its own. One failing does not hide the other, and
    `problems` says which failed, so a short list is never taken for a
    complete one. Kept for five minutes in this process: contacts are in
    RingCentral's 10-calls-a-minute group, and the import request that
    follows the list must check its numbers against the same answer.
    """
    import time
    from emr import ringcentral_fax

    cached = _FAX_CANDIDATE_CACHE['value']
    if (not fresh and cached is not None
            and time.time() - _FAX_CANDIDATE_CACHE['at'] < _FAX_CANDIDATE_CACHE_SECONDS):
        return cached

    by_number = {}
    problems = {}

    def entry_for(raw):
        number = _normalize_fax_number(raw)
        if number is None:
            return None
        return by_number.setdefault(number, {
            'fax_number': number, 'name': '', 'note': '', 'in_contacts': False,
            'times_faxed': 0, 'times_delivered': 0, 'last_faxed': ''})

    try:
        for sent in ringcentral_fax.sent_fax_numbers():
            entry = entry_for(sent['fax_number'])
            if entry is None:
                continue
            entry['times_faxed'] += sent['times_faxed']
            entry['times_delivered'] += sent['times_delivered']
            entry['last_faxed'] = max(entry['last_faxed'], sent['last_faxed'])
            entry['name'] = entry['name'] or sent['name']
    except (ringcentral_fax.FaxError, ringcentral_fax.FaxNotConfigured) as error:
        problems['history'] = str(error)[:300]

    try:
        for contact in ringcentral_fax.contact_fax_numbers():
            entry = entry_for(contact['fax_number'])
            if entry is None:
                continue
            # A contact's name is one a person chose; it wins over the
            # history's.
            if not entry['in_contacts']:
                entry['name'] = contact['name'] or entry['name']
                entry['note'] = contact['note']
            entry['in_contacts'] = True
    except (ringcentral_fax.FaxError, ringcentral_fax.FaxNotConfigured) as error:
        problems['contacts'] = str(error)[:300]

    value = (by_number, problems)
    # An answer with a failed source is not kept: the next press should try
    # that source again.
    if not problems:
        _FAX_CANDIDATE_CACHE['value'] = value
        _FAX_CANDIDATE_CACHE['at'] = time.time()
    return value


def _fax_candidate_json(entry):
    return {
        'fax_number': entry['fax_number'],
        'display_number': _display_fax_number(entry['fax_number']),
        'name': entry['name'],
        'note': entry['note'],
        'in_contacts': entry['in_contacts'],
        'times_faxed': entry['times_faxed'],
        'times_delivered': entry['times_delivered'],
        'last_faxed': entry['last_faxed'] or None,
    }


@csrf_exempt
@login_required
def mobile_fax_import_candidates(request):
    """GET -> {candidates, problems}: fax numbers the clinic already has in
    RingCentral that are not in the directory, most faxed first.

    `problems` names a source that could not be read ('contacts', 'history')
    with RingCentral's reason. An empty `candidates` with a problem is "could
    not look", not "nothing to import".
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    from emr import ringcentral_fax
    from emr.models import FaxRecipient
    if not ringcentral_fax.is_configured():
        return JsonResponse({'error': 'fax_not_configured'}, status=503)

    by_number, problems = _fax_import_candidates(fresh=request.GET.get('fresh') == '1')
    listed = set(FaxRecipient.objects.filter(is_active=True).values_list('fax_number', flat=True))
    candidates = [e for n, e in by_number.items() if n not in listed]
    candidates.sort(key=lambda e: (-e['times_faxed'], (e['name'] or '~').lower(), e['fax_number']))
    return JsonResponse({
        'success': True,
        'candidates': [_fax_candidate_json(e) for e in candidates],
        'problems': problems,
        'history_days': ringcentral_fax.HISTORY_DAYS,
    })


@csrf_exempt
@login_required
def mobile_fax_import(request):
    """POST {entries: [{fax_number, name, note?}]} -> {added, skipped}.

    Adds numbers from RingCentral to the directory. A number is taken only
    if RingCentral really has it (the same merged list the candidates
    endpoint returns): this route skips the type-it-twice rule, so it must
    not be a way to add a number nobody ever used. Each entry needs a name.

    An entry starts with the number of faxes RingCentral delivered there in
    the last year as its delivered count, so a number the clinic has faxed
    for months is not shown as unproven, and one that is only in someone's
    contacts is.
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    from emr import ringcentral_fax
    from emr.models import FaxRecipient
    if not ringcentral_fax.is_configured():
        return JsonResponse({'error': 'fax_not_configured'}, status=503)

    entries = _parse_body(request).get('entries')
    if not isinstance(entries, list) or not entries:
        return JsonResponse({'error': 'entries is required'}, status=400)
    by_number, problems = _fax_import_candidates()

    added, skipped = [], []
    for raw in entries[:500]:
        if not isinstance(raw, dict):
            continue
        number = _normalize_fax_number(raw.get('fax_number'))
        name = str(raw.get('name') or '').strip()[:255]
        note = str(raw.get('note') or '').strip()[:255]
        shown = str(raw.get('fax_number') or '')[:32]
        if number is None:
            skipped.append({'fax_number': shown, 'reason': 'invalid_fax_number'})
            continue
        known = by_number.get(number)
        if known is None:
            skipped.append({'fax_number': number, 'reason': 'not_in_ringcentral'})
            continue
        if not name:
            skipped.append({'fax_number': number, 'reason': 'name_required'})
            continue
        existing = FaxRecipient.objects.filter(fax_number=number).first()
        if existing is not None and existing.is_active:
            skipped.append({'fax_number': number, 'reason': 'already_listed'})
            continue
        if existing is not None:
            existing.is_active = True
            existing.name = name
            existing.note = note
            existing.delivered_count = max(existing.delivered_count, known['times_delivered'])
            existing.updated_by = request.user
            existing.save()
            recipient = existing
        else:
            recipient = FaxRecipient.objects.create(
                name=name, fax_number=number, note=note,
                delivered_count=known['times_delivered'],
                created_by=request.user, updated_by=request.user)
        added.append(recipient)
        _FAX_LOGGER.info(json.dumps({
            'event': 'fax_recipient_imported', 'recipient_id': recipient.id,
            'name': recipient.name, 'fax_number': recipient.fax_number,
            'in_contacts': known['in_contacts'], 'times_faxed': known['times_faxed'],
            'actor_id': request.user.id}))
    return JsonResponse({
        'success': True,
        'added': [_fax_recipient_json(r) for r in added],
        'skipped': skipped,
        'problems': problems,
    })


def _fax_todos(row):
    try:
        ids = [int(i) for i in json.loads(row.todo_ids or '[]')]
    except (ValueError, TypeError):
        ids = []
    return list(ToDo.objects.filter(id__in=ids, patient_id=row.patient_id))


def _settle_fax(row_id, reading):
    """Record that a queued fax was delivered or failed. Exactly once: the
    row is locked and re-read, and only a row still `queued` is settled, so
    two Macs asking at the same moment write one set of Activity rows.

    Delivered: each order's Activity says so, and the directory entry's
    delivered count goes up. Failed: each order's Activity says why, and the
    sender is tagged on each order as New, so the order comes back to their
    My Tagged Todos — the failure reaches the person who sent it. An Office
    document's fax that fails is handed back to its sender instead
    (2026-11-18), so it shows in their Documents for you.
    """
    from emr.models import FaxRecipient, FaxTransmission
    from django.db.models import F
    from django.utils import timezone

    with transaction.atomic():
        row = FaxTransmission.objects.select_for_update().get(id=row_id)
        if row.status != FaxTransmission.QUEUED:
            return row
        row.rc_status = reading.get('rc_status') or row.rc_status
        row.checked_on = timezone.now()
        if reading.get('page_count') is not None:
            row.page_count = reading['page_count']
        state = reading.get('state')
        if state not in ('delivered', 'failed'):
            row.save(update_fields=['rc_status', 'checked_on', 'page_count'])
            return row

        row.status = state
        row.settled_on = timezone.now()
        row.error = reading.get('error') or ''
        row.save()
        todos = _fax_todos(row)
        if state == 'delivered':
            pages = ''
            if row.page_count:
                pages = ' (%d page%s)' % (row.page_count, '' if row.page_count == 1 else 's')
            activity = 'Fax to %s delivered%s' % (row.recipient_name, pages)
            if row.recipient_id:
                FaxRecipient.objects.filter(id=row.recipient_id).update(
                    delivered_count=F('delivered_count') + 1)
        else:
            reason = row.error or row.rc_status or 'no reason given'
            activity = 'Fax to %s failed: %s' % (row.recipient_name, reason)
        if state == 'failed' and row.sender_id and row.document_id:
            _hand_failed_office_fax_back(row, activity)
        if row.patient_id and (row.document_ids or '[]') != '[]':
            # Chart documents faxed out (2026-11-18): the chart says how it
            # went, and a failure goes back to the sender in Office.
            from . import chart_fax
            chart_fax.settle_chart_fax(row, state, activity)
        if row.patient_id and (row.todo_ids or '[]') == '[]' and not row.document_id:
            # A request for an outside report (2026-12-03): the request
            # says when its fax failed.
            from emr import records_requests
            records_requests.transmission_settled(row, state)
        for todo in todos:
            add_todo_activity(todo, row.sender, activity)
            if state == 'failed' and row.sender_id:
                tag = TaggedToDoOrder.objects.filter(todo=todo, user_id=row.sender_id).first()
                if tag is None:
                    TaggedToDoOrder.objects.create(todo=todo, user_id=row.sender_id, status=0)
                elif tag.status != 0:
                    tag.status = 0
                    tag.save(update_fields=['status'])
        _FAX_LOGGER.info(json.dumps({
            'event': 'fax_' + state, 'transmission_id': row.id,
            'patient_id': row.patient_id, 'sender_id': row.sender_id,
            'recipient_id': row.recipient_id, 'fax_number': row.fax_number,
            'rc_status': row.rc_status, 'error': row.error}))
        return row


def _hand_failed_office_fax_back(row, activity):
    """A fax out of the Office list failed: hand the document back to the
    person who sent it, with the reason as the note. Nothing happens when
    the document has left Office since."""
    from emr.models import OfficeDocument, OfficeHandoff
    from django.utils import timezone

    if not OfficeDocument.objects.filter(document_id=row.document_id).exists():
        return
    now = timezone.now()
    handoff, created = OfficeHandoff.objects.get_or_create(
        document_id=row.document_id, user_id=row.sender_id,
        defaults={'handed_by_id': row.sender_id, 'handed_at': now, 'note': activity})
    if not created:
        handoff.handed_at = now
        handoff.note = activity
        handoff.seen_at = None
        handoff.done_at = None
        handoff.save()


def _refresh_fax(row):
    """Ask RingCentral about a queued fax, unless it was asked a moment ago.
    A failure to ask changes nothing: the fax is still queued as far as
    anyone knows."""
    from emr import ringcentral_fax
    from emr.models import FaxTransmission
    from django.utils import timezone

    if row.status != FaxTransmission.QUEUED or not row.rc_message_id:
        return row
    now = timezone.now()
    if row.checked_on and (now - row.checked_on).total_seconds() < _FAX_RECHECK_SECONDS:
        return row
    try:
        reading = ringcentral_fax.message_status(row.rc_message_id)
    except (ringcentral_fax.FaxError, ringcentral_fax.FaxNotConfigured):
        FaxTransmission.objects.filter(id=row.id).update(checked_on=now)
        return row
    return _settle_fax(row.id, reading)


@csrf_exempt
@login_required
@touches_patient_stamp
def mobile_fax_requisition(request, patient_id):
    """POST multipart {file: the requisition PDF, client_uuid, recipient_id,
    todo_ids: "1,2,3", provider_id?} -> {success, transmission}.

    Sends the PDF to the directory entry's number through RingCentral and
    writes "Faxed requisition signed by <provider> to <recipient> (fax <number>)"
    on every order named. Any staff role with access to the chart may send.

    Refusals are 404 or 4xx with a code, never 403 (the app reads 403 as
    signed out). `fax_not_configured` (503) is a server with no RingCentral
    credential. `fax_send_failed` (502) means RingCentral did not take it:
    nothing was faxed, nothing is written on the todos, and the same
    client_uuid may be sent again.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Patient not found'}, status=404)
    if not _assert_patient_access(request.user, patient_id):
        return JsonResponse({'error': 'Patient not found'}, status=404)

    from django.db import IntegrityError
    from django.utils import timezone
    from emr import ringcentral_fax
    from emr.models import FaxRecipient, FaxTransmission

    client_uuid = (request.POST.get('client_uuid') or '').strip()
    if not client_uuid or len(client_uuid) > 36:
        return JsonResponse({'error': 'client_uuid is required'}, status=400)

    try:
        todo_ids = sorted({int(i) for i in (request.POST.get('todo_ids') or '').split(',') if i.strip()})
    except ValueError:
        return JsonResponse({'error': 'invalid_todo_ids'}, status=400)
    if not todo_ids:
        return JsonResponse({'error': 'todo_ids is required'}, status=400)
    todos = list(ToDo.objects.filter(id__in=todo_ids, patient_id=patient_id))
    if len(todos) != len(todo_ids):
        # Every order must be on THIS chart. One that is not means the
        # request was built wrong, and a requisition is one patient's.
        return JsonResponse({'error': 'Todo not found'}, status=404)

    try:
        recipient = FaxRecipient.objects.get(
            id=int(request.POST.get('recipient_id') or 0), is_active=True)
    except (FaxRecipient.DoesNotExist, ValueError):
        return JsonResponse({'error': 'recipient_not_found'}, status=400)

    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file provided'}, status=400)
    if upload.size > _FAX_MAX_BYTES:
        return JsonResponse({'error': 'file_too_large'}, status=400)
    pdf_bytes = upload.read()
    if not pdf_bytes.startswith(b'%PDF'):
        return JsonResponse({'error': 'not_a_pdf'}, status=400)

    if not ringcentral_fax.is_configured():
        return JsonResponse({'error': 'fax_not_configured'}, status=503)

    provider_name = ''
    provider = _staff_user(request.POST.get('provider_id') or 0)
    if provider is not None:
        provider_name = provider.get_full_name() or provider.username

    # Claim the client_uuid before anything is faxed. The unique column is
    # the mutex: of two requests with one uuid, one creates the row.
    try:
        with transaction.atomic():
            row = FaxTransmission.objects.create(
                client_uuid=client_uuid, patient_id=int(patient_id),
                sender=request.user, provider_name=provider_name,
                recipient=recipient, recipient_name=recipient.name,
                fax_number=recipient.fax_number,
                todo_ids=json.dumps(todo_ids), status=FaxTransmission.SENDING)
    except IntegrityError:
        row = FaxTransmission.objects.get(client_uuid=client_uuid)
        if row.patient_id != int(patient_id):
            return JsonResponse({'error': 'client_uuid is required'}, status=400)
        if row.rc_message_id:
            # Already handed to RingCentral: this is a retry of a request
            # whose answer was lost. Never fax twice.
            return JsonResponse({
                'success': True, 'replayed': True,
                'transmission': _fax_transmission_json(row)})
        age = (timezone.now() - row.created_on).total_seconds()
        if row.status == FaxTransmission.SENDING and age < _FAX_SENDING_GRACE_SECONDS:
            return JsonResponse({'error': 'fax_in_progress'}, status=409)
        # An earlier attempt never reached RingCentral: take the row over,
        # with what THIS request asked for.
        row.recipient = recipient
        row.recipient_name = recipient.name
        row.fax_number = recipient.fax_number
        row.todo_ids = json.dumps(todo_ids)
        row.provider_name = provider_name
        row.sender = request.user
        row.status = FaxTransmission.SENDING
        row.error = ''
        row.save()

    try:
        sent = ringcentral_fax.send_fax(pdf_bytes, recipient.fax_number)
    except (ringcentral_fax.FaxError, ringcentral_fax.FaxNotConfigured) as error:
        row.status = FaxTransmission.FAILED
        row.error = str(error)[:500]
        row.settled_on = timezone.now()
        row.save()
        _FAX_LOGGER.warning(json.dumps({
            'event': 'fax_not_accepted', 'transmission_id': row.id,
            'patient_id': row.patient_id, 'sender_id': request.user.id,
            'recipient_id': recipient.id, 'error': row.error}))
        refusal = {'error': 'fax_send_failed', 'detail': row.error}
        # `busy`: RingCentral's per-minute limit, gone in a minute (2026-11-25).
        if ringcentral_fax.is_busy(error):
            refusal['busy'] = True
        return JsonResponse(refusal, status=502)

    row.rc_message_id = sent['message_id']
    row.rc_status = sent.get('rc_status') or ''
    row.page_count = sent.get('page_count')
    row.status = FaxTransmission.QUEUED
    row.save()

    signed = (' signed by %s' % provider_name) if provider_name else ''
    activity = 'Faxed requisition%s to %s (fax %s)' % (
        signed, recipient.name, _display_fax_number(recipient.fax_number))
    for todo in todos:
        add_todo_activity(todo, request.user, activity)
    _FAX_LOGGER.info(json.dumps({
        'event': 'fax_queued', 'transmission_id': row.id,
        'patient_id': row.patient_id, 'sender_id': request.user.id,
        'recipient_id': recipient.id, 'fax_number': recipient.fax_number,
        'todo_ids': todo_ids, 'rc_message_id': row.rc_message_id}))

    # RingCentral can answer with a settled state at once (a refused number).
    if sent.get('state') in ('delivered', 'failed'):
        row = _settle_fax(row.id, sent)
    return JsonResponse({'success': True, 'transmission': _fax_transmission_json(row)})


# One import pass per server process per this many seconds, however many
# Macs ask (emr.inbound_fax; the importer itself never imports a fax twice).
_INBOX_CHECK_SECONDS = 55


@csrf_exempt
@login_required
def mobile_fax_inbox_check(request):
    """POST -> import faxes the clinic line received since the last pass into
    the configured team's unassigned pool (inbound-fax plan phase 1,
    2026-11-16).

    The server has no scheduler, so staff Macs ask from their background tick
    (and a Cloud Run job may run `import_inbound_faxes` on a schedule). Off
    unless configured: the answer is then `configured: false` with the
    `problem`, and nothing is read from RingCentral. A pass is at most a few
    downloads (`emr.inbound_fax.DEFAULT_BATCH`), so this request stays short;
    `waiting` says how many are left for the next one. RingCentral being
    unreachable answers 502 `ringcentral_unavailable`.
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    from django.core.cache import cache
    from emr import inbound_fax, ringcentral_fax

    cfg = inbound_fax.config()
    if not cfg['ok']:
        return JsonResponse({'success': True, 'configured': False, 'problem': cfg['problem']})
    if not cache.add('inbound-fax-check', True, _INBOX_CHECK_SECONDS):
        return JsonResponse({'success': True, 'configured': True, 'checked': False})
    try:
        summary = inbound_fax.import_new_faxes(trigger='app')
    except (ringcentral_fax.FaxError, ringcentral_fax.FaxNotConfigured) as error:
        inbound_fax.LOGGER.info(json.dumps({
            'severity': 'WARNING', 'message': 'inbound_fax_list_failed',
            'error': str(error)[:300], 'serviceContext': {'service': 'smallbrain-api'}}))
        return JsonResponse({'error': 'ringcentral_unavailable', 'message': str(error)[:300]}, status=502)
    summary.update(success=True, checked=True)
    return JsonResponse(summary)


@csrf_exempt
@login_required
def mobile_fax_transmissions(request):
    """GET -> {transmissions: the caller's own faxes from the last 48 hours,
    newest first}, each still-queued one checked with RingCentral first.

    This is what moves a fax from queued to delivered or failed: the
    sender's app asks while it has a fax outstanding. Settling writes the
    todo Activity rows and bumps the patient's stamp through them.
    """
    if not _fax_caller_is_staff(request.user):
        return JsonResponse({'error': 'Not found'}, status=404)
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=405)
    from django.utils import timezone
    from emr.models import FaxTransmission

    since = timezone.now() - datetime.timedelta(hours=_FAX_RECENT_HOURS)
    rows = list(FaxTransmission.objects.filter(
        sender=request.user, created_on__gte=since).order_by('-created_on', '-id')[:100])
    rows = [_refresh_fax(row) for row in rows]
    return JsonResponse({
        'success': True,
        'transmissions': [_fax_transmission_json(row) for row in rows],
    })
