"""Usual vitals: pin to a problem the vitals a physician habitually pins to it.

This restores, in a new shape, a legacy nightly job —
`emr.cron.physician_adds_the_same_data_to_the_same_problem_concept_id_more_than_3_times`
— that stopped on 2026-03-04 when the VM scheduling it was retired. Cloud
Scheduler was never enabled on smallbrain-prod, so nothing replaced it. On
2026-10-01, 6,609 of the 7,273 pins in prod (91%) were that job's output,
authored by the admin account it ran as; the evidence it learned from was 540
pins made by hand, all by one physician. Only three pins had been made since
it stopped.

Owner decisions, 2026-10-01 — change these deliberately, not by drift:

* **A vital belongs with a problem when a PHYSICIAN has pinned it there on at
  least three charts** — a vital with that LOINC code, to a problem with that
  SNOMED concept, on three distinct patients. The legacy threshold, counted
  per chart instead of per pin. Pins written here have no author, so they can
  never vote for themselves.
* **Applied when it matters, not on a schedule**: when a problem is created,
  when its concept changes, and — for every chart already carrying the
  problem — at the moment a physician's pin makes a pairing qualify. The
  `apply_usual_vital_pins` command covers the months nothing ran.
* **A chart with no record for the vital gets one only when most charts with
  that problem track it** (at least half; diabetes -> A1C and glucose sit near
  92%). Otherwise that vital is skipped. Records are only created for ACTIVE
  problems — an empty A1C tile on a chart whose diabetes was resolved years
  ago is noise. A legacy record of the vital that never got a code (matched
  by a name the coded records use) IS the chart's record: it gets the code
  and the pin, never a twin beside it.
* **Never automatically: INR** (owner: "don't include the INR automatically" —
  only warfarin patients have one, and the legacy web attached an INR-clinic
  record to an INR pin) **and PHQ-2** (retired from the product 2026-06-14).
  Both can still be pinned by hand.
* **A pin someone removed stays removed** (`ObservationPinOptOut`).
* **No attestation.** Nothing here touches `Problem.authenticated`: nobody
  vouched for anything. A pin a physician makes by hand still authenticates,
  through `mobile_observation_pin`.
* **A diagnosis with no usual vitals of its own borrows the broader one's**
  (2026-12-15, when the app began offering the whole SNOMED problem set):
  "Diabetes mellitus type 2 with polyneuropathy" gets what "Diabetes mellitus
  type 2" gets, found through `emr.snomed_hierarchy.nearest_broader`. The share
  that decides whether a missing record is created is measured on the
  broader diagnosis's charts, whose habit it is. A diagnosis with any
  qualifying vital of its own never borrows.

Two legacy bugs are deliberately not reproduced. The job treated an EMPTY
concept id as a concept, so the owner's pins on free-text problems taught it
to pin weight to every free-text problem; those problems were later re-coded,
which is why prod carries weight pinned to dysuria, tick bites and rib
fractures (325+ such pins). And it `.get()`-ed each patient's problem and
observation, so one duplicate raised MultipleObjectsReturned and ended the
whole run.

Never removes a pin, and never changes one it did not create.
"""
import re
from collections import Counter
from dataclasses import dataclass, field

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Q

from emr.models import (
    Observation, ObservationComponent, ObservationPinOptOut,
    ObservationPinToProblem, ObservationUnit, Problem,
)

QUALIFYING_CHART_COUNT = 3
CREATE_RECORD_MIN_SHARE = 0.5

# A pin on a very broad diagnosis ("Disease" has about 21,000 narrower ones
# within reach, "Pain" about 700) does not walk every narrower chart inside the
# pin's own request; `apply_usual_vital_pins` reaches them instead.
PROPAGATE_MAX_NARROWER = 2000

NEVER_AUTOMATIC_CODES = frozenset({
    '6301-6',   # INR
    '55757-9',  # PHQ-2
})


def _clean(value):
    return (value or '').strip()


