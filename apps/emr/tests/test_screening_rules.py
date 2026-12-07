"""Rules version 1 and the status function (emr.screening), 2026-11-30.

Pure: plain values in, a status out. No database.
"""
import datetime
from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from emr import screening as s

TODAY = datetime.date(2026, 11, 30)


def years_ago(n, days=0):
    return s.add_years(TODAY, -n) - datetime.timedelta(days=days)


def born(age, days_after_birthday=10):
    """A birth date that makes the patient `age` today."""
    return s.add_years(TODAY, -age) - datetime.timedelta(days=days_after_birthday)


def ev(screening, test_type, performed_on, result='normal', source='staff', document_id=None, detail=''):
    return SimpleNamespace(screening=screening, test_type=test_type, performed_on=performed_on,
                           result=result, source=source, document_id=document_id, result_detail=detail,
                           entered_at=None, id=None)


def plan(**fields):
    base = dict(risk='normal', risk_set_at=None, next_due=None, next_due_set_at=None, declined_on=None,
                not_appropriate_at=None, not_appropriate_reason='', ordered_on=None)
    base.update(fields)
    return SimpleNamespace(**base)


def at(day):
    return datetime.datetime(day.year, day.month, day.day, 12, 0, tzinfo=datetime.timezone.utc)


class RuleTableTests(SimpleTestCase):

    def test_version_three_covers_the_six_screenings_the_eye_exam_and_prostate(self):
        self.assertEqual(s.RULE_VERSION, 3)
        self.assertEqual(set(s.SCREENINGS), {'colon', 'breast', 'cervix', 'lung', 'bone_density', 'aaa'})
        self.assertEqual(set(s.RULES), set(s.SCREENINGS) | {'diabetic_eye', 'prostate'})

    def test_every_rule_names_its_source_and_the_aafp(self):
        for key in s.SCREENINGS:
            rule = s.RULES[key]
            with self.subTest(key=key):
                self.assertIn('USPSTF', rule.source)
                self.assertTrue(rule.url.startswith('https://www.uspreventiveservicestaskforce.org/'))
                self.assertTrue(rule.aafp)
                self.assertTrue(rule.code.startswith('Z1'))

    def test_the_plan_s_intervals(self):
        colon = s.RULES['colon'].intervals
        self.assertEqual((colon['colonoscopy'], colon['fit'], colon['stool_dna'],
                          colon['ct_colonography'], colon['flexible_sigmoidoscopy']), (10, 1, 3, 5, 5))
        self.assertEqual(s.RULES['breast'].intervals, {'mammogram': 2})
        self.assertEqual(s.RULES['cervix'].intervals, {'cytology': 3, 'hpv': 5, 'cotest': 5})
        self.assertEqual(s.RULES['lung'].intervals, {'ldct': 1})
        self.assertEqual(s.RULES['aaa'].intervals, {'aaa_ultrasound': s.ONCE})
        ages = {k: (s.RULES[k].sex, s.RULES[k].min_age, s.RULES[k].max_age) for k in s.SCREENINGS}
        self.assertEqual(ages, {'colon': (None, 45, 75), 'breast': ('female', 40, 74),
                                'cervix': ('female', 21, 65), 'lung': (None, 50, 80),
                                'bone_density': ('female', 65, None), 'aaa': ('male', 65, 75)})
        self.assertEqual((s.RULES['lung'].min_pack_years, s.RULES['lung'].quit_within_years), (20, 15))

    def test_the_eye_exam_names_the_ada_and_measure_117(self):
        # No USPSTF statement exists for it, and no ICD-10 screening code:
        # its order carries the diabetes code (rules version 2, 2026-12-03).
        rule = s.RULES['diabetic_eye']
        self.assertIn('ADA', rule.source)
        self.assertIn('measure 117', rule.source)
        self.assertTrue(rule.aafp)
        self.assertEqual(rule.code, '')
        self.assertEqual((rule.sex, rule.min_age, rule.max_age), (None, 18, None))
        self.assertEqual(rule.intervals, {'eye_exam': 1, 'retinal_photo': 1})
        self.assertEqual((rule.normal_years, rule.abnormal_years), (2, 1))

    def test_the_aafp_difference_on_colon_is_written_down(self):
        self.assertIn('DIFFERS', s.RULES['colon'].aafp)
        self.assertIn('45 to 49', s.RULES['colon'].aafp)

    def test_every_test_type_belongs_to_one_screening_and_has_a_name(self):
        self.assertEqual(set(s.TEST_SCREENING), set(s.TEST_NAMES))
        self.assertEqual(s.TEST_SCREENING['mammogram'], 'breast')
        self.assertEqual(s.TEST_SCREENING['stool_test'], 'colon')

    def test_off_unless_switched_on(self):
        with override_settings():
            from django.conf import settings
            del settings.SCREENING_ENABLED
            self.assertFalse(s.enabled())
        with override_settings(SCREENING_ENABLED=True):
            self.assertTrue(s.enabled())

    def test_29_february_moves_to_28(self):
        self.assertEqual(s.add_years(datetime.date(2024, 2, 29), 1), datetime.date(2025, 2, 28))
        self.assertEqual(s.age_on(datetime.date(2000, 2, 29), datetime.date(2045, 2, 28)), 44)


