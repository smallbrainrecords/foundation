"""Common problems: the diagnoses kept for quick adding, as acute or chronic
(2026-12-15).

    GET    /api/common-problems         the caller's list
    POST   /api/common-problems         add one: physicians only
    DELETE /api/common-problem/<id>     remove one: physicians only

Until this the app kept its common problems only on the Mac that made them,
and the list each physician had built in the retired web app sat on the
server unread. These routes serve and edit the server's rows, so every Mac
shows the same list (owner decision 2026-12-15).

Who sees what, as the app has always filtered it:

  * a physician: their own rows and rows with no author;
  * nurse, secretary, mid-level: rows of the physicians whose team they are
    on, their own, and rows with no author;
  * admin: every row;
  * anyone else: JSON 404, like every route a caller may not use.

Settings -> Common Problems, where they are edited, is physicians only; so is
adding and removing here. A physician may remove their own rows and rows with
no author, the two kinds their Settings list shows.

`concept_id` is unique across all rows (the retired web's constraint). Adding
a concept the caller can already see answers 409 `already_common` with that
row, so a retried add whose answer was lost settles on the first one.

`icd10_code` in a row is the code a physician chose in Settings, or, when they
chose none, the code the server would stamp on a problem with that concept
(`emr.icd_codes.assignable_icd10_for`). A chosen code that isn't billable is
not kept. None of this is chart data, so nothing here touches a stamp.
"""
import json
import logging

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from emr.icd_codes import assignable_icd10_for, is_billable, normalize
from emr.models import CommonProblem, PhysicianTeam, UserProfile

LOGGER = logging.getLogger('smallbrain.common_problems')

STAFF_ROLES = frozenset({'physician', 'mid-level', 'nurse', 'secretary', 'admin'})
PROBLEM_TYPES = ('acute', 'chronic')


def _role(user):
    try:
        return user.profile.role
    except (UserProfile.DoesNotExist, AttributeError):
        return None


def visible_to(user, role=None):
    role = role or _role(user)
    rows = CommonProblem.objects.all()
    if role == 'admin':
        return rows
    physicians = list(PhysicianTeam.objects.filter(member=user).values_list('physician_id', flat=True))
    return rows.filter(Q(author__isnull=True) | Q(author=user) | Q(author_id__in=physicians))


def row_json(row):
    concept = (row.concept_id or '').strip()
    chosen = normalize(row.icd10_code)
    code = chosen or (assignable_icd10_for(concept) if concept else None) or None
    return {
        'id': row.id,
        'problem_name': row.problem_name,
        'concept_id': concept or None,
        'problem_type': row.problem_type if row.problem_type in PROBLEM_TYPES else 'acute',
        'icd10_code': code,
        'icd10_code_chosen': bool(chosen),
        'author_id': row.author_id,
    }


def _refused(error, status=400, **extra):
    return JsonResponse({'success': False, 'error': error, **extra}, status=status)


def _body(request):
    try:
        return json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        return None


@csrf_exempt
@login_required
def mobile_common_problems(request):
    """GET -> the caller's list; POST {problem_name, concept_id?, problem_type,
    icd10_code?} -> the new row (physicians only)."""
    role = _role(request.user)
    if role not in STAFF_ROLES:
        return _refused('not_found', 404)
    if request.method == 'GET':
        rows = visible_to(request.user, role).order_by('problem_type', 'problem_name', 'id')
        return JsonResponse({'success': True, 'problems': [row_json(row) for row in rows]})
    if request.method != 'POST':
        return _refused('method_not_allowed', 405)
    if role != 'physician':
        return _refused('not_found', 404)

    body = _body(request)
    if not isinstance(body, dict):
        return _refused('bad_body')
    name = ' '.join(str(body.get('problem_name') or '').split())[:200]
    concept = str(body.get('concept_id') or '').strip()[:20]
    problem_type = str(body.get('problem_type') or '').strip().lower()
    code = normalize(str(body.get('icd10_code') or ''))[:15]
    if not name:
        return _refused('name_required')
    if concept and not concept.isdigit():
        return _refused('concept_invalid')
    if problem_type not in PROBLEM_TYPES:
        return _refused('problem_type_invalid')
    if code and not is_billable(code):
        code = ''

    visible = visible_to(request.user, role)
    if concept:
        existing = visible.filter(concept_id=concept).first()
    else:
        existing = visible.filter(Q(concept_id__isnull=True) | Q(concept_id=''),
                                  problem_name__iexact=name).first()
    if existing is not None:
        return _refused('already_common', 409, problem=row_json(existing))
    if concept and CommonProblem.objects.filter(concept_id=concept).exists():
        return _refused('concept_taken', 409)
    try:
        with transaction.atomic():
            row = CommonProblem.objects.create(
                problem_name=name, concept_id=concept or None, problem_type=problem_type,
                author=request.user, icd10_code=code)
    except IntegrityError:
        existing = visible.filter(concept_id=concept).first() if concept else None
        if existing is not None:
            return _refused('already_common', 409, problem=row_json(existing))
        return _refused('concept_taken', 409)
    LOGGER.info(json.dumps({'event': 'common_problem_added', 'id': row.id, 'concept_id': concept or None,
                            'problem_type': problem_type, 'user_id': request.user.id}))
    return JsonResponse({'success': True, 'problem': row_json(row)})


@csrf_exempt
@login_required
def mobile_common_problem(request, common_problem_id):
    """DELETE -> remove one of the caller's rows, or a row with no author
    (physicians only). A row that is gone, or isn't theirs to remove, is a
    JSON 404, so the app can drop its copy either way."""
    role = _role(request.user)
    if role != 'physician':
        return _refused('not_found', 404)
    if request.method != 'DELETE':
        return _refused('method_not_allowed', 405)
    row = (
        CommonProblem.objects.filter(id=common_problem_id)
        .filter(Q(author__isnull=True) | Q(author=request.user)).first()
    )
    if row is None:
        return _refused('not_found', 404)
    concept = row.concept_id
    row.delete()
    LOGGER.info(json.dumps({'event': 'common_problem_removed', 'id': int(common_problem_id),
                            'concept_id': concept, 'user_id': request.user.id}))
    return JsonResponse({'success': True})
