"""Screening todos: the nightly job, and what counts as an open screening
order (2026-12-02).

SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B, "Todos" and "Going
live without a backfill" (owner decisions 6 and 24). `make_screening_todos`
runs it; the screening list (`apps.mobile_api.screening`) reads
`open_orders()` so the app knows which todos stand for a screening.

Each night the job makes one todo per screening per due cycle, 30 days
before the due date:
  * on the patient's Fit and well problem (SNOMED 102499006), labelled
    "screening", titled "<screening> due" (`screening_orders.todo_title`),
    dated the due date;
  * tagged to the patient's physicians (`PatientController`), as the old
    colon job did (Screening settings, build step 5, will name others);
  * with a todo Activity row saying it was made automatically, and a
    "Tagged <name>" row per person, written by no one. No problem-side row:
    Fit and well's timeline is a clinical record read back years later, and a
    machine-written row per screening would bury it (the rule the document
    labels follow, 2026-09-08). Nothing touches the problem's
    `authenticated` flag: the job is not a person (decision 32's reading).

Load-bearing rules:
  * **Newly due only.** A screening acts only when its 30-day window opens
    on or after the launch day (`SCREENING_LAUNCHED_ON`). One already
    overdue, or already inside its window, at launch never gets a todo from
    the job, in any month: it shows as overdue on Fit and well, and as a
    ghost row for physicians, and the practice works it by hand. A 45th
    birthday or a 2-year anniversary after launch acts normally.
  * **Never beside an open order** (the plan: "none while an earlier
    screening todo is still open"). An open todo on the chart that names the
    screening (`screening_orders.match`), a todo the job made, or a todo of
    the old colon module, blocks a new one. The job's own todos block however
    old; any other open todo blocks only while it is fresh: made in the past
    year, or dated today or later (a scheduled future reminder). A
    mammogram order left open since 2019 is stale and must not silence the
    reminder for good.
  * **One todo per cycle**, by a `ScreeningTodo` row made in the same
    transaction as the todo (see the model; an order that lapses is a new
    cycle).
  * Only `due` and `coming_due` act: nothing for declined, not appropriate,
    ordered, abnormal (waiting for a physician's date), not yet due, up to
    date, does not apply or needs information.
  * **Todos a person planned** (2026-12-15, `add_planned`): Add Todo on a
    screening's row makes the next todo at once, whatever the interval, so a
    visit can show there is a plan. It is tagged to no one; each night the
    job tags the physicians of those whose date is 30 days away or less
    (`tag_coming_due`), once, however often a person untags.
  * **A todo follows its screening** (`follow`) while its date is still the
    one the screening gave it. A date a person set is never moved.
  * Active patients only, and only on a Fit and well problem: a chart
    without one gets no todo, and is counted.
  * A cap per run (`DEFAULT_MAX`): the rest wait for the next night, oldest
    due date first, and are counted.
  * **The diabetic eye exam** (2026-12-03, rules version 2) goes on the
    chart's diabetes problem instead of Fit and well (its order then carries
    the diabetes code a referral needs), and counts "newly due" from its own
    day, `SCREENING_DIABETIC_EYE_LAUNCHED_ON` (unset: the job makes none).
    A chart with no active diabetes problem has no eye exam at all.
"""
import datetime
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import screening as rules
from . import screening_check_in, screening_diabetes, screening_orders

LOGGER = logging.getLogger('smallbrain.screening')

FIT_AND_WELL = '102499006'
WINDOW_DAYS = rules.COMING_DUE_DAYS          # the todo comes 30 days before the due date
OPEN_ORDER_FRESH_DAYS = 365                  # an open order older than this, and not dated ahead, is stale
DEFAULT_MAX = 100                            # todos per run
LABEL_NAME = 'screening'
LABEL_CSS = 'todo-label-yellow'
LABEL_SNOMED = '360156006'                   # Screening intent (consolidate_labels)

AUTOMATIC = 'automatic'                      # made by this job
MATCHED = 'matched'                          # its words name the screening
LEGACY = 'legacy'                            # the old colon module's todo

ACTS = (rules.DUE, rules.COMING_DUE)


def _setting_date(name):
    raw = (getattr(settings, name, '') or '').strip()
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        return None


