"""Undo for a deleted PDF (owner ask 2026-12-05).

A delete used to be final at once: the row and every stored file went in the
same request. Now a delete HOLDS the document instead: it leaves its chart,
the unassigned pool or the Office list exactly as before, so every list stops
showing it, but the row and its files are kept for a while and the person who
deleted it can bring it back.

Rules:
  * Each person can undo only their LAST delete. Deleting another document
    purges the one they were holding.
  * A held document is purged for good after `HOLD_HOURS`. Nothing schedules
    that: every delete purges whatever is past its time, and the command
    `purge_deleted_documents` does the same for a job.
  * A held document is in limbo, not flagged: it has no patient, no team and
    no Office row, which is what every list already filters on, so no query
    had to learn a new condition. What it was attached to is written down in
    the hold record (`DeletedDocument.snapshot`) and put back by `restore`.
  * Its review, if it has one, is parked in state `deleted`, which no review
    list asks for.
"""

import datetime
import json
import logging

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from emr.models import (
    DeletedDocument, Document, DocumentProblem, DocumentReview, DocumentTodo, OfficeDocument, OfficeHandoff,
    Problem, ToDo,
)
from emr.storable import delete_stored_files, document_files

LOGGER = logging.getLogger('smallbrain.document_trash')

HOLD_HOURS = 24
REVIEW_DELETED = 'deleted'


def _iso(value):
    return value.isoformat() if value else None


def _when(value):
    return datetime.datetime.fromisoformat(value) if value else None


def purge(record):
    """Deletes a held document for good: the row and every stored copy."""
    doc = record.document
    files = document_files(doc)
    doc.delete()  # the hold record, edits, review and labels go with it

    def remove_files():
        failed = delete_stored_files(files)
        if failed:
            LOGGER.warning('%d file(s) of a purged document could not be deleted', failed)

    # Only once the row is really gone: a rolled-back request keeps its files.
    transaction.on_commit(remove_files)


def purge_expired(now=None):
    """Purges every held document past its time. Answers how many."""
    cutoff = (now or timezone.now()) - datetime.timedelta(hours=HOLD_HOURS)
    count = 0
    for record in DeletedDocument.objects.filter(deleted_at__lt=cutoff).select_related('document'):
        purge(record)
        count += 1
    return count


def trash(doc, user, origin):
    """Holds `doc` instead of deleting it. Call inside the delete's own
    transaction, with the row locked where the caller locks it, and AFTER
    reading whatever the caller's audit needs: the links are gone when this
    returns."""
    snapshot = {
        'patient_id': doc.patient_id,
        'team_id': doc.team_id,
        'problems': [[link.problem_id, link.author_id]
                     for link in DocumentProblem.objects.filter(document=doc).order_by('id')],
        'todos': [[link.todo_id, link.author_id]
                  for link in DocumentTodo.objects.filter(document=doc).order_by('id')],
    }
    review = DocumentReview.objects.filter(document=doc).first()
    if review is not None and review.state != REVIEW_DELETED:
        snapshot['review_state'] = review.state
        review.state = REVIEW_DELETED
        review.save(update_fields=['state'])
    office = OfficeDocument.objects.filter(document=doc).first()
    if office is not None:
        snapshot['office'] = {
            'moved_by_id': office.moved_by_id, 'moved_at': _iso(office.moved_at), 'source': office.source,
            'note': office.note, 'source_patient_id': office.source_patient_id,
            'handoffs': [{
                'user_id': row.user_id, 'handed_by_id': row.handed_by_id, 'handed_at': _iso(row.handed_at),
                'note': row.note, 'seen_at': _iso(row.seen_at), 'done_at': _iso(row.done_at),
            } for row in OfficeHandoff.objects.filter(document=doc).order_by('id')],
        }
        OfficeHandoff.objects.filter(document=doc).delete()
        office.delete()
    DocumentProblem.objects.filter(document=doc).delete()
    DocumentTodo.objects.filter(document=doc).delete()
    doc.patient = None
    doc.team = None
    doc.claimed_by = None
    doc.claimed_at = None
    doc.save(update_fields=['patient', 'team', 'claimed_by', 'claimed_at'])

    # One held document per person: the one they were holding goes for good.
    for earlier in DeletedDocument.objects.filter(deleted_by=user).exclude(document=doc).select_related('document'):
        purge(earlier)
    purge_expired()
    record, _ = DeletedDocument.objects.update_or_create(document=doc, defaults={
        'deleted_by': user, 'deleted_at': timezone.now(), 'origin': origin, 'snapshot': json.dumps(snapshot)})
    return record


