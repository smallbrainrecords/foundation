"""Small Brain -> OpenEMR: the registration outbox (2026-12-03, SBR1
PLAN_REGISTRATION_FORMS_2026-12.md, phase 5).

    manage.py sync_openemr_registration            # dry run: what is queued
    manage.py sync_openemr_registration --apply    # send it

Addresses, insurance and contact choices a patient confirmed are queued as
`OpenEMRSyncItem` rows (`emr.registration.enqueue`), only while
`OPENEMR_SYNC_ENABLED` is on and only for charts a person linked to OpenEMR.

Sending needs a server-to-server OpenEMR credential (SMART backend services:
a client that signs a JWT with its own key), which does not exist yet: the
clinic Macs read OpenEMR as the signed-in user, and no service account or key
has been made. Until `emr.registration_openemr.client()` returns one, --apply
sends nothing, says so, and leaves every row queued. Nothing here writes a
chart: OpenEMR is another system, and the row's status is the only change.
"""
import json

from django.core.management.base import BaseCommand
from django.utils import timezone

from emr import registration
from emr.models import OpenEMRSyncItem


class OpenEMRNotConfigured(Exception):
    pass


def client():
    """The OpenEMR client that writes Patient and Coverage. None configured
    yet (see the module docstring)."""
    raise OpenEMRNotConfigured('no OpenEMR server-to-server credential is configured')


class Command(BaseCommand):
    help = 'Send queued registration changes to OpenEMR (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--max', type=int, default=50)

    def handle(self, *args, **options):
        queued = list(OpenEMRSyncItem.objects.filter(status='queued').order_by('id')[:options['max']])
        summary = {'queued': OpenEMRSyncItem.objects.filter(status='queued').count(),
                   'conflicts': OpenEMRSyncItem.objects.filter(status='conflict').count(),
                   'sync_enabled': registration.sync_enabled(), 'sent': 0, 'failed': 0}
        for item in queued:
            self.stdout.write('%s #%d patient %d: %s' % (item.kind, item.id, item.patient_id,
                                                         ', '.join(json.loads(item.fields or '[]'))))
        if not options['apply'] or not queued:
            summary['mode'] = 'dry-run' if not options['apply'] else 'apply'
            self.stdout.write(json.dumps(summary))
            return
        try:
            sender = client()
        except OpenEMRNotConfigured as error:
            summary['mode'] = 'apply'
            summary['problem'] = str(error)
            self.stdout.write(json.dumps(summary))
            return
        now = timezone.now()
        for item in queued:
            item.attempts += 1
            try:
                sender.send(item)
            except Exception as error:      # one bad row never stops the rest
                item.last_error = str(error)[:500]
                summary['failed'] += 1
                if item.attempts >= 5:
                    item.status = 'refused'
            else:
                item.status, item.sent_at, item.last_error = 'sent', now, ''
                summary['sent'] += 1
            item.save(update_fields=['attempts', 'status', 'sent_at', 'last_error'])
        summary['mode'] = 'apply'
        self.stdout.write(json.dumps(summary))
