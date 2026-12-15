"""The screening module's rules and status (2026-11-30).

SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B: colon, breast,
cervix, lung, bone density and the one-time abdominal aortic aneurysm
ultrasound, tracked on every Fit and well problem.

Pure: nothing here reads or writes the database. `status()` takes the
patient's plan row for the screening (or None), its screening events, the
date of birth, sex, smoking history and today, and says where the screening
stands. The models (`emr.models.ScreeningPlan`, `ScreeningEvent`) fit its
arguments as they are; so does any object with the same attributes, which is
how the tests and the import's dry run call it.

**Rules version 4** (2026-12-15, owner decisions) gives high risk a schedule
of its own: a start age and a repeat interval, from the owner's table by
reason or set by hand (`emr.screening_risk`).

**Rules version 3** (2026-12-07, owner decisions) adds prostate cancer
screening (`PROSTATE`): a decision each man makes with his physician, not a
test that falls due on its own. Men 55 to 69 are offered the conversation; a
man a physician marked high risk (a father or brother with prostate cancer,
Black men, BRCA2) from 40; a PSA every 2 years once chosen. It is listed only
while `SCREENING_PROSTATE_ENABLED` is on, and the nightly job never makes its
todo (`automatic_todo`): the Fit and well page offers it instead. The same
day, smoking history got a record a staff member can set
(`emr.smoking`), read beside the check-in answers.

**Rules version 2** (2026-12-03, PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md step
2) adds the diabetic eye exam (`DIABETIC_EYE`): adults with an active
diabetes problem, a dilated or retinal exam by an eye professional (or
retinal photos one reads) every year, every 2 years after an exam with no
retinopathy (measure 117 counts either; the ADA allows 1 to 2 years). An exam
that finds retinopathy keeps the yearly interval instead of waiting for a
physician's date: the eye doctor follows the retinopathy, and the chart still
needs the next exam. It is listed only for patients with diabetes and only
while `SCREENING_DIABETIC_EYE_ENABLED` is on; its todos start from
`SCREENING_DIABETIC_EYE_LAUNCHED_ON`, not the module's launch day.

**Rules version 1** is the USPSTF's routine screening. The owner follows his
association, the AAFP (decision 18), which adopts the USPSTF's
recommendations; each rule names its source and says where the AAFP differs.
A new version is a reviewed code change: move `RULE_VERSION` and say what
changed. Owner decisions 2026-11-30: colon starts at 45 (the USPSTF's age,
where the AAFP differs), and old colonoscopies with small hyperplastic polyps
read as normal.

Statuses (the first seven are the plan's; the last three exist so the
function never has to guess):

  due              the due date has come (overdue included)
  coming_due       due within the next 30 days
  up_to_date       done within its interval (or once, for a one-time test)
  declined         the patient declined; due again 12 months after
  not_appropriate  stopped by a physician or mid-level until undone
  not_yet_due      the patient reaches the starting age later
  ordered          an order is out: no new reminder until a result arrives
                   or 90 days pass
  abnormal         the last result was abnormal: a physician or mid-level
                   sets the next due date (decision 9)
  does_not_apply   outside the screened group: the other sex, past the upper
                   age, never smoked, too few pack-years, quit too long ago,
                   no diabetes (the eye exam)
  needs_info       the rule cannot decide without a date of birth, the sex
                   or a smoking history

Load-bearing rules:
  * A test whose type was not stated counts with the shortest interval of its
    screening, and a patient's time range counts as its older end (the caller
    dates it so): a reminder is never late because of what wasn't said.
  * The due date is the latest day any normal (or not-stated) test covers, so
    a FIT after a colonoscopy never shortens the colonoscopy's ten years.
  * An abnormal last result ends the routine interval: the screening waits
    for a physician's date and says so.
  * A physician's date (`next_due`) or high risk puts the patient in the
    screened group whatever the age, sex or smoking rules say. The date holds
    until a test performed after the day it was set (a test of that same day
    is the one the physician was answering).
  * A high-risk interval replaces the screening's longest one (a colonoscopy's
    ten years, a one-time DEXA) and never stretches a shorter test: a FIT
    still covers one year on an "every 5 years" schedule.
  * "Ordered" and "declined" count only when they are no older than the last
    test: a test performed after them answers them.
  * Tests dated after today are ignored (they cannot have been done).
"""
import datetime
from dataclasses import dataclass

