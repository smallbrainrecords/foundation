"""Which of a chart's problems are diabetes (2026-12-03): the diabetic eye
exam's group (`emr.screening.DIABETIC_EYE`).

A problem is diabetes when its ICD-10 code is diabetes (E08, E09, E10, E11,
E13) or, for a problem with no such code, its name says diabetes and is not
gestational diabetes, prediabetes or diabetes insipidus. Prediabetes (R73)
and gestational diabetes (O24) never count, whatever the name says. Only
active problems count.

Measured on the owner's copy of the charts on 2026-12-03: about 300 active
diabetes problems, 265 of them "Diabetes mellitus type 2" (E11, 44054006),
the rest type 1, complications coded E11/E13, and a few uncoded ones named
"diabetes type ii".

The same rule is in the app (`ScreeningRules.looksLikeDiabetes`), which uses
it only to decide whether a problem page should ask for the eye exam at all;
the server's answer (`diabetes_problem_ids`) decides what is shown.
"""
import datetime
from dataclasses import dataclass

from django.db.models import Q

DIABETES_ICD = ('E08', 'E09', 'E10', 'E11', 'E13')
NEVER_ICD = ('O24', 'R73')
NOT_DIABETES_WORDS = ('gestational', 'insipidus', 'prediabet', 'pre-diabet', 'pre diabet')
#: Diabetes mellitus itself (not a complication): the problem an eye-exam
#: todo goes on when the chart has more than one diabetes problem.
MAIN_CONCEPTS = ('73211009', '44054006', '46635009')


def is_diabetes(name, icd10):
    code = (icd10 or '').strip().upper()
    if code[:3] in DIABETES_ICD:
        return True
    if code[:3] in NEVER_ICD:
        return False
    words = (name or '').lower()
    return 'diabet' in words and not any(w in words for w in NOT_DIABETES_WORDS)


@dataclass(frozen=True)
class DiabetesProblem:
    problem_id: int
    added_on: datetime.date | None
    main: bool


def _main(concept_id, name, icd10):
    if (concept_id or '') in MAIN_CONCEPTS:
        return True
    code = (icd10 or '').strip().upper()
    if code in ('E10.9', 'E11.9', 'E13.9', 'E11.65', 'E10.65'):
        return True
    return (name or '').lower().startswith(('diabetes', 'type 2 diabetes', 'type 1 diabetes', 'type ii diabetes'))


def diabetes_problems(patient_ids):
    """-> {patient_id: [DiabetesProblem, ...]} for these charts' active
    diabetes problems, the problem an eye todo goes on first."""
    from .models import Problem

    ids = [int(p) for p in patient_ids]
    if not ids:
        return {}
    wanted = Q(problem_name__icontains='diabet')
    for prefix in DIABETES_ICD:
        wanted |= Q(icd10_code__startswith=prefix)
    found = {}
    rows = (Problem.objects.filter(patient_id__in=ids, is_active=True).filter(wanted)
            .order_by('id').values_list('id', 'patient_id', 'problem_name', 'icd10_code', 'concept_id', 'start_date'))
    for problem_id, patient_id, name, icd10, concept_id, added in rows:
        if not is_diabetes(name, icd10):
            continue
        found.setdefault(patient_id, []).append(DiabetesProblem(
            problem_id=problem_id, added_on=_local_date(added), main=_main(concept_id, name, icd10)))
    for problems in found.values():
        problems.sort(key=lambda p: (not p.main, p.problem_id))
    return found


def since(problems):
    """The day diabetes reached the chart (the earliest problem's), or True
    when no date is known, or None for no diabetes: `screening.status`'s
    `diabetes` argument."""
    if not problems:
        return None
    days = [p.added_on for p in problems if p.added_on]
    return min(days) if days else True


def _local_date(moment):
    from . import screening
    return screening._local_date(moment)