def launched_on():
    """`SCREENING_LAUNCHED_ON` as a date, or None (unset or not a date)."""
    return _setting_date('SCREENING_LAUNCHED_ON')


def eye_launched_on():
    """`SCREENING_DIABETIC_EYE_LAUNCHED_ON` as a date, or None: the day the
    eye exam's todos count "newly due" from (decision 24, for this rule)."""
    return _setting_date('SCREENING_DIABETIC_EYE_LAUNCHED_ON')


def launch_for(key, launched):
    """The launch day one screening's todos count from: the module's (or a
    dry run's `--launch`) for the six, the eye exam's own for it."""
    return eye_launched_on() if key == rules.DIABETIC_EYE else launched


def _civil_dob(value):
    """The chart's date of birth as the app reads it (check_in._civil_dob):
    the stored instant's UTC date."""
    if value is None:
        return None
    return value.astimezone(datetime.timezone.utc).date()


def _due_moment(day):
    """A todo's due date: local midnight of the day, as the app writes one."""
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time()),
                               timezone.get_current_timezone())


# ---------------------------------------------------------------------------
# Open screening orders
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OpenOrder:
    todo_id: int
    screening: str
    title: str
    due_on: datetime.date | None
    created_on: datetime.date | None
    kind: str          # AUTOMATIC (linked to the screening), MATCHED or LEGACY
    blocks: bool       # stops a new reminder (job todo) and the ghost row

    def as_json(self):
        return {'id': self.todo_id, 'title': self.title,
                'due_on': self.due_on.isoformat() if self.due_on else None,
                'kind': self.kind, 'blocks': self.blocks}


def classify(title, *, linked_screening=None, colon_cancer_id=None):
    """-> (screening, kind) for an open todo, or (None, None)."""
    if linked_screening:
        return linked_screening, AUTOMATIC
    found = screening_orders.screening_for(title)
    if found:
        return found, MATCHED
    if colon_cancer_id:
        return rules.COLON, LEGACY
    return None, None


def blocks(kind, created_on, due_on, today):
    """Whether an open screening order stops a new reminder. The job's own
    todos always do; any other only while fresh (see the module docstring)."""
    if kind == AUTOMATIC:
        return True
    if due_on is not None and due_on >= today:
        return True
    return created_on is not None and created_on > today - datetime.timedelta(days=OPEN_ORDER_FRESH_DAYS)


def open_orders(patient_ids, today):
    """-> {patient_id: {screening: [OpenOrder, ...]}}: the open todos of these
    charts that stand for a screening, oldest first."""
    from .models import ScreeningTodo, ToDo

    found = defaultdict(lambda: defaultdict(list))
    patient_ids = [int(p) for p in patient_ids]
    if not patient_ids:
        return found
    rows = list(ToDo.objects.filter(patient_id__in=patient_ids, accomplished=False)
                .order_by('id')
                .values_list('id', 'patient_id', 'todo', 'due_date', 'created_on', 'colon_cancer_id'))
    if not rows:
        return found
    links = dict(ScreeningTodo.objects.filter(todo_id__in=[r[0] for r in rows])
                 .values_list('todo_id', 'screening'))
    for todo_id, patient_id, title, due, created, colon_cancer_id in rows:
        screening, kind = classify(title, linked_screening=links.get(todo_id), colon_cancer_id=colon_cancer_id)
        if screening is None:
            continue
        due_on, created_on = rules._local_date(due), rules._local_date(created)
        found[patient_id][screening].append(OpenOrder(
            todo_id=todo_id, screening=screening, title=title or '', due_on=due_on, created_on=created_on,
            kind=kind, blocks=blocks(kind, created_on, due_on, today)))
    return found


# ---------------------------------------------------------------------------
# Is there a plan? (2026-12-15)
# ---------------------------------------------------------------------------

PLANNED, NO_PLAN, NOT_NEEDED = 'planned', 'none', 'not_needed'
ORDER_CYCLE = 'order|'     # a ScreeningTodo that is an order out, not a reminder
ORDER_NEAR_DAYS = 90       # an open todo dated within this stands for the order being placed
DIFFERS_DAYS = 31          # people date a todo to a month; less than this is the same plan