from django.conf import settings

from . import screening_risk

RULE_VERSION = 4

COMING_DUE_DAYS = 30
DECLINED_YEARS = 1          # due again 12 months after declining (decision 8)
ORDERED_DAYS = 90           # an open order quiets the reminder this long

ONCE = 'once'               # a one-time test, or a repeat only a physician sets

COLON = 'colon'
BREAST = 'breast'
CERVIX = 'cervix'
LUNG = 'lung'
BONE_DENSITY = 'bone_density'
AAA = 'aaa'
DIABETIC_EYE = 'diabetic_eye'
PROSTATE = 'prostate'
#: The six on every Fit and well problem. The diabetic eye exam is listed
#: beside them only while switched on (`enabled_screenings`).
SCREENINGS = (COLON, BREAST, CERVIX, LUNG, BONE_DENSITY, AAA)

NORMAL, ABNORMAL, NOT_STATED = 'normal', 'abnormal', 'not_stated'
RESULTS = (NORMAL, ABNORMAL, NOT_STATED)
SOURCES = ('report', 'patient', 'staff', 'legacy')

DUE = 'due'
COMING_DUE = 'coming_due'
UP_TO_DATE = 'up_to_date'
DECLINED = 'declined'
NOT_APPROPRIATE = 'not_appropriate'
NOT_YET_DUE = 'not_yet_due'
ORDERED = 'ordered'
ABNORMAL_RESULT = 'abnormal'
DOES_NOT_APPLY = 'does_not_apply'
NEEDS_INFO = 'needs_info'
STATUSES = (DUE, COMING_DUE, UP_TO_DATE, DECLINED, NOT_APPROPRIATE, NOT_YET_DUE, ORDERED,
            ABNORMAL_RESULT, DOES_NOT_APPLY, NEEDS_INFO)

TEST_NAMES = {
    'colonoscopy': 'colonoscopy',
    'fit': 'FIT',
    'fobt': 'guaiac stool test',
    'stool_dna': 'stool DNA test (Cologuard)',
    'stool_test': 'stool test (FIT or Cologuard, not stated)',
    'ct_colonography': 'CT colonography',
    'flexible_sigmoidoscopy': 'flexible sigmoidoscopy',
    'mammogram': 'mammogram',
    'cytology': 'Pap test (cytology)',
    'hpv': 'HPV test',
    'cotest': 'Pap and HPV co-test',
    'ldct': 'low-dose CT of the chest',
    'dexa': 'DEXA scan',
    'aaa_ultrasound': 'aortic ultrasound',
    'eye_exam': 'diabetic eye exam',
    'retinal_photo': 'retinal photos',
    'psa': 'PSA',
}


@dataclass(frozen=True)
class Rule:
    key: str
    title: str
    sex: str | None              # 'female' / 'male'; None for everyone
    min_age: int
    max_age: int | None          # the last year of age screened; None = no end
    intervals: dict              # test type -> years, or ONCE
    code: str                    # the ICD-10-CM screening code an order carries
    source: str
    url: str
    aafp: str                    # where the AAFP stands, and any difference
    note: str = ''
    under_30_years: int | None = None    # cervix: every test counts this many years before 30
    min_pack_years: int | None = None    # lung
    quit_within_years: int | None = None  # lung
    ever_smoked: bool = False            # aaa
    needs_diabetes: bool = False         # diabetic eye: an active diabetes problem
    normal_years: int | None = None      # diabetic eye: a normal test covers this long instead
    abnormal_years: int | None = None    # diabetic eye: an abnormal test still covers this long
    result_words: dict | None = None     # 'normal' / 'abnormal' in this screening's words
    high_risk_min_age: int | None = None  # prostate: a high-risk patient starts here, not at once
    shared_decision: bool = False        # prostate: "due" means a conversation, not an order
    automatic_todo: bool = True          # False: the nightly job never makes this screening's todo

    def shortest(self):
        years = [y for y in self.intervals.values() if y != ONCE]
        return min(years) if years else ONCE

    def population(self):
        """The screened group in words."""
        who = {None: 'Adults', 'female': 'Women', 'male': 'Men'}[self.sex]
        ages = '%d and older' % self.min_age if self.max_age is None else '%d to %d' % (self.min_age, self.max_age)
        extra = ''
        if self.min_pack_years:
            extra = ' with %d or more pack-years who smoke now or quit within %d years' % (
                self.min_pack_years, self.quit_within_years)
        elif self.ever_smoked:
            extra = ' who have ever smoked'
        elif self.needs_diabetes:
            extra = ' with diabetes'
        return '%s %s%s' % (who, ages, extra)


