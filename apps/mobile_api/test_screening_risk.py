"""Risk levels, their schedules, and a plan for every screening (2026-12-15).

Owner decisions pinned here: two levels; high risk sets the start age and the
interval from the approved table, and a person may change either; lowering
needs a reason; each organ keeps its own dated record; the next todo is made
when the next action is planned, whatever the interval, tagged to no one
until 30 days before; a todo follows its screening until a person dates it.
"""
import datetime
import json
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from emr import screening as rules
from emr import screening_orders, screening_risk, screening_todos
from emr.models import (PatientController, PatientMutationStamp, PhysicianTeam, Problem, ProblemActivity,
                        ScreeningEvent, ScreeningPlan, ScreeningRiskChange, ScreeningTodo, TaggedToDoOrder, ToDo,
                        TodoActivity, UserProfile)

TODAY = datetime.date(2026, 12, 15)


def born(age, today=TODAY):
    return rules.add_years(today, -age) - datetime.timedelta(days=100)


def event(test, years_ago, result='normal', today=TODAY):
    day = rules.add_years(today, -years_ago)
    return SimpleNamespace(id=1, screening=rules.TEST_SCREENING[test], test_type=test, performed_on=day,
                           result=result, result_detail='', source='report', document_id=1, entered_at=None)


class RiskScheduleTests(SimpleTestCase):

    def plan(self, **kw):
        base = dict(risk='high', risk_set_at=datetime.datetime(2026, 12, 1, 12), risk_reason='', risk_start_age=None,
                    risk_interval_years=None, next_due=None, next_due_set_at=None, declined_on=None,
                    ordered_on=None, not_appropriate_at=None)
        base.update(kw)
        return SimpleNamespace(**base)

    def status(self, key, age, plan, events=(), sex='male'):
        return rules.status(key, TODAY, birth_date=born(age), sex=sex, plan=plan, events=events)

    def test_the_approved_table(self):
        table = {(s, r.key): (r.start_age, r.years, r.ask_years)
                 for s, reasons in screening_risk.REASONS.items() for r in reasons}
        self.assertEqual(table[('colon', 'relative')], (40, 5, False))
        self.assertEqual(table[('breast', 'relative')], (40, 1, False))
        self.assertEqual(table[('prostate', 'relative')], (40, 2, False))
        self.assertEqual(table[('prostate', 'black')], (40, 2, False))
        self.assertEqual(table[('bone_density', 'steroid')], (None, 2, False))
        self.assertEqual(table[('aaa', 'relative')], (65, None, False))
        for key in ('adenoma', 'ibd', 'genetic', 'cancer'):
            self.assertEqual(table[('colon', key)], (None, None, True))
        for key in ('cin', 'immune'):
            self.assertEqual(table[('cervix', key)], (None, None, True))
        self.assertFalse(screening_risk.has_control('lung'))
        self.assertFalse(screening_risk.has_control('diabetic_eye'))

    def test_a_relative_with_colon_cancer_starts_at_40_every_5_years(self):
        plan = self.plan(risk_reason='relative')
        young = self.status('colon', 35, plan)
        self.assertEqual((young.status, young.due_on), ('not_yet_due', rules.add_years(born(35), 40)))
        self.assertIn('High risk: starts at 40', young.reason)
        self.assertEqual(self.status('colon', 43, plan).status, 'due')
        done = self.status('colon', 60, plan, [event('colonoscopy', 2)])
        self.assertEqual((done.status, done.due_on), ('up_to_date', datetime.date(2029, 12, 15)))
        self.assertIn('every 5 years (high risk)', done.reason)

    def test_average_risk_keeps_ten_years(self):
        done = self.status('colon', 60, self.plan(risk='normal', risk_reason='relative'), [event('colonoscopy', 2)])
        self.assertEqual(done.due_on, datetime.date(2034, 12, 15))

    def test_a_shorter_test_is_never_stretched(self):
        done = self.status('colon', 60, self.plan(risk_reason='relative'), [event('fit', 2)])
        self.assertEqual((done.status, done.due_on), ('due', datetime.date(2025, 12, 15)))
        dna = self.status('colon', 60, self.plan(risk_reason='relative'), [event('stool_dna', 1)])
        self.assertEqual(dna.due_on, datetime.date(2028, 12, 15))

    def test_a_hand_set_number_wins_over_the_table(self):
        plan = self.plan(risk_reason='relative', risk_start_age=36, risk_interval_years=3)
        self.assertEqual(self.status('colon', 37, plan).status, 'due')
        self.assertEqual(self.status('colon', 60, plan, [event('colonoscopy', 2)]).due_on, datetime.date(2027, 12, 15))

    def test_a_hand_set_interval_may_be_longer_than_the_routine_one(self):
        plan = self.plan(risk_reason='relative', risk_interval_years=3)
        self.assertEqual(self.status('breast', 60, plan, [event('mammogram', 1)], sex='female').due_on,
                         datetime.date(2028, 12, 15))

    def test_yearly_mammograms_at_high_risk(self):
        done = self.status('breast', 60, self.plan(risk_reason='relative'), [event('mammogram', 1)], sex='female')
        self.assertEqual(done.due_on, TODAY)

    def test_a_one_time_test_repeats_when_high_risk_says_so(self):
        done = self.status('bone_density', 60, self.plan(risk_reason='steroid'), [event('dexa', 1)], sex='female')
        self.assertEqual((done.status, done.due_on), ('up_to_date', datetime.date(2027, 12, 15)))

    def test_an_aneurysm_in_the_family_screens_a_never_smoker_once(self):
        plan = self.plan(risk_reason='relative')
        never = rules.Smoking(status='never')
        got = rules.status('aaa', TODAY, birth_date=born(66), sex='male', smoking=never, plan=plan)
        self.assertEqual(got.status, 'due')
        done = rules.status('aaa', TODAY, birth_date=born(66), sex='male', smoking=never, plan=plan,
                            events=[event('aaa_ultrasound', 1)])
        self.assertEqual((done.status, done.due_on), ('up_to_date', None))

    def test_high_risk_with_no_reason_screens_as_before(self):
        old = self.plan()
        self.assertEqual(self.status('colon', 30, old).status, 'due')
        self.assertEqual(self.status('colon', 60, old, [event('colonoscopy', 2)]).due_on, datetime.date(2034, 12, 15))
        self.assertIn('starts at 40', self.status('prostate', 35, old).reason)

    def test_an_abnormal_result_still_waits_for_a_physician(self):
        got = self.status('colon', 60, self.plan(risk_reason='relative'), [event('colonoscopy', 1, 'abnormal')])
        self.assertEqual((got.status, got.due_on), ('abnormal', None))

    def test_a_physicians_date_still_wins(self):
        plan = self.plan(risk_reason='relative', next_due=datetime.date(2028, 4, 2),
                         next_due_set_at=datetime.datetime(2026, 12, 1, 12))
        self.assertEqual(self.status('colon', 60, plan, [event('colonoscopy', 2)]).due_on, datetime.date(2028, 4, 2))