def plan_state(verdict, orders=(), report_requested=False):
    """Whether a screening that applies has its next action arranged: an open
    todo for it, an order out, a report asked for, or the patient's refusal
    (asked again in 12 months). Nothing is needed where the screening doesn't
    apply, was stopped, is done for good, waits for a fact, or starts at an
    age the patient hasn't reached."""
    if verdict.status in (rules.DOES_NOT_APPLY, rules.NOT_APPROPRIATE, rules.NEEDS_INFO):
        return NOT_NEEDED
    if verdict.status in (rules.ORDERED, rules.DECLINED) or report_requested:
        return PLANNED
    if any(order.blocks for order in orders):
        return PLANNED
    if verdict.status == rules.UP_TO_DATE and verdict.due_on is None:
        return NOT_NEEDED
    if verdict.status == rules.NOT_YET_DUE and verdict.basis in ('start', 'high_risk') and verdict.last is None:
        return NOT_NEEDED
    return NO_PLAN


def differing_order(verdict, orders, today):
    """The open todo whose date disagrees with the screening's, or None: its
    date was set by a person, so it is shown, never moved. More than a month
    apart; for a screening already due, more than a year ahead (arranging an
    overdue test for this spring is a plan, not a disagreement)."""
    if verdict.due_on is None or verdict.status in (rules.ORDERED, rules.DECLINED):
        return None
    dated = [o for o in orders if o.blocks and o.due_on is not None]
    if verdict.due_on <= today:
        agrees = [o for o in dated if o.due_on <= today + datetime.timedelta(days=OPEN_ORDER_FRESH_DAYS)]
    else:
        agrees = [o for o in dated if abs((o.due_on - verdict.due_on).days) <= DIFFERS_DAYS]
    if not dated or agrees:
        return None
    return dated[0]


# ---------------------------------------------------------------------------
# What the job would do
# ---------------------------------------------------------------------------

@dataclass
class Chart:
    patient_id: int
    birth_date: datetime.date | None
    sex: str
    problem_id: int | None
    physician_ids: tuple
    smoking: rules.Smoking
    plans: dict = field(default_factory=dict)      # screening -> ScreeningPlan
    events: dict = field(default_factory=dict)     # screening -> [ScreeningEvent]
    diabetes: list = field(default_factory=list)   # [screening_diabetes.DiabetesProblem], host first

    def status(self, key, today):
        return rules.status(key, today, birth_date=self.birth_date, sex=self.sex, smoking=self.smoking,
                            plan=self.plans.get(key), events=self.events.get(key, ()),
                            diabetes=screening_diabetes.since(self.diabetes))

    def host_problem_id(self, key):
        """The problem a screening's todo goes on: the diabetes problem for
        the eye exam, Fit and well for the rest."""
        if key == rules.DIABETIC_EYE:
            return self.diabetes[0].problem_id if self.diabetes else None
        return self.problem_id


def load_charts(patient_ids=None):
    """-> {patient_id: Chart} for active patients (all of them, or these)."""
    from .models import PatientController, Problem, ScreeningEvent, ScreeningPlan, UserProfile

    profiles = UserProfile.objects.filter(role='patient', user__is_active=True)
    if patient_ids is not None:
        profiles = profiles.filter(user_id__in=[int(p) for p in patient_ids])
    facts = {uid: (dob, sex) for uid, dob, sex in profiles.values_list('user_id', 'date_of_birth', 'sex')}
    ids = list(facts)
    if not ids:
        return {}

    problems = {}
    for patient_id, problem_id, active in (Problem.objects.filter(patient_id__in=ids, concept_id=FIT_AND_WELL)
                                           .order_by('id').values_list('patient_id', 'id', 'is_active')):
        held = problems.get(patient_id)
        if held is None or (active and not held[1]):
            problems[patient_id] = (problem_id, active)

    physicians = defaultdict(list)
    for patient_id, physician_id in (PatientController.objects
                                     .filter(patient_id__in=ids, physician__is_active=True)
                                     .order_by('physician_id').values_list('patient_id', 'physician_id')):
        if physician_id not in physicians[patient_id]:
            physicians[patient_id].append(physician_id)

    smoking = screening_check_in.smoking_histories(ids)
    diabetes = screening_diabetes.diabetes_problems(ids) if rules.diabetic_eye_enabled() else {}
    charts = {}
    for patient_id in ids:
        dob, sex = facts[patient_id]
        problem = problems.get(patient_id)
        charts[patient_id] = Chart(
            patient_id=patient_id, birth_date=_civil_dob(dob), sex=sex or '',
            problem_id=problem[0] if problem else None,
            physician_ids=tuple(physicians.get(patient_id, ())),
            smoking=smoking.get(patient_id) or rules.Smoking(),
            diabetes=diabetes.get(patient_id, []))
    for plan in ScreeningPlan.objects.filter(patient_id__in=ids):
        charts[plan.patient_id].plans[plan.screening] = plan
    for event in (ScreeningEvent.objects.filter(patient_id__in=ids)
                  .only('id', 'patient_id', 'screening', 'test_type', 'performed_on', 'result',
                        'result_detail', 'source', 'document_id', 'entered_at')):
        charts[event.patient_id].events.setdefault(event.screening, []).append(event)
    return charts


