"""Deletes for good every deleted PDF whose undo time has passed
(`emr.document_trash`, 2026-12-05). Deletes do this themselves as they
happen; this is for a scheduled job, so a held document never outlives its
time just because nobody deleted anything since. A dry run unless --apply.

Stamps: none. A held document is on no chart.
"""

import datetime

from django.core.management.base import BaseCommand
from django.utils import timezone

from emr import document_trash
from emr.models import DeletedDocument


class Command(BaseCommand):
    help = 'Purge deleted documents past their undo time. Dry run unless --apply.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        cutoff = timezone.now() - datetime.timedelta(hours=document_trash.HOLD_HOURS)
        held = DeletedDocument.objects.count()
        due = DeletedDocument.objects.filter(deleted_at__lt=cutoff).count()
        purged = document_trash.purge_expired() if options['apply'] else 0
        self.stdout.write(f'held: {held}, past their time: {due}, purged: {purged}'
                          + ('' if options['apply'] else ' (dry run)'))
