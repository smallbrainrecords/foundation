"""Bring the common problem lists up to date, once (owner decisions 2026-12-15).

    python manage.py setup_common_problems           # dry run: report only
    python manage.py setup_common_problems --apply   # write

The physician's list from the retired web app (29 acute, 32 chronic) becomes
the app's list, with two changes the owner chose:

  * Each diagnosis is moved to the SNOMED code and name current in the US
    release of 2026-03-01 (`HEAL`). 27 of the 61 needed it: 24 codes had been
    retired with a single successor; three had only "possibly equivalent"
    successors, and the one with the same name was chosen (GERD, knee pain as
    "Pain of knee region", hypothyroidism); the rest only had new names.
    Acute or chronic stays as the physician sorted it.
  * The four problems among the 15 acute and 15 chronic given to the most
    patients in the two years to 2026-12-15 that the list lacked are added
    (`ADD`), with the list's author. Counted on a clinic Mac's full copy of the
    charts: Fit and well and Postmenopausal state were left out, because the
    app adds both for you.

Made once (owner: "Once now"): nothing recounts it. A row someone has since
changed or removed is reported, never overwritten or put back. A code that
another row already holds is reported and skipped (concept ids are unique).
"""
from collections import Counter

from django.core.management.base import BaseCommand
from django.db import transaction

from emr.models import CommonProblem

# stored concept -> (current concept, current name), SNOMED CT US 2026-03-01.
HEAL = {
    '139313005': ('21522001', 'Abdominal pain (finding)'),
    '54856001': ('235595009', 'Gastroesophageal reflux disease (disorder)'),
    '390076006': ('1003722009', 'Pain of knee region (finding)'),
    '203132003': ('45326000', 'Pain of shoulder region (finding)'),
    '270478005': ('193462001', 'Insomnia (disorder)'),
    '237572004': ('40930008', 'Hypothyroidism (disorder)'),
    '139490008': ('25064002', 'Headache (finding)'),
    '201344004': ('95324001', 'Skin lesion (disorder)'),
    '139126000': ('84229001', 'Fatigue (finding)'),
    '139228007': ('29857009', 'Chest pain (finding)'),
    '271791002': ('386705008', 'Lightheadedness (finding)'),
    '14760008': ('14760008', 'Constipation (finding)'),
    '13645005': ('13645005', 'Chronic obstructive pulmonary disease (disorder)'),
    '200737004': ('123951002', 'Cellulitis of skin (disorder)'),
    '707724006': ('707724006', 'Liver enzymes level above reference range (finding)'),
    '398175007': ('860914002', 'Erectile dysfunction (disorder)'),
    '367207003': ('102556003', 'Pain in upper limb (finding)'),
    '156598006': ('49218002', 'Pain of hip region (finding)'),
    '390075005': ('10601006', 'Pain in lower limb (finding)'),
    '390077002': ('47933007', 'Foot pain (finding)'),
    '64593003': ('271737000', 'Anemia (disorder)'),
    '29423006': ('271594007', 'Syncope (finding)'),
    '166717003': ('166717003', 'Serum creatinine above reference range (finding)'),
    '123201004': ('57019003', 'Verruca vulgaris (disorder)'),
    '15167005': ('15167005', 'Harmful pattern of use of alcohol (disorder)'),
    '68256003': ('68256003', 'Glucose level above reference range (finding)'),
    '161967002': ('80313002', 'Palpitations (finding)'),
}

# (concept, name, acute or chronic): patients given it in the two years to 2026-12-15.
ADD = (
    ('49650001', 'Dysuria (finding)', 'acute'),              # 34 patients
    ('95898004', 'Tick bite (disorder)', 'acute'),           # 16
    ('34713006', 'Vitamin D deficiency (disorder)', 'chronic'),  # 23
    ('40739000', 'Dysphagia (disorder)', 'chronic'),         # 19
)


class Command(BaseCommand):
    help = 'Bring the common problem lists up to date, once (a dry run unless --apply).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Write the changes (default: report only).')

    def say(self, *fields):
        self.stdout.write('\t'.join('' if f is None else str(f) for f in fields))

    def handle(self, *args, **options):
        apply = options['apply']
        counts = Counter()
        self.say('mode', 'apply' if apply else 'dry-run')
        with transaction.atomic():
            rows = list(CommonProblem.objects.select_for_update().order_by('id'))
            held = {(r.concept_id or '').strip(): r for r in rows if (r.concept_id or '').strip()}
            authors = {r.author_id for r in rows if r.author_id is not None}
            author_id = authors.pop() if len(authors) == 1 else None
            self.say('rows', len(rows), 'author', author_id)

            for row in rows:
                stored = (row.concept_id or '').strip()
                if stored not in HEAL:
                    continue
                concept, name = HEAL[stored]
                if concept != stored and concept in held:
                    self.say('skip_code_taken', row.id, stored, concept, held[concept].id)
                    counts['skipped'] += 1
                    continue
                if concept == stored and row.problem_name == name:
                    continue
                self.say('update', row.id, row.problem_type, stored, '->', concept, row.problem_name, '->', name)
                counts['codes_changed' if concept != stored else 'renamed'] += 1
                if concept != stored:
                    held.pop(stored, None)
                    held[concept] = row
                if apply:
                    row.concept_id, row.problem_name = concept, name
                    row.save(update_fields=['concept_id', 'problem_name'])

            for concept, name, problem_type in ADD:
                if concept in held:
                    self.say('already_there', concept, name, held[concept].id)
                    counts['already_there'] += 1
                    continue
                self.say('add', problem_type, concept, name)
                counts['added'] += 1
                if apply:
                    held[concept] = CommonProblem.objects.create(
                        problem_name=name, concept_id=concept, problem_type=problem_type,
                        author_id=author_id)
            if not apply:
                transaction.set_rollback(True)
        self.say('summary', *(f'{k}={v}' for k, v in sorted(counts.items())))
