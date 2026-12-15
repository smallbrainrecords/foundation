"""Risk levels for the screenings (2026-12-15; SBR1
PLAN_SCREENING_REPORT_READER_2026-12.md, "Risk level per organ").

Two levels, average and high. High risk carries a schedule of its own: the
age screening starts and how often it repeats, taken from the owner's table
below by the reason chosen, and changeable by hand for one patient.

Pure: nothing here touches the database. `emr.screening.status` reads
`schedule()`; the plan route checks what is saved with `REASONS`.

Load-bearing rules:
  * `risk_start_age` and `risk_interval_years` on the plan hold only what a
    person set by hand. Empty means "from the table", so a later change to the
    table reaches every chart nobody edited.
  * A reason whose interval is for a person to choose (`ask_years`: an own
    adenoma follows its report, an IBD or Lynch patient follows the
    specialist) is never given a routine interval in silence: ten years would
    be far too long. The route refuses it until an interval or a next due
    date is set.
  * High risk marked before 2026-12-15, or from an older app, has no reason
    key: it screens as it always did (`rule.high_risk_min_age`, else at once,
    on the routine interval).
  * Lung has no reasons: smoking history decides it. Nor has the eye exam.
"""
from dataclasses import dataclass

AVERAGE, HIGH = 'normal', 'high'        # 'normal' is the stored word since 2026-11-30

OTHER = 'other'
MIN_START_AGE, MAX_START_AGE = 10, 90
MIN_YEARS, MAX_YEARS = 1, 20


@dataclass(frozen=True)
class Reason:
    key: str
    label: str
    start_age: int | None = None     # None: from now, whatever the age
    years: int | None = None         # None: the test's own interval, or ask
    ask_years: bool = False          # a person must choose the interval
    hint: str = ''


_OTHER = Reason(OTHER, 'Another reason', hint='Say why. Leave a number empty to use the routine one.')

#: The owner's table, approved 2026-12-15. Not checked against guideline text.
REASONS = {
    'colon': (
        Reason('relative', 'Parent, sibling or child with colon cancer', 40, 5),
        Reason('adenoma', 'Own adenoma', ask_years=True,
               hint='Use the repeat interval on the colonoscopy report.'),
        Reason('ibd', "Crohn's or ulcerative colitis", ask_years=True, hint='The specialist sets the interval.'),
        Reason('genetic', 'Lynch syndrome or polyposis', ask_years=True, hint='The specialist sets the interval.'),
        Reason('cancer', 'Own colon cancer', ask_years=True, hint='The specialist sets the interval.'),
        _OTHER),
    'breast': (
        Reason('relative', 'Parent, sibling or child with breast cancer', 40, 1,
               hint='If the relative was under 50, set the start age.'),
        Reason('genetic', 'BRCA or another gene', 40, 1, hint='Often starts earlier: set the start age.'),
        Reason('radiation', 'Chest radiation', 40, 1, hint='Often starts earlier: set the start age.'),
        _OTHER),
    'prostate': (
        Reason('relative', 'Father, brother or son with prostate cancer', 40, 2),
        Reason('black', 'Black', 40, 2),
        Reason('genetic', 'BRCA or another gene', 40, 2),
        _OTHER),
    'cervix': (
        Reason('cin', 'CIN 2 or worse', ask_years=True, hint='Continues past 65.'),
        Reason('immune', 'Immune suppression', ask_years=True, hint='Continues past 65.'),
        _OTHER),
    'bone_density': (
        Reason('steroid', 'Long-term steroid', years=2),
        Reason('fracture', 'Fracture', years=2),
        Reason('low_weight', 'Low weight', years=2),
        _OTHER),
    'aaa': (
        Reason('relative', 'Parent or sibling with an aneurysm', 65, hint='Once, never-smokers too.'),
        _OTHER),
}


def has_control(screening):
    """Whether this screening has a risk level to set at all."""
    return screening in REASONS


def reason(screening, key):
    return next((r for r in REASONS.get(screening, ()) if r.key == key), None)


@dataclass(frozen=True)
class Schedule:
    reason: Reason | None
    start_age: int | None
    years: int | None
    start_by_hand: bool
    years_by_hand: bool


def schedule(screening, plan):
    """-> the high-risk schedule in force for a plan, or None at average
    risk. Reads with defaults: the status is also asked with plain objects."""
    if plan is None or getattr(plan, 'risk', AVERAGE) != HIGH:
        return None
    why = reason(screening, getattr(plan, 'risk_reason', '') or '')
    start, years = getattr(plan, 'risk_start_age', None), getattr(plan, 'risk_interval_years', None)
    return Schedule(
        reason=why,
        start_age=start if start is not None else (why.start_age if why else None),
        years=years if years is not None else (why.years if why else None),
        start_by_hand=start is not None, years_by_hand=years is not None)
