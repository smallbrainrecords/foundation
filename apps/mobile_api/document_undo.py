"""Undo Delete for a PDF (owner ask 2026-12-05).

Every place a PDF can be deleted (a chart, the unassigned pool, the Office
list, "Faxes for you") now holds the document instead of destroying it
(`emr.document_trash`). This is the one route that brings it back. It works
only for the caller's own LAST delete, and only while the hold lasts.

Refusals are JSON 404, never 403 (the app reads 403 as signed out).
"""

import json
import logging

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

from emr import document_trash
from emr.models import DeletedDocument
from emr.mutation_stamp import touch_patient_stamp

from . import views as api

LOGGER = logging.getLogger('smallbrain.document_trash')


def _nothing():
    return JsonResponse({'success': False, 'error': 'nothing_to_restore'}, status=404)


@csrf_exempt
@login_required
def mobile_document_undo_delete(request):
    """GET -> what the caller can still bring back: {held: {document_id,
    document_name, origin, patient_id, deleted_at} | null, hold_hours}.

    POST {document_id?} -> the caller's last deleted PDF goes back where it
    was: on its chart with its problem and todo links and its review, in its
    team's unassigned pool, or in Office with its hand-offs. With
    `document_id` it must be that document, so an undo pressed late can
    never bring back a different one. -> {success, document_id,
    document_name, origin, patient_id, team_id}.
    """
    if request.method == 'GET':
        record = document_trash.held_for(request.user)
        held = None
        if record is not None:
            snapshot = json.loads(record.snapshot or '{}')
            held = {'document_id': record.document_id, 'document_name': record.document.document_name or 'document',
                    'origin': record.origin, 'patient_id': snapshot.get('patient_id'),
                    'deleted_at': record.deleted_at.isoformat()}
        return JsonResponse({'success': True, 'held': held, 'hold_hours': document_trash.HOLD_HOURS})
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'POST required'}, status=405)

    body = api._parse_body(request)
    wanted = body.get('document_id') if isinstance(body, dict) else None
    if wanted is not None and (not isinstance(wanted, int) or isinstance(wanted, bool)):
        return _nothing()

    with transaction.atomic():
        record = document_trash.held_for(request.user, wanted)
        if record is None:
            return _nothing()
        record = DeletedDocument.objects.select_for_update().filter(id=record.id).first()
        if record is None:
            return _nothing()
        snapshot = json.loads(record.snapshot or '{}')
        origin = record.origin
        # Whoever deleted it must still be allowed where it goes back to.
        if origin == DeletedDocument.CHART:
            if not api._assert_patient_access(request.user, snapshot.get('patient_id')):
                return _nothing()
        elif origin == DeletedDocument.POOL:
            if not api._assert_team_access(request.user, snapshot.get('team_id')):
                return _nothing()
        elif api._role_of(request.user) not in api._SEARCH_STAFF_ROLES:
            return _nothing()
        try:
            doc, snapshot = document_trash.restore(record, request.user)
        except document_trash.CannotRestore:
            transaction.set_rollback(True)
            return JsonResponse({'success': False, 'error': 'place_gone'}, status=409)
        name = doc.document_name or 'document'
        if origin == DeletedDocument.CHART:
            # On the chart's own record, as the delete was.
            api._emit_document_audit(doc, request.user, f"Restored document: {name}")
            for todo_id, _ in snapshot.get('todos', []):
                from emr.models import ToDo
                from todo_app.operations import add_todo_activity
                todo = ToDo.objects.filter(id=todo_id, patient_id=doc.patient_id).first()
                if todo is not None:
                    add_todo_activity(todo, request.user, f"Restored document: {name}")
            # Manual stamp: the chart is not in the URL.
            touch_patient_stamp(doc.patient_id)

    LOGGER.info(json.dumps({
        'severity': 'INFO', 'message': 'document_delete_undone', 'event': 'document_delete_undone',
        'actor_id': request.user.id, 'document_id': doc.id, 'origin': origin, 'patient_id': doc.patient_id,
        'serviceContext': {'service': 'smallbrain-api'}}))
    return JsonResponse({'success': True, 'document_id': doc.id, 'document_name': name, 'origin': origin,
                         'patient_id': doc.patient_id, 'team_id': doc.team_id})