def made_cycles(patient_ids):
    """-> the (patient_id, screening, cycle) the job has already made a todo for."""
    from .models import ScreeningTodo

    return set(ScreeningTodo.objects.filter(patient_id__in=[int(p) for p in patient_ids])
               .values_list('patient_id', 'screening', 'cycle'))


def cycle_key(due_on, plan):
    ordered = plan.ordered_on.isoformat() if plan is not None and plan.ordered_on else ''
    return '%s|%s' % (due_on.isoformat(), ordered)


# What `decide` answers, besides 'make'.
NOT_DUE = 'not_due'
BEFORE_LAUNCH = 'before_launch'      # the 30-day window opened before launch: never automatic
OPEN_ORDER = 'open_order'
ALREADY_MADE = 'already_made'
NO_FIT_AND_WELL = 'no_fit_and_well'
MAKE = 'make'


def decide(verdict, plan, *, today, launched, orders, made, patient_id, has_problem):
    """-> (outcome, cycle) for one screening of one chart today."""
    if verdict.status not in ACTS or verdict.due_on is None:
        return NOT_DUE, None
    window = verdict.due_on - datetime.timedelta(days=WINDOW_DAYS)
    if window > today:
        return NOT_DUE, None
    if launched is None or window < launched:
        return BEFORE_LAUNCH, None
    if any(order.blocks for order in orders):
        return OPEN_ORDER, None
    cycle = cycle_key(verdict.due_on, plan)
    if (patient_id, verdict.screening, cycle) in made:
        return ALREADY_MADE, None
    if not has_problem:
        return NO_FIT_AND_WELL, None
    return MAKE, cycle


@dataclass
class Candidate:
    patient_id: int
    screening: str
    due_on: datetime.date
    cycle: str
    problem_id: int
    physician_ids: tuple
    status: str

    @property
    def title(self):
        return screening_orders.todo_title(self.screening)


@dataclass
class Review:
    today: datetime.date
    launched: datetime.date | None
    patients: int = 0
    candidates: list = field(default_factory=list)
    counts: dict = field(default_factory=lambda: defaultdict(int))
    # Overdue screenings the job will never act on, with no fresh open order:
    # (patient_id, screening, due_on, physician_ids).
    backlog: list = field(default_factory=list)


def review(today, launched, patient_ids=None, charts=None, orders=None, made=None):
    """What the job would make today, and why the rest wait."""
    charts = charts if charts is not None else load_charts(patient_ids)
    orders = orders if orders is not None else open_orders(list(charts), today)
    made = made if made is not None else made_cycles(list(charts))
    result = Review(today=today, launched=launched, patients=len(charts))
    for patient_id, chart in charts.items():
        chart_orders = orders.get(patient_id, {})
        for key in rules.enabled_screenings():
            if not rules.RULES[key].automatic_todo:
                continue        # prostate: offered on the page, never made here
            verdict = chart.status(key, today)
            if verdict.status == rules.DOES_NOT_APPLY and key == rules.DIABETIC_EYE:
                continue
            host = chart.host_problem_id(key)
            outcome, cycle = decide(verdict, chart.plans.get(key), today=today, launched=launch_for(key, launched),
                                    orders=chart_orders.get(key, ()), made=made, patient_id=patient_id,
                                    has_problem=host is not None)
            result.counts[outcome] += 1
            if outcome == MAKE:
                result.candidates.append(Candidate(
                    patient_id=patient_id, screening=key, due_on=verdict.due_on, cycle=cycle,
                    problem_id=host, physician_ids=chart.physician_ids, status=verdict.status))
            elif outcome == BEFORE_LAUNCH and verdict.status == rules.DUE:
                result.backlog.append((patient_id, key, verdict.due_on, chart.physician_ids))
    result.candidates.sort(key=lambda c: (c.due_on, c.patient_id, c.screening))
    result.backlog.sort(key=lambda b: (b[2], b[0], b[1]))
    return result