def qualifying_codes_by_concept(concept_id=None, concept_ids=None):
    """{concept_id: [loinc, ...]} for every pairing a physician has pinned on
    at least `QUALIFYING_CHART_COUNT` distinct charts. Pass `concept_id` to
    ask about one concept, or `concept_ids` to ask about several. Empty
    concepts and codes never qualify."""
    pins = ObservationPinToProblem.objects.filter(author__profile__role='physician')
    if concept_id is not None:
        concept = _clean(concept_id)
        if not concept:
            return {}
        pins = pins.filter(problem__concept_id=concept)
    if concept_ids is not None:
        wanted = sorted({_clean(c) for c in concept_ids} - {''})
        if not wanted:
            return {}
        pins = pins.filter(problem__concept_id__in=wanted)
    rows = (
        pins.exclude(problem__concept_id__isnull=True).exclude(problem__concept_id='')
        .exclude(observation__code__isnull=True).exclude(observation__code='')
        .values('problem__concept_id', 'observation__code')
        .annotate(charts=Count('problem__patient', distinct=True))
        .filter(charts__gte=QUALIFYING_CHART_COUNT)
    )
    result = {}
    for row in rows:
        concept = _clean(row['problem__concept_id'])
        code = _clean(row['observation__code'])
        if concept and code and code not in NEVER_AUTOMATIC_CODES:
            result.setdefault(concept, set()).add(code)
    return {concept: sorted(codes) for concept, codes in result.items()}


def qualifying_codes(concept_id):
    return qualifying_codes_by_concept(concept_id).get(_clean(concept_id), [])


def source_concept(concept_id):
    """The concept whose usual vitals a problem coded `concept_id` gets: its
    own when any vital qualifies for it, else the nearest broader concept that
    has some (`emr.snomed_hierarchy.nearest_broader`). None when neither has."""
    concept = _clean(concept_id)
    if not concept:
        return None
    if qualifying_codes(concept):
        return concept
    from emr.snomed_hierarchy import nearest_broader

    def score(level):
        return {c: len(codes) for c, codes in qualifying_codes_by_concept(concept_ids=level).items()}

    return nearest_broader(concept, score)


def _concept_label(concept_id):
    """A broader diagnosis's name as a chart names it, without the SNOMED tag:
    for the activity row that says where a borrowed vital came from."""
    name = (
        Problem.objects.filter(concept_id=concept_id)
        .exclude(problem_name__isnull=True).exclude(problem_name='')
        .order_by('id').values_list('problem_name', flat=True).first()
    )
    if not name:
        return 'a broader diagnosis'
    return re.sub(r'\s*\([^()]*\)\s*$', '', name).strip() or name


@dataclass(frozen=True)
class _Template:
    """What a new record for a vital looks like, taken from the practice's own
    records so it matches what every other chart shows."""
    name: str
    color: str
    graph: str
    unit: str
    components: tuple  # ((name, code), ...)


@dataclass
class _Cache:
    """Per-run memo. A pairing can be applied to hundreds of charts in one
    request or one backfill; the share and the template don't change between
    them.

    `planned` exists for dry runs only: {(patient_id, code): name} for the
    records a dry run would have created, so the same chart's next problem is
    counted as pinning that record rather than creating a second. Without it
    the 2026-10-01 dry run reported 150 new records where 118 would be made.
    """
    shares: dict = field(default_factory=dict)
    templates: dict = field(default_factory=dict)
    names: dict = field(default_factory=dict)
    planned: dict = field(default_factory=dict)


def tracked_share(concept_id, code, cache=None):
    """Share of the charts carrying this problem that have any record of the
    vital — the measure deciding whether a missing record is created. It
    counts records, not pins, so it does not lean on the legacy job's output."""
    key = (concept_id, code)
    if cache is not None and key in cache.shares:
        return cache.shares[key]
    patients = Problem.objects.filter(concept_id=concept_id).values('patient_id')
    total = patients.distinct().count()
    share = 0.0
    if total:
        tracked = (
            Observation.objects.filter(code=code, subject_id__in=patients)
            .values('subject_id').distinct().count()
        )
        share = tracked / total
    if cache is not None:
        cache.shares[key] = share
    return share


def _template(code, cache=None):
    if cache is not None and code in cache.templates:
        return cache.templates[code]
    template = None
    rows = list(
        Observation.objects.filter(code=code, observation_components__isnull=False)
        .exclude(name__isnull=True).exclude(name='')
        .values_list('id', 'name').distinct()
    )
    if rows:
        counts = Counter(name for _, name in rows)
        # Most common name; alphabetical among ties so the choice is stable.
        name = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
        model = Observation.objects.get(id=min(oid for oid, n in rows if n == name))
        components, seen = [], set()
        for component in model.observation_components.order_by('id'):
            comp_code = _clean(component.component_code)
            # A legacy record can carry a duplicated pair; copy each side once.
            key = comp_code or _clean(component.name).lower()
            if key in seen:
                continue
            seen.add(key)
            components.append((component.name or name, comp_code))
        unit_row = model.observation_units.filter(is_used=True).first()
        template = _Template(
            name=name,
            color=model.color or '',
            graph=model.graph or 'Line',
            unit=_clean(unit_row.value_unit) if unit_row else '',
            components=tuple(components),
        )
    if cache is not None:
        cache.templates[code] = template
    return template