RULES = {
    COLON: Rule(
        key=COLON, title='Colon cancer screening', sex=None, min_age=45, max_age=75,
        intervals={'colonoscopy': 10, 'fit': 1, 'fobt': 1, 'stool_dna': 3, 'stool_test': 1,
                   'ct_colonography': 5, 'flexible_sigmoidoscopy': 5},
        code='Z12.11',
        source='USPSTF 2021, Colorectal Cancer: Screening (grade A at 50 to 75, grade B at 45 to 49): '
               'colonoscopy every 10 years, FIT or high-sensitivity guaiac test every year, stool DNA '
               'every 1 to 3 years, CT colonography or flexible sigmoidoscopy every 5 years.',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/colorectal-cancer-screening',
        aafp='DIFFERS at 45 to 49: the AAFP (2021) recommends screening at 50 to 75 and finds the '
             'evidence insufficient at 45 to 49 (an "I" statement, not a recommendation against). The '
             'owner chose to start at 45 (2026-11-30).',
        note='Stool DNA uses 3 years (the labelled interval). A stool test whose type was not stated '
             'counts as a FIT (1 year). High risk is set by a physician.',
    ),
    BREAST: Rule(
        key=BREAST, title='Breast cancer screening', sex='female', min_age=40, max_age=74,
        intervals={'mammogram': 2},
        code='Z12.31',
        source='USPSTF 2024, Breast Cancer: Screening (grade B): a mammogram every 2 years at 40 to 74.',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/breast-cancer-screening',
        aafp='Same: the AAFP backed it in 2024.',
    ),
    CERVIX: Rule(
        key=CERVIX, title='Cervical cancer screening', sex='female', min_age=21, max_age=65,
        intervals={'cytology': 3, 'hpv': 5, 'cotest': 5}, under_30_years=3,
        code='Z12.4',
        source='USPSTF 2018, Cervical Cancer: Screening (grade A): cytology every 3 years at 21 to 29; '
               'at 30 to 65 cytology every 3 years, high-risk HPV every 5, or co-testing every 5.',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/cervical-cancer-screening',
        aafp='No separate AAFP statement was found; American Family Physician publishes the USPSTF one (2019).',
        note='Ends after 65 (adequate prior screening is a physician\'s judgment). A hysterectomy that '
             'removed the cervix is "not appropriate", marked by a physician or mid-level.',
    ),
    LUNG: Rule(
        key=LUNG, title='Lung cancer screening', sex=None, min_age=50, max_age=80,
        intervals={'ldct': 1}, min_pack_years=20, quit_within_years=15,
        code='Z12.2',
        source='USPSTF 2021, Lung Cancer: Screening (grade B): low-dose CT every year at 50 to 80 with a '
               '20 pack-year history who smoke now or quit within the past 15 years.',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/lung-cancer-screening',
        aafp='Same: the AAFP adopted it in 2021.',
        note='Stops 15 years after quitting. Smoking history comes from the latest Yearly physical or '
             'Medicare wellness form.',
    ),
    BONE_DENSITY: Rule(
        key=BONE_DENSITY, title='Bone density screening', sex='female', min_age=65, max_age=None,
        intervals={'dexa': ONCE},
        code='Z13.820',
        source='USPSTF 2025, Osteoporosis to Prevent Fractures: Screening (grade B for women 65 and older).',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/osteoporosis-screening',
        aafp='Not checked against a separate AAFP statement.',
        note='The physician sets any repeat interval (a next due date). A younger woman at risk is added '
             'by a physician (a next due date or high risk).',
    ),
    AAA: Rule(
        key=AAA, title='Abdominal aortic aneurysm screening', sex='male', min_age=65, max_age=75,
        intervals={'aaa_ultrasound': ONCE}, ever_smoked=True,
        code='Z13.6',
        source='USPSTF 2019, Abdominal Aortic Aneurysm: Screening (grade B): one ultrasound for men 65 '
               'to 75 who have ever smoked.',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/abdominal-aortic-aneurysm-screening',
        aafp='Same, as far as American Family Physician\'s summary of the USPSTF statement shows.',
    ),
    DIABETIC_EYE: Rule(
        key=DIABETIC_EYE, title='Diabetic eye exam', sex=None, min_age=18, max_age=None,
        intervals={'eye_exam': 1, 'retinal_photo': 1}, needs_diabetes=True, normal_years=2,
        abnormal_years=1, result_words={NORMAL: 'no retinopathy', ABNORMAL: 'retinopathy'},
        code='',
        source='ADA Standards of Care in Diabetes 2025, section 12 (Retinopathy, Neuropathy, and Foot '
               'Care): a dilated, comprehensive '
               'eye exam by an ophthalmologist or optometrist, or retinal photographs read by one, every '
               'year; every 1 to 2 years after an exam with no retinopathy. CMS measure 117 (Diabetes: Eye '
               'Exam) counts a retinal exam in the year, or one with no retinopathy the year before.',
        url='https://diabetesjournals.org/care/issue/48/Supplement_1',
        aafp='The USPSTF and the AAFP have no statement on it; this follows the ADA and measure 117.',
        note='Every year; every 2 years after an exam that found no retinopathy (owner\'s choice of the '
             'two, 2026-12-03). An exam that found retinopathy keeps the yearly interval: the eye doctor '
             'follows the retinopathy. No ICD-10 screening code: the order carries the diabetes code.',
    ),
    PROSTATE: Rule(
        key=PROSTATE, title='Prostate cancer screening', sex='male', min_age=55, max_age=69,
        intervals={'psa': 2}, high_risk_min_age=40, shared_decision=True, automatic_todo=False,
        code='Z12.5',
        source='USPSTF 2018, Prostate Cancer: Screening (grade C at 55 to 69: an individual decision '
               'after discussing benefits and harms; grade D at 70 and older: do not screen). It names '
               'Black men and men with a family history as higher risk without a separate recommendation.',
        url='https://www.uspreventiveservicestaskforce.org/uspstf/recommendation/prostate-cancer-screening',
        aafp='Not checked against the AAFP\'s own statement (it has advised against routine PSA '
             'screening and for shared decisions at 55 to 69).',
        note='"Due" means talk it over; "declined" comes back 12 months later. High risk is set by a '
             'physician or mid-level and starts at 40; a PSA every 2 years (owner decisions 2026-12-07). '
             'No automatic todo is made.',
    ),
}