class ColonTests(SimpleTestCase):

    def status(self, age=55, events=(), the_plan=None, **kw):
        return s.status('colon', TODAY, birth_date=born(age), events=events, plan=the_plan, **kw)

    def test_never_screened_is_due_from_45(self):
        got = self.status(50)
        self.assertEqual((got.status, got.basis, got.applies), ('due', 'start', True))
        self.assertEqual(got.due_on, s.add_years(born(50), 45))
        self.assertIn('no test on record from age 45', got.reason)

    def test_under_45_is_not_yet_due_until_the_birthday(self):
        got = self.status(40)
        self.assertEqual(got.status, 'not_yet_due')
        self.assertEqual(got.due_on, s.add_years(born(40), 45))

    def test_turning_45_within_30_days_is_coming_due(self):
        got = s.status('colon', TODAY, birth_date=s.add_years(TODAY + datetime.timedelta(days=12), -45))
        self.assertEqual(got.status, 'coming_due')

    def test_past_75_does_not_apply(self):
        got = self.status(76)
        self.assertEqual((got.status, got.applies), ('does_not_apply', False))
        self.assertEqual(got.reason, 'Ends at 75.')

    def test_no_birth_date_needs_info(self):
        got = s.status('colon', TODAY)
        self.assertEqual((got.status, got.missing, got.applies), ('needs_info', ('date of birth',), None))

    def test_a_normal_colonoscopy_covers_ten_years(self):
        got = self.status(events=[ev('colon', 'colonoscopy', years_ago(3))])
        self.assertEqual((got.status, got.basis), ('up_to_date', 'routine'))
        self.assertEqual(got.due_on, s.add_years(years_ago(3), 10))
        self.assertIn('colonoscopy', got.reason)
        self.assertIn('every 10 years', got.reason)

    def test_a_fit_covers_one_year(self):
        self.assertEqual(self.status(events=[ev('colon', 'fit', years_ago(2))]).status, 'due')
        got = self.status(events=[ev('colon', 'fit', TODAY - datetime.timedelta(days=350))])
        self.assertEqual(got.status, 'coming_due')

    def test_stool_dna_three_years_and_an_unstated_stool_test_one(self):
        self.assertEqual(self.status(events=[ev('colon', 'stool_dna', years_ago(2))]).status, 'up_to_date')
        self.assertEqual(self.status(events=[ev('colon', 'stool_test', years_ago(2))]).status, 'due')

    def test_a_test_of_unknown_type_counts_with_the_shortest_interval(self):
        self.assertEqual(self.status(events=[ev('colon', '', years_ago(2))]).status, 'due')
        self.assertEqual(s.interval_for('colon', ''), 1)

    def test_a_later_fit_never_shortens_a_colonoscopy(self):
        scope = ev('colon', 'colonoscopy', years_ago(5))
        got = self.status(events=[scope, ev('colon', 'fit', years_ago(2))])
        self.assertEqual(got.status, 'up_to_date')
        self.assertIs(got.covering, scope)
        self.assertEqual(got.due_on, s.add_years(years_ago(5), 10))

    def test_an_abnormal_last_result_waits_for_a_physician(self):
        got = self.status(events=[ev('colon', 'colonoscopy', years_ago(1), 'abnormal', detail='adenomatous polyps')])
        self.assertEqual((got.status, got.due_on), ('abnormal', None))
        self.assertIn('adenomatous polyps', got.reason)
        self.assertIn('physician or mid-level sets the next due date', got.reason)

    def test_a_physician_s_date_after_an_abnormal_result_holds(self):
        bad = ev('colon', 'colonoscopy', years_ago(1), 'abnormal')
        the_plan = plan(next_due=s.add_years(TODAY, 2), next_due_set_at=at(years_ago(1) + datetime.timedelta(days=5)))
        got = self.status(events=[bad], the_plan=the_plan)
        self.assertEqual((got.status, got.basis, got.due_on), ('up_to_date', 'physician', s.add_years(TODAY, 2)))

    def test_a_date_set_the_day_of_the_abnormal_test_holds(self):
        bad = ev('colon', 'colonoscopy', TODAY - datetime.timedelta(days=2), 'abnormal')
        the_plan = plan(next_due=s.add_years(TODAY, 3), next_due_set_at=at(TODAY - datetime.timedelta(days=2)))
        got = self.status(events=[bad], the_plan=the_plan)
        self.assertEqual((got.status, got.basis), ('up_to_date', 'physician'))

    def test_a_test_after_the_physician_s_date_was_set_returns_to_the_routine(self):
        the_plan = plan(next_due=s.add_years(TODAY, 1), next_due_set_at=at(years_ago(3)))
        got = self.status(events=[ev('colon', 'colonoscopy', years_ago(1))], the_plan=the_plan)
        self.assertEqual((got.basis, got.due_on), ('routine', s.add_years(years_ago(1), 10)))

    def test_an_abnormal_result_after_the_physician_s_date_waits_again(self):
        the_plan = plan(next_due=s.add_years(TODAY, 1), next_due_set_at=at(years_ago(3)))
        got = self.status(events=[ev('colon', 'fit', years_ago(1), 'abnormal')], the_plan=the_plan)
        self.assertEqual(got.status, 'abnormal')

    def test_a_normal_test_after_an_abnormal_one_counts(self):
        got = self.status(events=[ev('colon', 'fit', years_ago(2), 'abnormal'),
                                  ev('colon', 'colonoscopy', years_ago(2) + datetime.timedelta(days=30))])
        self.assertEqual(got.status, 'up_to_date')

    def test_declined_is_due_again_after_twelve_months(self):
        got = self.status(the_plan=plan(declined_on=TODAY - datetime.timedelta(days=90)))
        self.assertEqual((got.status, got.basis), ('declined', 'declined'))
        self.assertEqual(got.due_on, s.add_years(TODAY - datetime.timedelta(days=90), 1))
        lapsed = self.status(the_plan=plan(declined_on=years_ago(1, days=20)))
        self.assertEqual((lapsed.status, lapsed.basis), ('due', 'declined'))
        nearly = self.status(the_plan=plan(declined_on=years_ago(1) + datetime.timedelta(days=10)))
        self.assertEqual(nearly.status, 'coming_due')

    def test_a_decline_inside_the_interval_changes_nothing(self):
        got = self.status(events=[ev('colon', 'colonoscopy', years_ago(2))],
                          the_plan=plan(declined_on=TODAY - datetime.timedelta(days=30)))
        self.assertEqual((got.status, got.basis), ('up_to_date', 'routine'))

    def test_a_test_after_the_decline_answers_it(self):
        got = self.status(events=[ev('colon', 'fit', TODAY - datetime.timedelta(days=10))],
                          the_plan=plan(declined_on=TODAY - datetime.timedelta(days=40)))
        self.assertEqual(got.status, 'up_to_date')

    def test_an_order_quiets_the_reminder_for_90_days(self):
        got = self.status(the_plan=plan(ordered_on=TODAY - datetime.timedelta(days=30)))
        self.assertEqual(got.status, 'ordered')
        self.assertEqual(self.status(the_plan=plan(ordered_on=TODAY - datetime.timedelta(days=95))).status, 'due')
        answered = self.status(events=[ev('colon', 'fit', TODAY - datetime.timedelta(days=5))],
                               the_plan=plan(ordered_on=TODAY - datetime.timedelta(days=30)))
        self.assertEqual(answered.status, 'up_to_date')

    def test_an_order_after_an_abnormal_result_is_ordered(self):
        got = self.status(events=[ev('colon', 'fit', TODAY - datetime.timedelta(days=60), 'abnormal')],
                          the_plan=plan(ordered_on=TODAY - datetime.timedelta(days=20)))
        self.assertEqual(got.status, 'ordered')

    def test_the_later_of_ordered_and_declined_wins(self):
        both = plan(ordered_on=TODAY - datetime.timedelta(days=20), declined_on=TODAY - datetime.timedelta(days=5))
        self.assertEqual(self.status(the_plan=both).status, 'declined')
        both = plan(ordered_on=TODAY - datetime.timedelta(days=5), declined_on=TODAY - datetime.timedelta(days=20))
        self.assertEqual(self.status(the_plan=both).status, 'ordered')

    def test_not_appropriate_stops_everything(self):
        got = self.status(the_plan=plan(not_appropriate_at=at(TODAY), not_appropriate_reason='Limited life expectancy'))
        self.assertEqual((got.status, got.applies, got.due_on), ('not_appropriate', False, None))
        self.assertEqual(got.reason, 'Not appropriate: Limited life expectancy.')

    def test_high_risk_screens_before_45(self):
        got = self.status(30, the_plan=plan(risk='high', risk_set_at=at(TODAY - datetime.timedelta(days=3))))
        self.assertEqual((got.status, got.basis), ('due', 'high_risk'))
        self.assertEqual(got.due_on, TODAY - datetime.timedelta(days=3))

    def test_a_physician_s_date_screens_outside_the_group(self):
        got = self.status(80, the_plan=plan(next_due=TODAY + datetime.timedelta(days=200), next_due_set_at=at(TODAY)))
        self.assertEqual((got.status, got.basis), ('not_yet_due', 'physician'))

    def test_a_test_dated_after_today_is_ignored(self):
        got = self.status(events=[ev('colon', 'colonoscopy', datetime.date(2105, 2, 2))])
        self.assertEqual(got.status, 'due')
        self.assertIsNone(got.last)

    def test_patient_reported_until_a_report_is_linked(self):
        told = self.status(events=[ev('colon', 'colonoscopy', years_ago(3), 'not_stated', source='patient')])
        self.assertIn('(patient-reported)', told.reason)
        linked = self.status(events=[ev('colon', 'colonoscopy', years_ago(3), source='patient', document_id=7)])
        self.assertNotIn('patient-reported', linked.reason)

    def test_another_screening_s_tests_are_ignored(self):
        got = self.status(events=[ev('breast', 'mammogram', years_ago(1))])
        self.assertEqual(got.status, 'due')