def held_for(user, document_id=None):
    """The document this person can still bring back, or None."""
    cutoff = timezone.now() - datetime.timedelta(hours=HOLD_HOURS)
    records = DeletedDocument.objects.filter(deleted_by=user, deleted_at__gte=cutoff)
    if document_id is not None:
        records = records.filter(document_id=document_id)
    return records.order_by('-deleted_at', '-id').first()


class CannotRestore(Exception):
    """The place the document came from is gone."""


def restore(record, user):
    """Puts a held document back where it was. Answers (document, snapshot).
    Call inside a transaction. Links to a problem or todo that has since
    been deleted, or left the chart, are not remade."""
    doc = Document.objects.select_for_update().get(id=record.document_id)
    snapshot = json.loads(record.snapshot or '{}')
    patient_id, team_id = snapshot.get('patient_id'), snapshot.get('team_id')
    if record.origin == DeletedDocument.CHART:
        if not patient_id or not User.objects.filter(id=patient_id).exists():
            raise CannotRestore('patient')
    if team_id and not User.objects.filter(id=team_id).exists():
        if record.origin == DeletedDocument.POOL:
            raise CannotRestore('team')
        team_id = None
    doc.patient_id = patient_id if record.origin == DeletedDocument.CHART else None
    doc.team_id = team_id
    doc.save(update_fields=['patient', 'team'])

    if doc.patient_id:
        users = set(User.objects.filter(
            id__in=[a for _, a in snapshot.get('problems', []) + snapshot.get('todos', [])]).values_list('id', flat=True))
        problems = set(Problem.objects.filter(
            id__in=[p for p, _ in snapshot.get('problems', [])], patient_id=doc.patient_id).values_list('id', flat=True))
        for problem_id, author_id in snapshot.get('problems', []):
            if problem_id in problems:
                DocumentProblem.objects.get_or_create(
                    document=doc, problem_id=problem_id,
                    defaults={'author_id': author_id if author_id in users else user.id})
        todos = set(ToDo.objects.filter(
            id__in=[t for t, _ in snapshot.get('todos', [])], patient_id=doc.patient_id).values_list('id', flat=True))
        for todo_id, author_id in snapshot.get('todos', []):
            if todo_id in todos:
                DocumentTodo.objects.get_or_create(
                    document=doc, todo_id=todo_id,
                    defaults={'author_id': author_id if author_id in users else user.id})

    if snapshot.get('review_state'):
        DocumentReview.objects.filter(document=doc, state=REVIEW_DELETED).update(state=snapshot['review_state'])

    office = snapshot.get('office')
    if office is not None:
        people = set(User.objects.filter(id__in=[
            office.get('moved_by_id'), office.get('source_patient_id'),
            *[h.get('user_id') for h in office.get('handoffs', [])],
            *[h.get('handed_by_id') for h in office.get('handoffs', [])],
        ]).values_list('id', flat=True))
        OfficeDocument.objects.get_or_create(document=doc, defaults={
            'moved_by_id': office.get('moved_by_id') if office.get('moved_by_id') in people else None,
            'moved_at': _when(office.get('moved_at')) or timezone.now(),
            'source': office.get('source') or OfficeDocument.POOL, 'note': office.get('note') or '',
            'source_patient_id': office.get('source_patient_id') if office.get('source_patient_id') in people else None,
        })
        for row in office.get('handoffs', []):
            if row.get('user_id') in people:
                OfficeHandoff.objects.get_or_create(document=doc, user_id=row['user_id'], defaults={
                    'handed_by_id': row.get('handed_by_id') if row.get('handed_by_id') in people else None,
                    'handed_at': _when(row.get('handed_at')) or timezone.now(), 'note': row.get('note') or '',
                    'seen_at': _when(row.get('seen_at')), 'done_at': _when(row.get('done_at')),
                })
    record.delete()
    return doc, snapshot