#: test type -> the screening it belongs to
TEST_SCREENING = {test: key for key, rule in RULES.items() for test in rule.intervals}


def enabled():
    """The module's switch, `SCREENING_ENABLED` (off unless set)."""
    return bool(getattr(settings, 'SCREENING_ENABLED', False))


def diabetic_eye_enabled():
    """The eye exam's own switch, `SCREENING_DIABETIC_EYE_ENABLED` (off
    unless set): off, it is listed nowhere, written to by no route and acted
    on by no job."""
    return enabled() and bool(getattr(settings, 'SCREENING_DIABETIC_EYE_ENABLED', False))


def prostate_enabled():
    """Prostate screening's own switch, `SCREENING_PROSTATE_ENABLED` (off
    unless set), as the eye exam's."""
    return enabled() and bool(getattr(settings, 'SCREENING_PROSTATE_ENABLED', False))


def enabled_screenings():
    """The screenings in use today, in order."""
    return (SCREENINGS + ((PROSTATE,) if prostate_enabled() else ())
            + ((DIABETIC_EYE,) if diabetic_eye_enabled() else ()))


def is_in_use(key):
    return (key in SCREENINGS or (key == DIABETIC_EYE and diabetic_eye_enabled())
            or (key == PROSTATE and prostate_enabled()))


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

def add_years(day, years):
    """`day` moved by whole calendar years (29 February -> 28 February)."""
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def age_on(birth_date, day):
    if birth_date is None or day is None:
        return None
    return day.year - birth_date.year - ((day.month, day.day) < (birth_date.month, birth_date.day))


def fmt(day):
    return '%d/%d/%d' % (day.month, day.day, day.year) if day else ''