class BreastAndCervixTests(SimpleTestCase):

    def test_breast_is_for_women_40_to_74_every_two_years(self):
        self.assertEqual(s.status('breast', TODAY, birth_date=born(50), sex='male').status, 'does_not_apply')
        self.assertEqual(s.status('breast', TODAY, birth_date=born(75), sex='female').status, 'does_not_apply')
        self.assertEqual(s.status('breast', TODAY, birth_date=born(35), sex='female').status, 'not_yet_due')
        got = s.status('breast', TODAY, birth_date=born(50), sex='female',
                       events=[ev('breast', 'mammogram', years_ago(1))])
        self.assertEqual((got.status, got.due_on), ('up_to_date', s.add_years(years_ago(1), 2)))

    def test_no_sex_on_the_chart_needs_info(self):
        got = s.status('breast', TODAY, birth_date=born(50), sex='')
        self.assertEqual((got.status, got.missing), ('needs_info', ('sex',)))
        self.assertEqual(s.status('breast', TODAY, birth_date=born(80), sex='').status, 'does_not_apply')

    def test_cervix_every_three_years_before_30(self):
        got = s.status('cervix', TODAY, birth_date=born(25), sex='female',
                       events=[ev('cervix', 'hpv', years_ago(2))])
        self.assertEqual((got.status, got.due_on), ('up_to_date', s.add_years(years_ago(2), 3)))
        tested_at_28 = s.status('cervix', TODAY, birth_date=born(32), sex='female',
                                events=[ev('cervix', 'cotest', years_ago(4))])
        self.assertEqual(tested_at_28.status, 'due')

    def test_cervix_hpv_or_cotest_five_years_cytology_three_from_30(self):
        hpv = s.status('cervix', TODAY, birth_date=born(40), sex='female',
                       events=[ev('cervix', 'hpv', years_ago(4))])
        self.assertEqual(hpv.status, 'up_to_date')
        pap = s.status('cervix', TODAY, birth_date=born(40), sex='female',
                       events=[ev('cervix', 'cytology', years_ago(4))])
        self.assertEqual(pap.status, 'due')
        unknown = s.status('cervix', TODAY, birth_date=born(40), sex='female',
                           events=[ev('cervix', '', years_ago(4))])
        self.assertEqual(unknown.status, 'due')

    def test_cervix_ends_after_65(self):
        self.assertEqual(s.status('cervix', TODAY, birth_date=born(66), sex='female').status, 'does_not_apply')
        self.assertEqual(s.status('cervix', TODAY, birth_date=born(65), sex='female').status, 'due')