# ---------------------------------------------------------------------------
# Making them
# ---------------------------------------------------------------------------

def screening_label():
    """The shared "screening" todo label (`consolidate_labels`' row), made if
    it is missing, as the old colon job did."""
    from .models import Label

    label = Label.objects.filter(name__iexact=LABEL_NAME).order_by('-is_all', 'id').first()
    if label is None:
        label = Label.objects.create(name=LABEL_NAME, css_class=LABEL_CSS, is_all=True,
                                     snomed_category_code=LABEL_SNOMED)
    return label


def make_todo(candidate, label):
    """-> the new ToDo, or None when this cycle already has one (a run at the
    same time made it)."""
    from todo_app.operations import add_todo_activity

    from .models import ScreeningTodo, TaggedToDoOrder, ToDo, User

    title = candidate.title
    try:
        with transaction.atomic():
            link = ScreeningTodo.objects.create(patient_id=candidate.patient_id, screening=candidate.screening,
                                                cycle=candidate.cycle, due_on=candidate.due_on)
            todo = ToDo.objects.create(todo=title, patient_id=candidate.patient_id,
                                       problem_id=candidate.problem_id, due_date=_due_moment(candidate.due_on))
            todo.labels.add(label)
            link.todo = todo
            link.save(update_fields=['todo'])
            add_todo_activity(todo, None, 'Added todo: %s (made automatically, 30 days before the due date)' % title)
            for person in User.objects.filter(id__in=candidate.physician_ids).order_by('id'):
                TaggedToDoOrder.objects.create(todo=todo, user=person)
                add_todo_activity(todo, None, 'Tagged %s' % (person.get_full_name() or person.username))
    except IntegrityError:
        return None
    LOGGER.info(json.dumps({'event': 'screening_todo_made', 'patient_id': candidate.patient_id,
                            'screening': candidate.screening, 'todo_id': todo.id,
                            'due_on': candidate.due_on.isoformat(), 'tagged': len(candidate.physician_ids),
                            'serviceContext': {'service': 'smallbrain-api'}}))
    return todo


def _free_cycle(patient_id, screening, cycle):
    """A cycle key no row holds yet: a person may plan a cycle again after
    its first todo was checked off or deleted."""
    from .models import ScreeningTodo

    held = set(ScreeningTodo.objects.filter(patient_id=patient_id, screening=screening)
               .values_list('cycle', flat=True))
    key, n = cycle, 2
    while key in held:
        key, n = '%s|%d' % (cycle, n), n + 1
    return key


def add_planned(patient_id, screening, due_on, plan, problem_id, actor, title=None, cycle=None):
    """The screening's next todo, made because a person planned it: linked to
    the screening, dated its due date, labelled, tagged to no one. The caller
    has checked that no open todo stands for it already."""
    from todo_app.operations import add_todo_activity

    from .models import ScreeningTodo, ToDo

    title = title or screening_orders.todo_title(screening)
    with transaction.atomic():
        todo = ToDo.objects.create(todo=title, patient_id=patient_id, problem_id=problem_id,
                                   due_date=_due_moment(due_on))
        ScreeningTodo.objects.create(
            patient_id=patient_id, screening=screening, due_on=due_on, todo=todo,
            cycle=_free_cycle(patient_id, screening, cycle or cycle_key(due_on, plan)))
        todo.labels.add(screening_label())
        add_todo_activity(todo, actor, 'Added todo: %s' % title)
    return todo


def order_due(today):
    """An order's date: the 1st of next month, as the ghost rows fill in."""
    return (today.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)


