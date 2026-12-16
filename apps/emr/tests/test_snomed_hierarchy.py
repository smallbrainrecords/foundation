"""A specific diagnosis borrows the broader one's habits (2026-12-15).

The app offers the whole SNOMED problem set from 2026-12-15 on. Suggested todos
and usual vitals learn per exact diagnosis, so a diagnosis with no history of
its own borrows the nearest broader diagnosis's (`emr.snomed_hierarchy`).
"""
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from emr import snomed_hierarchy as tree
from emr import todo_suggestions as rule
from emr.models import (
    ObservationPinToProblem, Problem, ProblemActivity, TodoSuggestionStat, UserProfile,
)
from emr.tests.test_usual_vitals import A1C, DM2, HTN, WEIGHT, UsualVitalsTestBase
from emr.usual_vitals import apply_usual_vitals, propagate_if_newly_qualified, source_concept

DM = '73211009'               # Diabetes mellitus: DM2's parent in the real release
DM2_NEURO = '9990001'         # made up: a narrower diagnosis under DM2
DM2_NEURO_POLY = '9990002'    # made up: under DM2_NEURO
DM2_DEEP = '9990003'          # made up: under DM2_NEURO_POLY, three steps from DM2
DM2_DEEPER = '9990004'        # made up: four steps from DM2
SIBLING = '9990005'           # made up: under both DM2 and HTN

LINKS = [
    (DM2, DM),
    (DM2_NEURO, DM2),
    (DM2_NEURO_POLY, DM2_NEURO),
    (DM2_DEEP, DM2_NEURO_POLY),
    (DM2_DEEPER, DM2_DEEP),
    (SIBLING, DM2),
    (SIBLING, HTN),
]


class LinksMixin:
    def setUp(self):
        super().setUp()
        tree.use_links(LINKS)
        self.addCleanup(tree.use_links, None)


class HierarchyTests(LinksMixin, SimpleTestCase):

    def test_parents_and_children(self):
        self.assertEqual(tree.parents(DM2_NEURO), [DM2])
        self.assertEqual(sorted(tree.parents(SIBLING)), sorted([DM2, HTN]))
        self.assertEqual(sorted(tree.children(DM2)), sorted([DM2_NEURO, SIBLING]))
        self.assertEqual(tree.parents('not a code'), [])

    def test_ancestors_come_level_by_level(self):
        self.assertEqual(tree.ancestors_by_distance(DM2_NEURO_POLY), [[DM2_NEURO], [DM2], [DM]])
        self.assertEqual(tree.ancestors_by_distance(DM2_NEURO_POLY, max_depth=2), [[DM2_NEURO], [DM2]])

    def test_descendants_within_the_depth(self):
        self.assertEqual(tree.descendants_within(DM2),
                         {DM2_NEURO, DM2_NEURO_POLY, DM2_DEEP, SIBLING})
        self.assertNotIn(DM2_DEEPER, tree.descendants_within(DM2))

    def test_the_nearest_level_with_anything_wins(self):
        def score(level):
            return {c: 1 for c in level if c in (DM2, DM)}
        self.assertEqual(tree.nearest_broader(DM2_NEURO_POLY, score), DM2)

    def test_within_a_level_the_heaviest_wins(self):
        def score(level):
            return {DM2: 3, HTN: 7}
        self.assertEqual(tree.nearest_broader(SIBLING, score), HTN)

    def test_nothing_beyond_the_depth(self):
        def score(level):
            return {c: 1 for c in level if c == DM2}
        self.assertIsNone(tree.nearest_broader(DM2_DEEPER, score))
        self.assertEqual(tree.nearest_broader(DM2_DEEP, score), DM2)