class LungTests(SimpleTestCase):

    def status(self, age=60, smoking=None, events=()):
        return s.status('lung', TODAY, birth_date=born(age), smoking=smoking, events=events)

    def test_a_current_smoker_with_20_pack_years_is_due_yearly(self):
        smoker = s.Smoking('current', 30)
        self.assertEqual(self.status(smoking=smoker).status, 'due')
        got = self.status(smoking=smoker, events=[ev('lung', 'ldct', TODAY - datetime.timedelta(days=200))])
        self.assertEqual(got.status, 'up_to_date')

    def test_quit_within_15_years_counts_quit_longer_ago_does_not(self):
        self.assertEqual(self.status(smoking=s.Smoking('former', 25, TODAY.year - 15)).status, 'due')
        got = self.status(smoking=s.Smoking('former', 25, TODAY.year - 16))
        self.assertEqual(got.status, 'does_not_apply')
        self.assertIn('Quit more than 15 years ago', got.reason)

    def test_too_few_pack_years_or_never_smoked_does_not_apply(self):
        self.assertEqual(self.status(smoking=s.Smoking('current', 10)).reason, 'Fewer than 20 pack-years (10).')
        self.assertEqual(self.status(smoking=s.Smoking('never')).reason, 'Never smoked.')

    def test_without_a_smoking_history_it_says_what_it_needs(self):
        self.assertEqual(self.status().missing, ('smoking history',))
        self.assertEqual(self.status(smoking=s.Smoking('current')).missing, ('pack-years',))
        self.assertEqual(self.status(smoking=s.Smoking('former', 30)).missing, ('year quit',))

    def test_under_50_is_not_yet_due_and_over_80_does_not_apply(self):
        self.assertEqual(self.status(45).status, 'not_yet_due')
        self.assertEqual(self.status(81, smoking=s.Smoking('current', 40)).status, 'does_not_apply')


