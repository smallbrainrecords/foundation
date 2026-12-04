"""Fax requests for outside study reports (2026-12-03).

The records requests' nightly job (SBR1 PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md,
build step 1; the rules are in `emr.records_requests`). **A dry run unless
`--apply`.**

    manage.py send_records_requests                   what tonight would send
    manage.py send_records_requests --apply           send (the scheduled job)
    manage.py send_records_requests --patient 1234    only this patient (repeatable)

One night, in order: request faxes still queued are settled; a request with
no answer after 14 days is sent once more, and after 30 days becomes a todo
asking someone to call; then new requests, only for tests a chart counts with
no report behind them and only where the place's records number is known and
proven, at most `--max` (20). A dry run sends nothing and writes nothing.

`--apply` needs `RECORDS_REQUESTS_ENABLED` and the screening module on.
Output is one JSON summary line (ids and counts only, never a name) plus a
readable line.
"""
import datetime
import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from emr import records_requests


class Command(BaseCommand):
    help = 'Fax requests for outside study reports (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Send the requests.')
        parser.add_argument('--today', help='Dry run only: the day to work out (YYYY-MM-DD).')
        parser.add_argument('--max', type=int, default=records_requests.DEFAULT_MAX,
                            help='Most new requests in one run (the rest wait for the next night).')
        parser.add_argument('--patient', type=int, action='append', help='Only this patient (repeatable).')

    def handle(self, *args, **options):
        apply = options['apply']
        if apply and options['today']:
            raise CommandError('--today is for dry runs only.')
        if options['max'] < 1:
            raise CommandError('--max must be at least 1.')
        if apply and not records_requests.enabled():
            raise CommandError('Records requests are off (RECORDS_REQUESTS_ENABLED, SCREENING_ENABLED): '
                               'nothing sent.')
        today = timezone.localdate()
        if options['today']:
            try:
                today = datetime.date.fromisoformat(options['today'])
            except ValueError:
                raise CommandError('--today must be a date like 2027-01-05')
        summary = records_requests.run(today=today, apply=apply, limit=options['max'],
                                       patient_ids=options['patient'])
        self.stdout.write(json.dumps(summary, sort_keys=True))
        count = summary['sent'] if apply else summary['would_send']
        follow = summary['follow_ups']
        self.stdout.write('%s %d records request%s for %s; %d resent, %d with no answer after %d days.' % (
            'Sent' if apply else 'Would send', count, '' if count == 1 else 's', today.isoformat(),
            follow['resent'], follow['no_answer'], records_requests.NO_ANSWER_AFTER_DAYS))