def _names_for(code, cache=None):
    """Every name the practice's coded records of this vital go by, lowercased:
    how a legacy record with no code is recognised as the same vital."""
    if cache is not None and code in cache.names:
        return cache.names[code]
    names = {
        _clean(name).lower()
        for name in (
            Observation.objects.filter(code=code)
            .exclude(name__isnull=True).exclude(name='')
            .values_list('name', flat=True).distinct()
        )
    }
    names.discard('')
    if cache is not None:
        cache.names[code] = names
    return names


def _codeless_record(patient_id, code, cache=None):
    """The chart's record of this vital that never got a code, matched by a name
    the vital's coded records use. Minting a coded record beside it would give
    the chart two tiles of one vital — the 2026-10-01 dry run found one chart
    with an uncoded "Glucose" that the backfill would have duplicated.
    `mobile_create_observation` resolves the same shape the same way: it heals
    the code onto the legacy row."""
    names = _names_for(code, cache)
    if not names:
        return None
    candidates = (
        Observation.objects.filter(subject_id=patient_id)
        .filter(Q(code__isnull=True) | Q(code=''))
        .order_by('id')
    )
    return next((obs for obs in candidates if _clean(obs.name).lower() in names), None)


def _create_record(patient_id, code, template):
    observation = Observation.objects.create(
        subject_id=patient_id,
        name=template.name,
        code=code,
        color=template.color or None,
        graph=template.graph,
    )
    for name, comp_code in template.components:
        ObservationComponent.objects.create(
            observation=observation, name=name, component_code=comp_code or None,
        )
    if template.unit:
        ObservationUnit.objects.create(observation=observation, value_unit=template.unit, is_used=True)
    return observation


@dataclass
class Outcome:
    pinned: list = field(default_factory=list)     # names of the vitals pinned
    created: list = field(default_factory=list)    # names of records created to pin
    coded: list = field(default_factory=list)      # names of uncoded legacy records given the code
    opted_out: list = field(default_factory=list)  # codes someone had unpinned here
    untracked: list = field(default_factory=list)  # codes with no record, too uncommon to create
    based_on: str = ''                              # the broader concept borrowed from, if any