def _every(years):
    return 'every year' if years == 1 else 'every %d years' % years


def _local_date(moment):
    if moment is None:
        return None
    if isinstance(moment, datetime.datetime):
        from django.utils import timezone
        return timezone.localtime(moment).date() if timezone.is_aware(moment) else moment.date()
    return moment


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Smoking:
    """What is known of the patient's smoking (lung and AAA). `status` is
    'current', 'former', 'never' or None (not known); `source` says where it
    came from, for the reply."""
    status: str | None = None
    pack_years: float | None = None
    quit_year: int | None = None
    source: str = ''

    def ever(self):
        if self.status in ('current', 'former'):
            return True
        if self.status == 'never':
            return False
        if self.pack_years is not None:
            return self.pack_years > 0
        return None


@dataclass
class Status:
    screening: str
    status: str
    applies: bool | None
    due_on: datetime.date | None = None
    basis: str = ''              # routine, start, physician, high_risk, declined, once
    reason: str = ''
    missing: tuple = ()
    last: object = None          # the most recent test
    covering: object = None      # the test the due date comes from
    interval: object = None      # years (or ONCE) the covering test carries
    start: datetime.date | None = None
    schedule: object = None      # screening_risk.Schedule while at high risk


def interval_for(screening, test_type, birth_date=None, performed_on=None):
    """Years (or ONCE) a test of `test_type` covers. A type not stated, or
    not this screening's, counts as the shortest interval."""
    rule = RULES[screening]
    if rule.under_30_years is not None:
        age = age_on(birth_date, performed_on)
        if age is None or age < 30:
            return rule.under_30_years
    return rule.intervals.get(test_type or '', rule.shortest())


def _high_risk_years(rule, test_type, years, risk_years):
    """The interval a test carries on a high-risk schedule."""
    if risk_years is None:
        return years
    own = rule.intervals.get(test_type or '')
    longest = [y for y in rule.intervals.values() if y != ONCE]
    if own == ONCE or (own is not None and longest and own == max(longest)):
        return risk_years
    return risk_years if years == ONCE else min(years, risk_years)


def _covered_until(rule, event, birth_date, risk_years=None):
    years = interval_for(rule.key, event.test_type, birth_date, event.performed_on)
    if rule.normal_years and event.result == NORMAL:
        years = rule.normal_years
    elif rule.abnormal_years and event.result == ABNORMAL:
        years = rule.abnormal_years
    years = _high_risk_years(rule, event.test_type, years, risk_years)
    return (None if years == ONCE else add_years(event.performed_on, years)), years


def _sort_key(event):
    entered = getattr(event, 'entered_at', None)
    if isinstance(entered, datetime.datetime) and entered.tzinfo is not None:
        entered = entered.replace(tzinfo=None)
    return (event.performed_on, entered or datetime.datetime.min, getattr(event, 'id', None) or 0)


def _tests(screening, events, today):
    kept = [e for e in events
            if getattr(e, 'screening', screening) == screening
            and e.performed_on is not None and e.performed_on <= today]
    return sorted(kept, key=_sort_key)


def _test_words(event):
    name = TEST_NAMES.get(event.test_type or '', 'test (type not stated)')
    words = '%s %s' % (name, fmt(event.performed_on))
    if getattr(event, 'source', '') == 'patient' and not getattr(event, 'document_id', None):
        words += ' (patient-reported)'
    return words


def _physician_due(plan, tests):
    """The physician's date, while no test has been performed after the day
    it was set."""
    if plan is None or not plan.next_due:
        return None
    set_on = _local_date(plan.next_due_set_at)
    if set_on is not None and any(t.performed_on > set_on for t in tests):
        return None
    return plan.next_due