def place_order(patient_id, screening, title, plan, problem_id, actor, today):
    """The todo for an order placed today (2026-12-15, Mark as Ordered).
    -> (todo id, what was done: 'made', 'brought_forward' or 'already').

    One open todo per screening: a reminder the screening made, whose date
    nobody changed, becomes the order (its new name and date are on its
    Activity list). A todo a person made or dated for the next three months
    already is the order and is left alone; one they dated further off is
    left alone too, and the order gets its own."""
    from todo_app.operations import add_todo_activity

    from .models import ScreeningTodo

    due, near = order_due(today), today + datetime.timedelta(days=ORDER_NEAR_DAYS)
    cycle = ORDER_CYCLE + today.isoformat()
    with transaction.atomic():
        links = {link.todo_id: link for link in ScreeningTodo.objects.select_for_update().filter(
            patient_id=patient_id, screening=screening, todo__isnull=False, todo__accomplished=False)
            .select_related('todo')}
        held = [o for o in open_orders([patient_id], today)[int(patient_id)][screening] if o.blocks]
        for order in held:
            link = links.get(order.todo_id)
            if link is None or link.cycle.startswith(ORDER_CYCLE) or order.due_on != link.due_on:
                continue
            todo = link.todo
            if todo.todo != title:
                add_todo_activity(todo, actor, 'Todo name changed from "%s" to "%s"' % (todo.todo, title))
                todo.todo = title
            if order.due_on != due:
                todo.due_date = _due_moment(due)
                add_todo_activity(todo, actor, f'Changed due date to {due:%b} {due.day}, {due.year}')
            todo.save(update_fields=['todo', 'due_date'])
            link.due_on, link.cycle = due, _free_cycle(patient_id, screening, cycle)
            link.save(update_fields=['due_on', 'cycle'])
            return todo.id, 'brought_forward'
        for order in held:
            if order.due_on is None or order.due_on <= near:
                return order.todo_id, 'already'
        todo = add_planned(patient_id, screening, due, plan, problem_id, actor, title=title, cycle=cycle)
        return todo.id, 'made'


def follow(patient_id, screening, due_on, plan, actor, today, why=''):
    """Move the screening's open todos to its new due date, where their date
    is still the one the screening gave them. A due date already past moves a
    future todo to today, and leaves one that is already due alone. -> the
    ids moved."""
    from todo_app.operations import add_todo_activity

    from .models import ScreeningTodo

    if due_on is None:
        return []
    past, due_on = due_on < today, max(due_on, today)
    moved = []
    with transaction.atomic():
        links = (ScreeningTodo.objects.select_for_update()
                 .filter(patient_id=patient_id, screening=screening, todo__isnull=False, todo__accomplished=False)
                 .exclude(cycle__startswith=ORDER_CYCLE).select_related('todo').order_by('id'))
        for link in links:
            todo = link.todo
            if past and link.due_on <= today:
                continue
            if link.due_on == due_on or rules._local_date(todo.due_date) != link.due_on:
                continue
            todo.due_date = _due_moment(due_on)
            todo.save(update_fields=['due_date'])
            link.due_on = due_on
            link.cycle = _free_cycle(patient_id, screening, cycle_key(due_on, plan))
            link.save(update_fields=['due_on', 'cycle'])
            # The wording the todo endpoint writes; the suggestion statistics read it.
            add_todo_activity(todo, actor, f'Changed due date to {due_on:%b} {due_on.day}, {due_on.year}')
            if why:
                add_todo_activity(todo, actor, 'Moved with the screening: %s' % why)
            moved.append(todo.id)
    return moved


def coming_due_untagged(today):
    """-> [(todo, patient_id)]: planned todos now within 30 days of their date
    (or past it) that were never tagged to anyone."""
    from .models import ScreeningTodo, TodoActivity

    by = _due_moment(today + datetime.timedelta(days=WINDOW_DAYS + 1))
    links = list(ScreeningTodo.objects.filter(todo__isnull=False, todo__accomplished=False, todo__due_date__lt=by,
                                              patient__is_active=True)
                 .exclude(cycle__startswith=ORDER_CYCLE).select_related('todo').order_by('id'))
    tagged = set(TodoActivity.objects.filter(todo_id__in=[link.todo_id for link in links],
                                             activity__startswith='Tagged ').values_list('todo_id', flat=True))
    return [(link.todo, link.patient_id) for link in links
            if link.todo_id not in tagged and not link.todo.taggedtodoorder_set.exists()]


