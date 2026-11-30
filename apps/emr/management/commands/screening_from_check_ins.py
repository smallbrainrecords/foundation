"""Record the screening history patients gave on check-in forms submitted
while the screening module was off (2026-11-30).

    python manage.py screening_from_check_ins            # dry run: counts
    python manage.py screening_from_check_ins --apply    # write

The check-in submit records a Yearly physical's or Medicare wellness form's
screening answers as patient-reported screening events, but only while
`SCREENING_ENABLED` is on (emr.screening_check_in). The answers stay on the
form, so this reads every submitted one and records what is missing. Run it
once when the module is switched on, and again if the forms' screening keys
ever change. Idempotent: each form's events have keys derived from the form,
so a second run records nothing.

No PatientMutationStamp: screening rows are in no chart copy; the app reads
them from the screening list.
"""
import json
import logging
from collections import Counter

from django.core.management.base import BaseCommand

from emr import screening_check_in as mapping
from emr.models import CheckInSession

_LOGGER = logging.getLogger('smallbrain.screening')
CHUNK = 200


class Command(BaseCommand):
    help = 'Record screening history from submitted check-in forms (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write. Without it, report only.')

    def handle(self, *args, **options):
        apply = options['apply']
        forms = (CheckInSession.objects
                 .filter(form_key__in=mapping.FORMS, status__in=('submitted', 'reviewed'),
                         submitted_at__isnull=False)
                 .order_by('id'))
        totals, unread = Counter(), Counter()
        for session in forms.iterator(chunk_size=CHUNK):
            counts = mapping.record(session, force=True, dry_run=not apply)
            totals['forms'] += 1
            totals['events'] += counts['events']
            totals['notes'] += counts['notes']
            totals['already'] += counts['already']
            unread.update(counts['unread'])

        line = lambda label, value: self.stdout.write(f'{label:<30}: {value}')
        self.stdout.write('=== Screening history from check-in forms ===')
        line('mode', 'APPLY' if apply else 'dry-run')
        line('forms read', totals['forms'])
        line('events recorded' if apply else 'events to record', totals['events'])
        line('notes recorded' if apply else 'notes to record', totals['notes'])
        line('already recorded', totals['already'])
        line('answers that could not be read', sum(unread.values()))
        for key, n in sorted(unread.items()):
            line('  ' + key, n)
        if not apply:
            self.stdout.write('Dry run - nothing written. Use --apply.')
        _LOGGER.info(json.dumps({'event': 'screening_from_check_ins', 'apply': apply, **totals,
                                 'unread': dict(unread)}))