def _population(rule, age, sex, smoking, birth_date, today, diabetes=None):
    """-> (status, start, reason, missing): DOES_NOT_APPLY or NEEDS_INFO with
    a reason, or None with the day the patient enters the group."""
    missing = []
    if rule.needs_diabetes and not diabetes:
        return DOES_NOT_APPLY, None, 'For patients with diabetes.', ()
    if rule.sex is not None:
        if sex not in ('female', 'male'):
            missing.append('sex')
        elif sex != rule.sex:
            return DOES_NOT_APPLY, None, 'For %s only.' % ('women' if rule.sex == 'female' else 'men'), ()
    if age is None:
        missing.append('date of birth')
    elif rule.max_age is not None and age > rule.max_age:
        return DOES_NOT_APPLY, None, 'Ends at %d.' % rule.max_age, ()
    smokes = rule.min_pack_years is not None or rule.ever_smoked
    ever = smoking.ever()
    if smokes:
        if ever is False:
            return DOES_NOT_APPLY, None, 'Never smoked.', ()
        quit = smoking.quit_year if smoking.status != 'current' else None
        if rule.quit_within_years and quit and today.year - quit > rule.quit_within_years:
            return DOES_NOT_APPLY, None, 'Quit more than %d years ago (%d).' % (rule.quit_within_years, quit), ()
        if rule.min_pack_years and smoking.pack_years is not None and smoking.pack_years < rule.min_pack_years:
            return DOES_NOT_APPLY, None, 'Fewer than %d pack-years (%g).' % (
                rule.min_pack_years, smoking.pack_years), ()
    if missing:
        return NEEDS_INFO, None, 'Needs the %s.' % ' and '.join(missing), tuple(missing)
    start = add_years(birth_date, rule.min_age)
    if rule.needs_diabetes and isinstance(diabetes, datetime.date) and diabetes > start:
        # The eye exam is owed from the day diabetes reached the chart.
        start = diabetes
    if age >= rule.min_age and smokes:
        if ever is None:
            missing.append('smoking history')
        elif rule.min_pack_years:
            if smoking.pack_years is None:
                missing.append('pack-years')
            if smoking.status != 'current' and not smoking.quit_year:
                missing.append('year quit' if smoking.status == 'former' else 'whether they still smoke')
        if missing:
            return NEEDS_INFO, start, 'Needs the %s.' % ' and '.join(missing), tuple(missing)
    return None, start, '', ()


