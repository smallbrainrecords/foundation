"""Record "never smoked" for patients whose lung or aortic aneurysm screening
a physician already stopped for that reason (2026-12-07).

    python manage.py smoking_from_screening_reasons            # dry run
    python manage.py smoking_from_screening_reasons --apply    # write

Before smoking history had a record of its own (`emr.smoking`), a physician
who knew a patient never smoked typed it as the reason lung screening was
"not appropriate", and the aneurysm screening still asked. For each such plan
whose reason plainly says never smoked ("pt never smoked", "never smoker",
"non-smoker"), on a chart with no smoking record yet, this records "never
smoked" in that physician's name, and so the other screening stops asking.

The "not appropriate" mark is left as it is. Any other reason is left alone:
"no tobacco" or "quit" is not "never smoked". Patient ids only are printed.
Each record also writes the Tobacco line in My Story, a chart write, so the
chart's stamp is touched.
"""
import json
import logging
import re

from django.core.management.base import BaseCommand

from emr import screening as rules
from emr import smoking
from emr.models import ScreeningPlan, SmokingHistory
from emr.mutation_stamp import touch_patient_stamp

_LOGGER = logging.getLogger('smallbrain.screening')

# "Never smoked much" or "never smoked regularly" is someone who smoked.
_NEVER = re.compile(r'\bnever\s+(a\s+)?(smoked|smoker)\b(?!\s+(much|a\s+lot|heavily|regularly|daily))'
                    r'|\bnon-?\s?smoker\b|\bnever\s+used\s+tobacco\b', re.IGNORECASE)


def says_never_smoked(reason):
    return bool(_NEVER.search(reason or ''))


def candidates():
    """-> the plans to act on, one per patient (the earliest mark)."""
    have = set(SmokingHistory.objects.values_list('patient_id', flat=True))
    found = {}
    plans = (ScreeningPlan.objects
             .filter(screening__in=(rules.LUNG, rules.AAA), not_appropriate_at__isnull=False)
             .select_related('patient', 'not_appropriate_by').order_by('not_appropriate_at', 'id'))
    for plan in plans:
        if plan.patient_id in have or plan.patient_id in found:
            continue
        if says_never_smoked(plan.not_appropriate_reason):
            found[plan.patient_id] = plan
    return list(found.values())


class Command(BaseCommand):
    help = 'Record "never smoked" from lung / aneurysm "not appropriate" reasons that say so (dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write. Without it nothing is written.')

    def handle(self, *args, **options):
        plans = candidates()
        self.stdout.write('patients to record as never smoked: %d' % len(plans))
        self.stdout.write('patient ids: %s' % ', '.join(str(p.patient_id) for p in plans[:60]))
        written = 0
        if options['apply']:
            for plan in plans:
                smoking.set_history(plan.patient, plan.not_appropriate_by, smoking.NEVER)
                touch_patient_stamp(plan.patient_id)
                written += 1
            self.stdout.write('recorded: %d' % written)
        else:
            self.stdout.write('DRY RUN: nothing written. Pass --apply to write.')
        _LOGGER.info(json.dumps({'event': 'smoking_from_screening_reasons', 'applied': bool(options['apply']),
                                 'found': len(plans), 'written': written}))
