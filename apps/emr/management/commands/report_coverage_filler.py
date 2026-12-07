"""`report_coverage_filler` — read-only list of insurance records holding
text that is not an answer.

Until 2026-12-07 each card page on the check-in iPad asked for the plan name
and the member ID before "I don't have it with me", and both were required.
A patient with no card typed "Not with me" into them, and it was saved as
their insurance (the filed form showed only "ending in thme"). Pre-2018
Medicare numbers (the Social Security number and a letter) are listed too:
Medicare has refused them on claims since 2020.

One JSON object per line on stdout (a Cloud Run job's stdout lands in Cloud
Logging as `jsonPayload`): `kind: "coverage"` per record that needs a look,
then `kind: "summary"`. Ids, card kinds, sources, dates and the names of the
fields that need a look, never their values: a member ID can carry a Social
Security number. Staff fix each record on My Data -> Insurance.

    manage.py report_coverage_filler [--since 2026-12-04]
"""
import datetime
import json
from collections import Counter

from django.core.management.base import BaseCommand
from django.utils import timezone

from emr import check_in_forms as forms
from emr.models import PatientCoverage


def problems(row):
    """The fields of this record that need a look, by name."""
    out = []
    if row.kind != 'medicare' and row.plan and forms.filler_answer(row.plan):
        out.append('plan')
    if row.member_id and not forms.member_id_given(row.member_id):
        out.append('member_id')
    if row.group_number and forms.filler_answer(row.group_number):
        out.append('group_number')
    if row.kind == 'medicare' and forms.old_medicare_number(row.member_id):
        out.append('old_medicare_number')
    return out


class Command(BaseCommand):
    help = 'Read-only list of insurance records holding "Not with me" and other non-answers.'

    def add_arguments(self, parser):
        parser.add_argument('--since', default='2026-12-04',
                            help='Records changed on or after this day (registration went live 2026-12-04).')

    def emit(self, kind, **fields):
        fields.update(message='coverage_filler_report', kind=kind)
        self.stdout.write(json.dumps(fields, default=str))

    def handle(self, *args, **options):
        day = datetime.date.fromisoformat(options['since'])
        since = timezone.make_aware(datetime.datetime.combine(day, datetime.time.min))
        counts = Counter()
        checked = listed = 0
        for row in PatientCoverage.objects.filter(updated_at__gte=since).order_by('patient_id', 'id'):
            checked += 1
            found = problems(row)
            if not found:
                continue
            listed += 1
            counts.update(found)
            self.emit('coverage', coverage_id=row.id, patient_id=row.patient_id, card=row.kind, active=row.active,
                      source=row.source, updated_at=row.updated_at, needs_a_look=found,
                      has_card_picture=row.card_document_id is not None)
        self.emit('summary', since=day, checked=checked, needing_a_look=listed, by_field=dict(counts))