def apply_usual_vitals(problem, *, codes=None, dry_run=False, cache=None, also_opted_out=(),
                       source=None):
    """Pin `problem`'s usual vitals that it doesn't already have.

    Idempotent: a vital the problem already has pinned — through any of the
    chart's records with that code — is left alone. `codes` restricts the
    run to those codes (still minus the never-automatic ones); by default
    every code qualifying for the problem's concept is considered.
    `also_opted_out` adds opt-outs not yet stored, so a dry run can see the
    ones the backfill would record first.

    With no `codes`, a problem whose concept has no qualifying vital of its
    own gets the nearest broader concept's (`source_concept`). `source` names
    the concept whose habit `codes` came from, when it isn't the problem's
    own: the share deciding whether a missing record is created is measured
    on that concept's charts.

    Writes one activity row on the problem naming what it pinned, which also
    signals the change to every Mac through the patient stamp.
    """
    outcome = Outcome()
    concept = _clean(problem.concept_id)
    if not concept or problem.patient_id is None:
        return outcome
    if codes is None:
        source = source_concept(concept)
        if source is None:
            return outcome
        wanted = qualifying_codes(source)
    else:
        source = _clean(source) or concept
        wanted = codes
    if source != concept:
        outcome.based_on = source
    wanted = [code for code in wanted if code and code not in NEVER_AUTOMATIC_CODES]
    if not wanted:
        return outcome

    with transaction.atomic():
        if not dry_run:
            # The patient row is the same resolve-or-create mutex
            # `mobile_create_observation` takes, so a record created here and
            # one the app creates for the same vital can't both be minted.
            list(User.objects.select_for_update().filter(id=problem.patient_id).values_list('id'))
        opted_out = set(also_opted_out) | set(
            ObservationPinOptOut.objects.filter(problem=problem, code__in=wanted)
            .values_list('code', flat=True)
        )
        for code in wanted:
            if code in opted_out:
                outcome.opted_out.append(code)
                continue
            if ObservationPinToProblem.objects.filter(problem=problem, observation__code=code).exists():
                continue
            observation = (
                Observation.objects.filter(subject_id=problem.patient_id, code=code)
                .order_by('id').first()
            )
            if observation is None:
                legacy = _codeless_record(problem.patient_id, code, cache)
                if legacy is not None:
                    if ObservationPinToProblem.objects.filter(problem=problem, observation=legacy).exists():
                        continue  # already pinned, through the record that had no code
                    if not dry_run:
                        legacy.code = code
                        legacy.save(update_fields=['code'])
                    outcome.coded.append(legacy.name or code)
                    observation = legacy

            planned_key = (problem.patient_id, code)
            if observation is not None:
                name = observation.name or code
            elif dry_run and cache is not None and planned_key in cache.planned:
                # This dry run already "created" it for another of the chart's
                # problems; the real run would find that record and pin it.
                name = cache.planned[planned_key]
            else:
                template = None
                if problem.is_active and tracked_share(source, code, cache) >= CREATE_RECORD_MIN_SHARE:
                    template = _template(code, cache)
                if template is None:
                    outcome.untracked.append(code)
                    continue
                if dry_run:
                    if cache is not None:
                        cache.planned[planned_key] = template.name
                else:
                    observation = _create_record(problem.patient_id, code, template)
                outcome.created.append(template.name)
                name = template.name
            if not dry_run:
                ObservationPinToProblem.objects.create(observation=observation, problem=problem, author=None)
            outcome.pinned.append(name)

        if outcome.pinned and not dry_run:
            from problems_app.operations import add_problem_activity
            where = 'this problem' if source == concept else _concept_label(source)
            add_problem_activity(
                problem, None,
                f"Automatically pinned {', '.join(outcome.pinned)} (usually tracked with {where})",
            )
    return outcome


def propagate_if_newly_qualified(pin):
    """After a physician pins a vital by hand: if that pin is the one that made
    the pairing qualify, give every other chart carrying the problem the vital
    now. Returns how many charts gained a pin.

    Fires on exactly `QUALIFYING_CHART_COUNT` charts, i.e. at the crossing.
    Pairings that qualified before this code existed are the backfill's job.
    """
    problem, observation = pin.problem, pin.observation
    if problem is None or observation is None:
        return 0
    concept, code = _clean(problem.concept_id), _clean(observation.code)
    if not concept or not code or code in NEVER_AUTOMATIC_CODES:
        return 0
    charts = (
        ObservationPinToProblem.objects
        .filter(author__profile__role='physician', problem__concept_id=concept, observation__code=code)
        .values('problem__patient').distinct().count()
    )
    if charts != QUALIFYING_CHART_COUNT:
        return 0
    cache = _Cache()
    gained = 0
    for other in Problem.objects.filter(concept_id=concept).exclude(id=problem.id).order_by('id').iterator():
        if apply_usual_vitals(other, codes=[code], cache=cache).pinned:
            gained += 1
    # Narrower diagnoses that borrow this one's vitals (2026-12-15): only those
    # with no qualifying vital of their own, and nothing nearer to borrow from.
    from emr.snomed_hierarchy import descendants_within

    narrower = descendants_within(concept)
    if len(narrower) > PROPAGATE_MAX_NARROWER:
        return gained
    if narrower:
        borrows = {}
        for other in Problem.objects.filter(concept_id__in=sorted(narrower)).order_by('id').iterator():
            other_concept = _clean(other.concept_id)
            if other_concept not in borrows:
                borrows[other_concept] = source_concept(other_concept) == concept
            if borrows[other_concept] and apply_usual_vitals(
                    other, codes=[code], cache=cache, source=concept).pinned:
                gained += 1
    return gained


def record_opt_out(problem, observation, user):
    """Someone unpinned this vital from this problem: don't put it back."""
    code = _clean(getattr(observation, 'code', None))
    if problem is None or not code:
        return
    ObservationPinOptOut.objects.get_or_create(problem=problem, code=code, defaults={'author': user})


def clear_opt_out(problem, observation):
    """Someone pinned this vital to this problem by hand: the earlier opt-out no
    longer describes what they want."""
    code = _clean(getattr(observation, 'code', None))
    if problem is None or not code:
        return
    ObservationPinOptOut.objects.filter(problem=problem, code=code).delete()