class ReleaseFileTests(SimpleTestCase):
    """The file the server ships, written by scripts/build_snomed_hierarchy.py."""

    def setUp(self):
        tree.use_links(None)
        self.addCleanup(tree.use_links, None)

    def test_the_file_ships_and_reads(self):
        self.assertIn(DM, tree.parents(DM2))
        # "Pain of joint of knee" falls under "Pain of knee region".
        self.assertIn('1003722009', tree.parents('1003721002'))


class SuggestionFallbackTests(LinksMixin, TestCase):

    def setUp(self):
        super().setUp()
        self.physician = self.user('doc', 'physician')
        self.colleague = self.user('colleague', 'physician')
        self.patient = self.user('pt', 'patient')

    def user(self, name, role):
        user = User.objects.create_user(username=name)
        UserProfile.objects.create(user=user, role=role)
        return user

    def problem(self, concept, name='Problem'):
        return Problem.objects.create(patient=self.patient, problem_name=name, concept_id=concept)

    def stat(self, title, concept, orders=30, opens=100, physician=None):
        return TodoSuggestionStat.objects.create(
            physician_user_id=(physician or self.physician).id, problem_key='c:' + concept,
            title_key=rule.normalize_title(title), title=title,
            n_orders=orders, n_opens=opens, n_patients=9, built_on=timezone.now())

    def test_a_narrower_diagnosis_gets_the_broader_ones_titles(self):
        self.stat('A1C', DM2, 60)
        self.stat('microalbumin', DM2, 20)
        key, rows, based_on = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_NEURO))
        self.assertEqual(key, 'c:' + DM2_NEURO)
        self.assertEqual(based_on, 'c:' + DM2)
        self.assertEqual([row.title for row in rows], ['A1C', 'microalbumin'])

    def test_its_own_titles_are_never_replaced(self):
        self.stat('A1C', DM2, 60)
        self.stat('monofilament', DM2_NEURO, 10)
        key, rows, based_on = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_NEURO))
        self.assertIsNone(based_on)
        self.assertEqual([row.title for row in rows], ['monofilament'])

    def test_the_nearest_broader_diagnosis_wins(self):
        self.stat('A1C', DM2, 60)
        self.stat('monofilament', DM2_NEURO, 10)
        _, rows, based_on = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_NEURO_POLY))
        self.assertEqual(based_on, 'c:' + DM2_NEURO)
        self.assertEqual([row.title for row in rows], ['monofilament'])

    def test_two_steps_up_when_the_first_has_nothing(self):
        self.stat('A1C', DM2, 60)
        _, rows, based_on = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_NEURO_POLY))
        self.assertEqual(based_on, 'c:' + DM2)

    def test_only_the_callers_own_habits(self):
        self.stat('A1C', DM2, 60, physician=self.colleague)
        _, rows, based_on = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_NEURO))
        self.assertEqual((rows, based_on), ([], None))

    def test_a_free_text_problem_borrows_nothing(self):
        self.stat('A1C', DM2, 60)
        problem = Problem.objects.create(patient=self.patient, problem_name='sugar trouble', concept_id='')
        _, rows, based_on = rule.suggestions_with_fallback(self.physician.id, problem)
        self.assertEqual((rows, based_on), ([], None))

    def test_not_beyond_three_steps(self):
        self.stat('A1C', DM2, 60)
        _, rows, _ = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_DEEP))
        self.assertEqual([row.title for row in rows], ['A1C'])
        _, rows, based_on = rule.suggestions_with_fallback(self.physician.id, self.problem(DM2_DEEPER))
        self.assertEqual((rows, based_on), ([], None))