def tag_coming_due(today, apply=False):
    """Tag each chart's physicians on the planned todos coming due. -> count."""
    from todo_app.operations import add_todo_activity

    from .models import PatientController, TaggedToDoOrder

    count = 0
    for todo, patient_id in coming_due_untagged(today):
        people = [row.physician for row in PatientController.objects
                  .filter(patient_id=patient_id, physician__is_active=True)
                  .select_related('physician').order_by('physician_id')]
        if not people:
            continue
        count += 1
        if not apply:
            continue
        with transaction.atomic():
            for person in {p.id: p for p in people}.values():
                TaggedToDoOrder.objects.create(todo=todo, user=person)
                add_todo_activity(todo, None, 'Tagged %s' % (person.get_full_name() or person.username))
    return count


def run(*, today=None, launched=None, apply=False, limit=DEFAULT_MAX, patient_ids=None):
    """One night's work. -> a summary dict (ids and counts only)."""
    today = today or timezone.localdate()
    found = review(today, launched, patient_ids=patient_ids)
    chosen, waiting = found.candidates[:limit], found.candidates[limit:]
    made, raced = [], 0
    if apply:
        label = screening_label()
        for candidate in chosen:
            todo = make_todo(candidate, label)
            if todo is None:
                raced += 1
            else:
                made.append((candidate, todo))
    planned = tag_coming_due(today, apply=apply) if patient_ids is None else 0
    by_screening = defaultdict(int)
    for candidate in chosen:
        by_screening[candidate.screening] += 1
    return {
        'event': 'screening_todos',
        'apply': apply,
        'today': today.isoformat(),
        'launched_on': launched.isoformat() if launched else None,
        'patients': found.patients,
        'made' if apply else 'would_make': len(made) if apply else len(chosen),
        'planned_tagged' if apply else 'planned_would_tag': planned,
        'waiting_for_cap': len(waiting),
        'already_made_by_another_run': raced,
        'untagged': sum(1 for c in chosen if not c.physician_ids),
        'by_screening': dict(sorted(by_screening.items())),
        'skipped': {k: found.counts[k] for k in (BEFORE_LAUNCH, OPEN_ORDER, ALREADY_MADE, NO_FIT_AND_WELL)},
        'backlog_overdue': len(found.backlog),
        'todo_ids': [todo.id for _, todo in made],
    }


# ---------------------------------------------------------------------------
# The dry run's forecast
# ---------------------------------------------------------------------------

def forecast(today, launched, days, patient_ids=None):
    """-> [(day, {screening: n})] for the next `days` days: how many todos
    each night would make, if nothing else changed on the charts (a todo made
    on one night stays open for the rest). The plan's dry run before launch."""
    charts = load_charts(patient_ids)
    orders = open_orders(list(charts), today)
    made = made_cycles(list(charts))
    last = today + datetime.timedelta(days=days - 1)
    # Only screenings whose window can open by the last day, or an order that
    # can lapse, need a day-by-day look.
    watch = []
    for patient_id, chart in charts.items():
        for key in rules.enabled_screenings():
            if not rules.RULES[key].automatic_todo:
                continue
            verdict = chart.status(key, today)
            if verdict.status == rules.ORDERED or (
                    verdict.due_on is not None
                    and verdict.due_on - datetime.timedelta(days=WINDOW_DAYS) <= last):
                watch.append((patient_id, key))
    blocked = {(p, k) for p, by_key in orders.items() for k, items in by_key.items() if any(o.blocks for o in items)}
    days_out = []
    for offset in range(days):
        day = today + datetime.timedelta(days=offset)
        counts = defaultdict(int)
        for patient_id, key in watch:
            chart = charts[patient_id]
            verdict = chart.status(key, day)
            outcome, cycle = decide(verdict, chart.plans.get(key), today=day, launched=launch_for(key, launched),
                                    orders=[_BLOCK] if (patient_id, key) in blocked else (),
                                    made=made, patient_id=patient_id,
                                    has_problem=chart.host_problem_id(key) is not None)
            if outcome == MAKE:
                counts[key] += 1
                made.add((patient_id, key, cycle))
                blocked.add((patient_id, key))
        days_out.append((day, dict(counts)))
    return days_out


_BLOCK = OpenOrder(todo_id=0, screening='', title='', due_on=None, created_on=None, kind=AUTOMATIC, blocks=True)