class BoneAndAortaTests(SimpleTestCase):

    def test_bone_density_women_65_and_a_physician_sets_the_repeat(self):
        self.assertEqual(s.status('bone_density', TODAY, birth_date=born(66), sex='female').status, 'due')
        done = s.status('bone_density', TODAY, birth_date=born(70), sex='female',
                        events=[ev('bone_density', 'dexa', years_ago(4))])
        self.assertEqual((done.status, done.due_on, done.basis), ('up_to_date', None, 'once'))
        self.assertIn('A physician sets any repeat', done.reason)
        repeat = s.status('bone_density', TODAY, birth_date=born(70), sex='female',
                          events=[ev('bone_density', 'dexa', years_ago(4))],
                          plan=plan(next_due=TODAY - datetime.timedelta(days=1), next_due_set_at=at(years_ago(2))))
        self.assertEqual((repeat.status, repeat.basis), ('due', 'physician'))

    def test_a_younger_woman_at_risk_is_added_by_a_physician(self):
        self.assertEqual(s.status('bone_density', TODAY, birth_date=born(58), sex='female').status, 'not_yet_due')
        got = s.status('bone_density', TODAY, birth_date=born(58), sex='female',
                       plan=plan(risk='high', risk_set_at=at(TODAY)))
        self.assertEqual(got.status, 'due')
        self.assertEqual(s.status('bone_density', TODAY, birth_date=born(70), sex='male').status, 'does_not_apply')

    def test_aaa_once_for_men_65_to_75_who_ever_smoked(self):
        smoked = s.Smoking('former', 10, 1990)
        self.assertEqual(s.status('aaa', TODAY, birth_date=born(70), sex='male', smoking=smoked).status, 'due')
        once = s.status('aaa', TODAY, birth_date=born(70), sex='male', smoking=smoked,
                        events=[ev('aaa', 'aaa_ultrasound', years_ago(4))])
        self.assertEqual((once.status, once.due_on), ('up_to_date', None))
        self.assertEqual(s.status('aaa', TODAY, birth_date=born(70), sex='male',
                                  smoking=s.Smoking('never')).status, 'does_not_apply')
        self.assertEqual(s.status('aaa', TODAY, birth_date=born(70), sex='female', smoking=smoked).status,
                         'does_not_apply')
        self.assertEqual(s.status('aaa', TODAY, birth_date=born(60), sex='male').status, 'not_yet_due')
        self.assertEqual(s.status('aaa', TODAY, birth_date=born(70), sex='male').missing, ('smoking history',))

    def test_an_abnormal_one_time_test_waits_for_a_physician(self):
        got = s.status('aaa', TODAY, birth_date=born(70), sex='male', smoking=s.Smoking('current', 40),
                       events=[ev('aaa', 'aaa_ultrasound', years_ago(1), 'abnormal', detail='4.1 cm')])
        self.assertEqual(got.status, 'abnormal')