class UsualVitalsFallbackTests(LinksMixin, UsualVitalsTestBase):

    def diabetes_qualifies_for_a1c(self):
        self.seed_pairing(DM2, A1C, 'A1C')
        Problem.objects.filter(concept_id=DM2).update(problem_name='Diabetes mellitus type 2 (disorder)')

    def test_a_narrower_diagnosis_gets_the_broader_ones_vitals(self):
        self.diabetes_qualifies_for_a1c()
        patient = self.patient()
        self.record(patient, A1C, 'A1C')
        problem = self.problem(patient, DM2_NEURO)
        outcome = apply_usual_vitals(problem)
        self.assertEqual(outcome.based_on, DM2)
        self.assertEqual(self.pinned_codes(problem), {A1C})
        activity = ProblemActivity.objects.filter(problem=problem).latest('id').activity
        self.assertIn('usually tracked with Diabetes mellitus type 2', activity)
        self.assertNotIn('(disorder)', activity)

    def test_a_missing_record_is_decided_by_the_broader_diagnosis_charts(self):
        # Every chart with diabetes tracks A1C, so this chart gets one made;
        # measured on the narrower diagnosis's own charts (just this one, no
        # A1C) it would not.
        self.diabetes_qualifies_for_a1c()
        patient = self.patient()
        problem = self.problem(patient, DM2_NEURO)
        outcome = apply_usual_vitals(problem)
        self.assertEqual(outcome.created, ['A1C'])
        self.assertEqual(self.pinned_codes(problem), {A1C})

    def test_a_diagnosis_with_its_own_vitals_never_borrows(self):
        self.diabetes_qualifies_for_a1c()
        self.seed_pairing(DM2_NEURO, WEIGHT, 'Weight')
        patient = self.patient()
        self.record(patient, A1C, 'A1C')
        self.record(patient, WEIGHT, 'Weight')
        problem = self.problem(patient, DM2_NEURO)
        outcome = apply_usual_vitals(problem)
        self.assertEqual(outcome.based_on, '')
        self.assertEqual(self.pinned_codes(problem), {WEIGHT})

    def test_source_concept(self):
        self.diabetes_qualifies_for_a1c()
        self.assertEqual(source_concept(DM2), DM2)
        self.assertEqual(source_concept(DM2_NEURO_POLY), DM2)
        self.assertIsNone(source_concept(HTN))
        self.assertIsNone(source_concept(''))

    def test_the_pin_that_makes_the_broader_pairing_qualify_reaches_narrower_charts(self):
        patient = self.patient()
        self.record(patient, A1C, 'A1C')
        narrow = self.problem(patient, DM2_NEURO)
        self.seed_pairing(DM2, A1C, 'A1C', charts=2)
        third = self.patient()
        pin = self.pin(self.record(third, A1C, 'A1C'), self.problem(third, DM2), self.physician)
        propagate_if_newly_qualified(pin)
        self.assertEqual(self.pinned_codes(narrow), {A1C})

    def test_a_very_broad_diagnosis_leaves_narrower_charts_to_the_catch_up(self):
        patient = self.patient()
        self.record(patient, A1C, 'A1C')
        narrow = self.problem(patient, DM2_NEURO)
        self.seed_pairing(DM2, A1C, 'A1C', charts=2)
        third = self.patient()
        pin = self.pin(self.record(third, A1C, 'A1C'), self.problem(third, DM2), self.physician)
        with mock.patch('emr.usual_vitals.PROPAGATE_MAX_NARROWER', 0):
            propagate_if_newly_qualified(pin)
        self.assertNotIn(A1C, self.pinned_codes(narrow))

    def test_propagation_skips_narrower_diagnoses_with_their_own_vitals(self):
        self.seed_pairing(DM2_NEURO, WEIGHT, 'Weight')
        patient = self.patient()
        self.record(patient, A1C, 'A1C')
        narrow = self.problem(patient, DM2_NEURO)
        self.seed_pairing(DM2, A1C, 'A1C', charts=2)
        third = self.patient()
        pin = self.pin(self.record(third, A1C, 'A1C'), self.problem(third, DM2), self.physician)
        propagate_if_newly_qualified(pin)
        self.assertNotIn(A1C, self.pinned_codes(narrow))
        self.assertFalse(ObservationPinToProblem.objects.filter(problem=narrow, author__isnull=True,
                                                                observation__code=A1C).exists())