def status(screening, today, *, birth_date=None, sex=None, smoking=None, plan=None, events=(), diabetes=None):
    """Where one screening stands for one patient today. See the module
    docstring for the statuses and rules. `diabetes`: the patient has an
    active diabetes problem (the eye exam's group): the day it was added to
    the chart, True when that is not known, or None/False."""
    rule = RULES[screening]
    smoking = smoking or Smoking()
    tests = _tests(screening, events, today)
    last = tests[-1] if tests else None

    if plan is not None and plan.not_appropriate_at:
        why = getattr(plan, 'not_appropriate_reason', '') or ''
        return Status(screening, NOT_APPROPRIATE, False, last=last,
                      reason='Not appropriate%s.' % (': %s' % why.rstrip('.') if why else ''))

    physician_due = _physician_due(plan, tests)
    schedule = screening_risk.schedule(screening, plan)
    high_risk = schedule is not None
    age = age_on(birth_date, today)
    start = None
    if physician_due is None and not high_risk:
        verdict, start, why, missing = _population(rule, age, sex, smoking, birth_date, today, diabetes)
        if verdict is not None:
            return Status(screening, verdict, False if verdict == DOES_NOT_APPLY else None,
                          reason=why, missing=missing, last=last, start=start)

    # The latest day any normal or not-stated test covers.
    covering, covered, years, forever = None, None, None, False
    for test in tests:
        if test.result == ABNORMAL and not rule.abnormal_years:
            continue
        until, test_years = _covered_until(
            rule, test, birth_date, schedule.years if high_risk else None)
        if until is None:
            covering, covered, years, forever = test, None, test_years, True
        elif not forever and (covered is None or until >= covered):
            covering, covered, years = test, until, test_years
    abnormal = (last is not None and last.result == ABNORMAL and physician_due is None
                and not rule.abnormal_years)

    if physician_due is not None:
        due, basis = physician_due, 'physician'
    elif abnormal:
        due, basis = None, ''
    elif forever:
        due, basis = None, 'once'
    elif covered is not None:
        due, basis = covered, 'routine'
    elif high_risk:
        due, basis = _local_date(getattr(plan, 'risk_set_at', None)) or today, 'high_risk'
        start_age = schedule.start_age
        if start_age is None and schedule.reason is None:
            start_age = rule.high_risk_min_age
        if start_age is not None and birth_date is not None:
            # High risk starts at an age of its own (prostate at 40).
            start = add_years(birth_date, start_age)
            due = max(due, start)
    else:
        due, basis = start, 'start'

    def after_last(day):
        return day is not None and (last is None or day >= last.performed_on)

    order_open = plan is not None and after_last(plan.ordered_on) and \
        today < plan.ordered_on + datetime.timedelta(days=ORDERED_DAYS)
    decline_open = plan is not None and after_last(plan.declined_on) and basis != 'once'
    if order_open and decline_open:
        if plan.declined_on > plan.ordered_on:
            order_open = False
        else:
            decline_open = False

    result = Status(screening, '', True, due_on=due, basis=basis, last=last, covering=covering,
                    interval=years, start=start, schedule=schedule)
    if order_open:
        lapse = plan.ordered_on + datetime.timedelta(days=ORDERED_DAYS)
        result.status = ORDERED
        result.reason = 'Ordered %s: no new reminder until a result arrives or %s.' % (
            fmt(plan.ordered_on), fmt(lapse))
        return result
    if decline_open:
        again = add_years(plan.declined_on, DECLINED_YEARS)
        if abnormal:
            if today < again:
                result.status, result.due_on, result.basis = DECLINED, again, 'declined'
                result.reason = 'Declined %s: due again %s.' % (fmt(plan.declined_on), fmt(again))
                return result
        elif due is None or again > due:
            due = result.due_on = again
            basis = result.basis = 'declined'
            if today < again - datetime.timedelta(days=COMING_DUE_DAYS):
                result.status = DECLINED
                result.reason = 'Declined %s: due again %s.' % (fmt(plan.declined_on), fmt(again))
                return result
    if abnormal:
        result.status, result.due_on, result.basis = ABNORMAL_RESULT, None, ''
        detail = getattr(last, 'result_detail', '') or ''
        result.reason = 'Abnormal %s%s: a physician or mid-level sets the next due date.' % (
            _test_words(last), ' (%s)' % detail if detail else '')
        return result
    soon = today + datetime.timedelta(days=COMING_DUE_DAYS)
    # Turning 45 is "coming due" in the 30 days before, like any due date.
    if start is not None and start > soon and basis in ('start', 'routine', 'declined', 'high_risk'):
        result.status = NOT_YET_DUE
        result.due_on = max(start, due) if due else start
        result.start = start
        result.reason = ('High risk: starts at %d (%s).' % (age_on(birth_date, start), fmt(start))
                         if basis == 'high_risk' else 'Starts at %d (%s).' % (rule.min_age, fmt(start)))
        return result

    if due is None:
        # Only a one-time test (or one only a physician repeats) leaves no date.
        result.status = UP_TO_DATE
        result.reason = 'Done: %s. %s' % (
            _test_words(covering),
            'A physician sets any repeat.' if rule.key == BONE_DENSITY else 'A one-time test.')
        return result
    result.status = DUE if due <= today else COMING_DUE if due <= soon else (
        UP_TO_DATE if tests else NOT_YET_DUE)
    result.reason = _due_reason(result, rule, plan, due, basis, covering, years, today)
    return result


def _due_reason(result, rule, plan, due, basis, covering, years, today):
    when = {DUE: 'Due since %s' % fmt(due) if due < today else 'Due today',
            COMING_DUE: 'Due %s' % fmt(due),
            UP_TO_DATE: 'Next due %s' % fmt(due),
            NOT_YET_DUE: 'Next due %s' % fmt(due)}[result.status]
    if basis == 'routine':
        why = 'last %s, %s%s' % (_test_words(covering), _every(years),
                                 ' (high risk)' if result.schedule is not None and result.schedule.years else '')
    elif basis == 'physician':
        why = 'the date a physician set'
    elif basis == 'declined':
        why = 'declined %s, due again 12 months later' % fmt(plan.declined_on)
    elif basis == 'high_risk':
        why = 'high risk, no test on record'
    elif rule.shared_decision:
        why = 'a decision to make together, no test on record from age %d' % rule.min_age
    elif rule.needs_diabetes:
        why = 'no eye exam on record since %s' % fmt(result.start) if result.start else 'no eye exam on record'
    else:
        why = 'no test on record from age %d' % rule.min_age
    return '%s: %s.' % (when, why)