@override_settings(SCREENING_ENABLED=True, SCREENING_PROSTATE_ENABLED=True, RECORDS_REQUESTS_ENABLED=False)
class ScreeningRiskRouteTests(TestCase):

    def setUp(self):
        def user(name, role):
            person = User.objects.create_user(username=name, password='x', first_name=name.title(), last_name='Doe')
            UserProfile.objects.create(user=person, role=role)
            return person
        self.doctor, self.nurse, self.np = user('ann', 'physician'), user('nel', 'nurse'), user('pat', 'mid-level')
        self.patient = user('mary', 'patient')
        for member in (self.nurse, self.np):
            PhysicianTeam.objects.create(physician=self.doctor, member=member)
        PatientController.objects.create(physician=self.doctor, patient=self.patient)
        self.today = timezone.localdate()
        dob = datetime.datetime.combine(born(56, self.today), datetime.time(5), tzinfo=datetime.timezone.utc)
        UserProfile.objects.filter(user=self.patient).update(sex='female', date_of_birth=dob)
        self.home = Problem.objects.create(patient=self.patient, problem_name='Fit and well (finding)',
                                           concept_id='102499006')

    def send(self, user, tail, body=None, method='POST'):
        client = Client()
        client.force_login(user)
        return client.generic(method, '/api/patient/%d/%s' % (self.patient.id, tail), json.dumps(body or {}),
                              content_type='application/json')

    def rows(self):
        return {r['screening']: r for r in self.send(self.nurse, 'screenings', method='GET').json()['screenings']}

    def colonoscopy(self, years_ago=2, result='normal'):
        return ScreeningEvent.objects.create(
            patient=self.patient, screening='colon', test_type='colonoscopy', result=result, source='staff',
            performed_on=rules.add_years(self.today, -years_ago))

    def high(self, user=None, screening='colon', **body):
        body = dict({'risk': 'high', 'risk_reason': 'relative', 'risk_factors': 'father dx 58',
                     'risk_start_age': None, 'risk_interval_years': None}, **body)
        return self.send(user or self.doctor, 'screening/%s/plan' % screening, body)

    # -- risk -------------------------------------------------------------

    def test_high_risk_fills_the_schedule_from_the_table(self):
        self.colonoscopy()
        row = self.high().json()['screening']
        self.assertEqual({k: row['risk'][k] for k in ('level', 'reason', 'detail', 'start_age', 'start_by_hand',
                                                      'interval_years', 'interval_by_hand')},
                         {'level': 'high', 'reason': 'relative', 'detail': 'father dx 58', 'start_age': 40,
                          'start_by_hand': False, 'interval_years': 5, 'interval_by_hand': False})
        self.assertEqual(row['due_on'], rules.add_years(self.today, 3).isoformat())
        plan = ScreeningPlan.objects.get(patient=self.patient, screening='colon')
        self.assertEqual((plan.risk_start_age, plan.risk_interval_years), (None, None))

    def test_a_hand_set_schedule_is_marked_as_one(self):
        row = self.high(risk_start_age=35, risk_interval_years=3).json()['screening']['risk']
        self.assertEqual((row['start_age'], row['start_by_hand'], row['interval_years'], row['interval_by_hand']),
                         (35, True, 3, True))

    def test_physicians_and_mid_levels_only(self):
        for tail, body in (('screening/colon/plan', {'risk': 'high', 'risk_reason': 'relative'}),
                           ('screening-risk-review', {'screenings': ['colon']})):
            refused = self.send(self.nurse, tail, body)
            self.assertEqual((refused.status_code, refused.json()['error']), (404, 'physicians_and_mid_levels_only'))
        self.assertEqual(self.high(self.np).status_code, 200)

    def test_what_is_refused(self):
        for body, error in (
                ({'risk_reason': ''}, 'risk_reason_required'),
                ({'risk_reason': 'black'}, 'bad_value'),
                ({'risk_reason': 'other', 'risk_factors': ' '}, 'risk_detail_required'),
                ({'risk_reason': 'adenoma'}, 'interval_required'),
                ({'risk_interval_years': 0}, 'bad_value'),
                ({'risk_interval_years': 2.5}, 'bad_value'),
                ({'risk_start_age': 5}, 'bad_value'),
                ({'risk_start_age': True}, 'bad_value')):
            refused = self.high(**body)
            self.assertEqual((refused.status_code, refused.json()['error']), (400, error), body)
        self.assertFalse(ScreeningRiskChange.objects.exists())
        self.assertEqual(self.high(risk_reason='adenoma', risk_interval_years=3).status_code, 200)
        later = rules.add_years(self.today, 3).isoformat()
        self.assertEqual(self.high(risk_reason='ibd', next_due=later).status_code, 200)

    def test_lowering_needs_a_reason_and_keeps_it(self):
        self.high(risk_interval_years=3)
        body = {'risk': 'normal', 'risk_reason': ''}
        refused = self.send(self.doctor, 'screening/colon/plan', body)
        self.assertEqual((refused.status_code, refused.json()['error']), (400, 'lower_reason_required'))
        self.assertEqual(ScreeningPlan.objects.get().risk, 'high')
        row = self.send(self.doctor, 'screening/colon/plan',
                        dict(body, lower_reason='It was an uncle')).json()['screening']
        self.assertEqual((row['risk']['level'], row['risk']['interval_years']), ('normal', None))
        newest = row['risk']['changes'][0]
        self.assertEqual((newest['kind'], newest['note'], newest['by_name']), ('lowered', 'It was an uncle', 'Ann Doe'))
        self.assertEqual([c['kind'] for c in row['risk']['changes']], ['lowered', 'set'])
        plan = ScreeningPlan.objects.get()
        self.assertEqual((plan.risk_reason, plan.risk_start_age, plan.risk_interval_years), ('', None, None))

    def test_an_older_app_still_sets_and_lowers(self):
        old = self.send(self.doctor, 'screening/colon/plan', {'risk': 'high', 'risk_factors': 'father'})
        self.assertEqual((old.status_code, old.json()['screening']['risk']['reason']), (200, ''))
        self.assertEqual(self.send(self.doctor, 'screening/colon/plan', {'risk': 'normal'}).status_code, 200)
        self.assertEqual(ScreeningRiskChange.objects.latest('id').note, 'No reason asked (older app).')

    def test_an_older_app_saving_the_plan_keeps_the_schedule(self):
        self.high(risk_interval_years=3)
        self.send(self.doctor, 'screening/colon/plan', {'risk': 'high', 'risk_factors': 'father dx 58'})
        plan = ScreeningPlan.objects.get()
        self.assertEqual((plan.risk_reason, plan.risk_interval_years), ('relative', 3))
        self.assertEqual(ScreeningRiskChange.objects.count(), 1)

    def test_editing_the_schedule_keeps_the_day_high_risk_was_set(self):
        self.high()
        then = timezone.now() - datetime.timedelta(days=200)
        ScreeningPlan.objects.update(risk_set_at=then)
        self.high(risk_factors='father dx 59')
        self.assertEqual(ScreeningPlan.objects.get().risk_set_at, then)

    def test_a_review_writes_one_dated_row_for_each_organ(self):
        self.high()
        body = self.send(self.doctor, 'screening-risk-review',
                         {'screenings': ['colon', 'breast', 'cervix', 'colon']}).json()
        rows = ScreeningRiskChange.objects.filter(kind='reviewed')
        self.assertEqual(sorted(rows.values_list('screening', 'risk')),
                         [('breast', 'normal'), ('cervix', 'normal'), ('colon', 'high')])
        newest = {r['screening']: r['risk']['changes'][0] for r in body['screenings'] if r['risk'] and r['risk']['changes']}
        self.assertEqual({k: (c['kind'], c['by_name']) for k, c in newest.items()},
                         {k: ('reviewed', 'Ann Doe') for k in ('colon', 'breast', 'cervix')})
        self.assertEqual(ScreeningPlan.objects.count(), 1)
        for bad, status in (([], 400), (['lung'], 404), (['nope'], 404), ('colon', 400), ([3], 404)):
            self.assertEqual(self.send(self.doctor, 'screening-risk-review', {'screenings': bad}).status_code, status)

    def test_lung_has_no_risk_to_set(self):
        rows = self.rows()
        self.assertIsNone(rows['lung']['risk'])
        self.assertEqual(rows['lung']['rule']['risk_reasons'], [])
        self.assertEqual(rows['colon']['rule']['risk_reasons'][0]['years'], 5)

    # -- a plan for every screening ---------------------------------------

    def test_whether_each_screening_has_a_plan(self):
        self.colonoscopy()
        rows = self.rows()
        self.assertEqual({k: rows[k]['plan_state'] for k in ('colon', 'breast', 'cervix', 'lung', 'bone_density', 'aaa')},
                         {'colon': 'none', 'breast': 'none', 'cervix': 'none', 'lung': 'not_needed',
                          'bone_density': 'not_needed', 'aaa': 'not_needed'})
        self.send(self.nurse, 'screening/colon/todo')
        self.send(self.nurse, 'screening/breast/declined', {'declined': True})
        self.send(self.nurse, 'screening/cervix/ordered', {'ordered': True})
        rows = self.rows()
        self.assertEqual([rows[k]['plan_state'] for k in ('colon', 'breast', 'cervix')], ['planned'] * 3)

    def test_an_abnormal_result_with_no_date_has_no_plan(self):
        self.colonoscopy(result='abnormal')
        self.assertEqual(self.rows()['colon']['plan_state'], 'none')

    def test_an_old_undated_order_is_not_a_plan_and_a_future_one_is(self):
        order = ToDo.objects.create(patient=self.patient, problem=self.home, todo='colonoscopy')
        ToDo.objects.filter(id=order.id).update(created_on=timezone.now() - datetime.timedelta(days=900))
        self.assertEqual(self.rows()['colon']['plan_state'], 'none')
        ToDo.objects.filter(id=order.id).update(due_date=timezone.now() + datetime.timedelta(days=60))
        self.assertEqual(self.rows()['colon']['plan_state'], 'planned')

    def test_add_todo_makes_the_next_one_years_ahead_tagged_to_no_one(self):
        self.colonoscopy()
        made = self.send(self.doctor, 'screening/colon/todo').json()
        todo = ToDo.objects.get(id=made['todo_id'])
        due = rules.add_years(self.today, 8)
        self.assertEqual((todo.todo, todo.problem_id, timezone.localtime(todo.due_date).date()),
                         ('Colon cancer screening due', self.home.id, due))
        self.assertEqual([label.name for label in todo.labels.all()], ['screening'])
        self.assertFalse(TaggedToDoOrder.objects.filter(todo=todo).exists())
        self.assertTrue(TodoActivity.objects.filter(todo=todo, author=self.doctor).exists())
        self.assertTrue(ProblemActivity.objects.filter(problem=self.home, author=self.doctor).exists())
        again = self.send(self.nurse, 'screening/colon/todo').json()
        self.assertEqual((again['already'], again['todo_id']), (True, todo.id))
        self.assertEqual(ToDo.objects.count(), 1)

    def test_an_overdue_screening_is_planned_for_today(self):
        made = self.send(self.nurse, 'screening/breast/todo').json()
        todo = ToDo.objects.get(id=made['todo_id'])
        self.assertEqual(timezone.localtime(todo.due_date).date(), self.today)
        self.assertIsNone(made['screening']['differing_todo_id'])

    def test_no_todo_without_a_due_date_or_a_problem(self):
        self.assertEqual(self.send(self.doctor, 'screening/aaa/todo').json(), {'error': 'no_due_date'})
        self.home.delete()
        self.assertEqual(self.send(self.doctor, 'screening/breast/todo').json(), {'error': 'no_fit_and_well'})
        self.assertFalse(ToDo.objects.exists())

    def test_a_cycle_can_be_planned_again_after_its_todo_is_gone(self):
        self.colonoscopy()
        for _ in range(3):
            made = self.send(self.nurse, 'screening/colon/todo').json()
            ToDo.objects.filter(id=made['todo_id']).update(accomplished=True)
        self.assertEqual(ScreeningTodo.objects.count(), 3)

    # -- the todo follows its screening -----------------------------------

    def planned(self):
        self.colonoscopy()
        return ToDo.objects.get(id=self.send(self.doctor, 'screening/colon/todo').json()['todo_id'])

    def day(self, todo):
        todo.refresh_from_db()
        return timezone.localtime(todo.due_date).date()

    def test_the_todo_moves_when_the_risk_changes_and_says_why(self):
        todo = self.planned()
        moved = self.high().json()
        self.assertEqual((moved['moved_todo_ids'], self.day(todo)), ([todo.id], rules.add_years(self.today, 3)))
        texts = list(TodoActivity.objects.filter(todo=todo).order_by('id').values_list('activity', flat=True))
        due = rules.add_years(self.today, 3)
        self.assertEqual(texts[1], f'Changed due date to {due:%b} {due.day}, {due.year}')
        self.assertIn('every 5 years (high risk)', texts[2])
        self.send(self.doctor, 'screening/colon/plan',
                  {'risk': 'normal', 'risk_reason': '', 'lower_reason': 'uncle'})
        self.assertEqual(self.day(todo), rules.add_years(self.today, 8))

    def test_a_todo_a_person_dated_is_never_moved_and_is_pointed_out(self):
        todo = self.planned()
        theirs = timezone.now() + datetime.timedelta(days=365 * 6)
        ToDo.objects.filter(id=todo.id).update(due_date=theirs)
        row = self.high().json()
        self.assertEqual((row['moved_todo_ids'], self.day(todo)), ([], timezone.localtime(theirs).date()))
        self.assertEqual(row['screening']['differing_todo_id'], todo.id)

    def test_a_next_due_date_moves_it_too(self):
        todo = self.planned()
        day = self.today + datetime.timedelta(days=700)
        self.send(self.doctor, 'screening/colon/plan', {'next_due': day.isoformat()})
        self.assertEqual(self.day(todo), day)

    def test_becoming_overdue_moves_it_to_today_and_then_leaves_it(self):
        todo = self.planned()
        ScreeningEvent.objects.update(performed_on=rules.add_years(self.today, -7))
        self.high()
        self.assertEqual(self.day(todo), self.today)
        self.assertEqual(self.high(risk_interval_years=4).json()['moved_todo_ids'], [])

    def test_recording_a_test_moves_nothing(self):
        todo = self.planned()
        before = self.day(todo)
        self.send(self.nurse, 'screening/colon/event',
                  {'test_type': 'colonoscopy', 'performed_on': self.today.isoformat(), 'result': 'normal'})
        self.assertEqual(self.day(todo), before)

    # -- Mark as Ordered makes the order ----------------------------------

    def order(self, screening='colon', test='colonoscopy', user=None):
        return self.send(user or self.nurse, 'screening/%s/ordered' % screening, {'ordered': True, 'test_type': test})

    def test_marking_ordered_makes_the_order_todo(self):
        made = self.order().json()
        todo = ToDo.objects.get(id=made['todo_id'])
        first = screening_todos.order_due(self.today)
        self.assertEqual((made['todo_outcome'], todo.todo, self.day(todo), todo.problem_id),
                         ('made', 'Screening colonoscopy', first, self.home.id))
        self.assertEqual((first.day, first > self.today), (1, True))
        self.assertEqual([label.name for label in todo.labels.all()], ['screening'])
        self.assertEqual((made['screening']['status'], made['screening']['plan_state']), ('ordered', 'planned'))
        again = self.order().json()
        self.assertEqual((again['todo_outcome'], again['todo_id']), ('already', todo.id))
        self.assertEqual(ToDo.objects.count(), 1)

    def test_the_check_off_and_older_apps_make_no_todo(self):
        self.assertNotIn('todo_id', self.send(self.nurse, 'screening/colon/ordered', {'ordered': True}).json())
        self.assertFalse(ToDo.objects.exists())

    def test_a_planned_reminder_becomes_the_order(self):
        todo = self.planned()
        made = self.order().json()
        self.assertEqual((made['todo_outcome'], made['todo_id']), ('brought_forward', todo.id))
        self.assertEqual(self.day(todo), screening_todos.order_due(self.today))
        self.assertEqual(todo.todo, 'Screening colonoscopy')
        texts = list(TodoActivity.objects.filter(todo=todo).values_list('activity', flat=True))
        self.assertIn('Todo name changed from "Colon cancer screening due" to "Screening colonoscopy"', texts)
        self.assertEqual(ToDo.objects.count(), 1)

    def test_a_persons_todo_is_left_alone(self):
        theirs = ToDo.objects.create(patient=self.patient, problem=self.home, todo='mammogram',
                                     due_date=timezone.now() + datetime.timedelta(days=30))
        made = self.order('breast', 'mammogram').json()
        self.assertEqual((made['todo_outcome'], made['todo_id']), ('already', theirs.id))
        ToDo.objects.filter(id=theirs.id).update(due_date=timezone.now() + datetime.timedelta(days=900))
        self.send(self.nurse, 'screening/breast/ordered', {'ordered': False})
        made = self.order('breast', 'mammogram').json()
        self.assertEqual(made['todo_outcome'], 'made')
        theirs.refresh_from_db()
        self.assertEqual(theirs.todo, 'mammogram')

    def test_a_colonoscopy_after_an_own_adenoma_is_surveillance(self):
        self.high(risk_reason='adenoma', risk_interval_years=3)
        todo = ToDo.objects.get(id=self.order().json()['todo_id'])
        self.assertEqual(todo.todo, 'Surveillance colonoscopy')

    def test_an_order_is_neither_moved_nor_tagged_by_the_job(self):
        todo = ToDo.objects.get(id=self.order().json()['todo_id'])
        before = self.day(todo)
        self.assertEqual(self.high().json()['moved_todo_ids'], [])
        self.assertEqual(self.day(todo), before)
        self.assertEqual(screening_todos.tag_coming_due(before, apply=True), 0)

    def test_what_mark_as_ordered_refuses(self):
        self.assertEqual(self.order('colon', 'mammogram').json(), {'error': 'bad_test_type'})
        self.assertEqual(self.order('colon', ['fit']).status_code, 400)
        self.home.delete()
        self.assertEqual(self.order().json(), {'error': 'no_fit_and_well'})
        self.assertFalse(ScreeningPlan.objects.filter(ordered_on__isnull=False).exists())

    def test_every_order_title_reads_back_as_its_test(self):
        for key in rules.RULES:
            tests = screening_orders.order_tests(key)
            self.assertTrue(tests, key)
            for test in tests:
                title = screening_orders.order_title(test)
                self.assertEqual(screening_orders.match(title), (key, test), title)
                if key != 'diabetic_eye':
                    self.assertIn('screening', title.lower())
        self.assertEqual(screening_orders.match('Surveillance colonoscopy'), ('colon', 'colonoscopy'))

    def test_choices_saved_one_by_one_are_one_entry(self):
        self.high(risk_factors='')
        self.high(risk_factors='father dx 58')
        row = ScreeningRiskChange.objects.get()
        self.assertEqual(row.risk_factors, 'father dx 58')
        ScreeningRiskChange.objects.update(changed_at=timezone.now() - datetime.timedelta(minutes=11))
        self.high(risk_factors='father dx 59')
        self.high(self.np, risk_factors='father dx 60')
        self.assertEqual(ScreeningRiskChange.objects.count(), 3)

    # -- the nightly job ---------------------------------------------------

    def run_job(self, day=None, apply=True):
        return screening_todos.run(today=day or self.today, launched=self.today, apply=apply)

    def test_the_job_tags_a_planned_todo_30_days_ahead_once(self):
        todo = self.planned()
        self.assertEqual(self.run_job()['planned_tagged'], 0)
        near = self.day(todo) - datetime.timedelta(days=30)
        self.assertEqual(screening_todos.tag_coming_due(near - datetime.timedelta(days=1), apply=True), 0)
        self.assertEqual(screening_todos.tag_coming_due(near), 1)
        self.assertFalse(TaggedToDoOrder.objects.exists())
        self.assertEqual(screening_todos.tag_coming_due(near, apply=True), 1)
        self.assertEqual(list(TaggedToDoOrder.objects.values_list('todo_id', 'user_id')), [(todo.id, self.doctor.id)])
        TaggedToDoOrder.objects.all().delete()      # untagged by a person: stays untagged
        self.assertEqual(screening_todos.tag_coming_due(near, apply=True), 0)

    def test_the_job_makes_nothing_beside_a_planned_todo(self):
        self.planned()
        near = rules.add_years(self.today, 8)
        found = screening_todos.review(near, self.today, patient_ids=[self.patient.id])
        self.assertNotIn('colon', [c.screening for c in found.candidates])

    def test_every_write_moves_the_chart_stamp(self):
        for tail, body in (('screening/colon/plan', {'risk': 'high', 'risk_reason': 'relative'}),
                           ('screening-risk-review', {'screenings': ['colon']}), ('screening/breast/todo', {})):
            PatientMutationStamp.objects.all().delete()
            self.assertEqual(self.send(self.doctor, tail, body).status_code, 200)
            self.assertTrue(PatientMutationStamp.objects.filter(patient=self.patient).exists(), tail)

    def test_the_app_can_write_without_a_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.doctor)
        for tail in ('screening/breast/todo', 'screening-risk-review'):
            got = client.post('/api/patient/%d/%s' % (self.patient.id, tail), json.dumps({'screenings': ['colon']}),
                              content_type='application/json')
            self.assertEqual(got.status_code, 200, tail)
