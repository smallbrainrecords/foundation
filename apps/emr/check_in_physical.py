"""The Yearly physical questionnaire for the check-in iPad (2026-11-30, SBR1
PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part A).

The counterpart of the Medicare wellness form, for adults who are not on
Medicare. Owner decisions, 2026-11-29, each load-bearing:

  * **A separate form that reuses the wellness form's questions** under the
    same keys and wording, copied here from that form or from the yearly
    update, never retyped, so answers line up across both forms
    (`CheckInPhysicalFormTests.test_shared_questions_are_carried_unchanged`).
    The Medicare form stays as it is.
  * **Offered to patients 18 and over whose chart is not marked Medicare**
    (`non_medicare_only`, `min_age`). Medicare patients, including under-65
    disability Medicare, get the Medicare wellness form. The Mac's list
    honours it, and the server refuses a send that breaks it.
  * **What matters to the patient comes third**, after the language questions
    and how we work together: the owner's top priority, answered before
    patients tire.
  * **GAD-2, then the rest of the GAD-7 when the GAD-2 is 3 or more**, scored
    the way the PHQ blocks are, under the GAD-7 form's keys so results line up.
    USPSTF recommends anxiety screening for adults under 65.
  * **Smoking history** (pack-years, the year they quit) for current and
    former smokers aged 50-80, as on the wellness form.
  * **Four screening-history questions** (colon, breast, cervix, lung), each
    shown only at the age and sex it applies to, with five choices or fewer so
    they get the big one-a-screen layout. Part B of the plan turns the answers
    into patient-reported screening events. The hysterectomy question comes
    before the Pap question, so a woman whose cervix was removed isn't asked
    about Pap tests.
  * **A face photo midway**, after "Your medicines", as on the wellness form
    (decisions 15 and 23; iPad build 93), optional.
  * Past and family history only on a first Yearly physical
    (`ctx.first_physical`: no earlier submitted or reviewed one on record).
  * No vaccine questions (the Michigan registry is the source when it comes),
    no sexual-health questions, no pregnancy question. Left out as well: the
    Mini-Cog, STEADI falls, everyday activities, hearing, vision, driving,
    bladder control, and the wellness form's loneliness, prayer, nutrition,
    cannabis and snoring questions.

It counts as the year's PCMH yearly update: it carries every question of the
`annual` form, so ticking it greys out the yearly update, the PHQ-9 and the
GAD-7 on the Mac (`includes`).

**Bump `version` when a question's meaning changes.**
"""
import copy

from emr import check_in_forms as base
from emr import code_status
from emr.check_in_awv import AWV, PHOTO_MIDWAY, VALUE_NOT_TODAY, ages, _annual, _lead, _MOOD_STEM
from emr.check_in_forms import DEPRESSION_SCREEN, FORMS, _GAD7_ITEMS, _item

_GAD_STEM = 'Over the last 2 weeks, how often have you been bothered by the following problems?'
_FEMALE = {'key': 'ctx.sex', 'equals': 'female'}


def _awv(key, **changes):
    """A question from the Medicare wellness form, unchanged unless `changes`
    add display-only keys (show_if)."""
    for field in base.fields(AWV):
        if field['key'] == key:
            found = copy.deepcopy(field)
            found.update(changes)
            return found
    raise KeyError(key)


def _block(definition, key):
    return copy.deepcopy(next(b for b in definition['scoring'] if b['key'] == key))


_FIRST = {'key': 'ctx.first_physical', 'equals': True}

# "Where was it done?" (2026-12-03, SBR1 PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md
# step 3): asked after a screening test the patient reports, so the request
# for its report goes to the right place. Only while CHECK_IN_ASK_WHERE is on
# (`ctx.ask_where`; on unless set false). **The places were confirmed by the
# owner on 2026-12-03 ("Places are right"); bump the form's version if they
# change.** Each place is tied to a fax directory entry by
# CHECK_IN_PLACE_RECIPIENTS; "Somewhere else" asks for the name, which staff
# see on the Screenings row. A stool test is asked about too, in its own
# words (owner, 2026-12-03: a FIT is often done at a local hospital, a
# Cologuard comes through the mail), with "Cologuard, by mail" as a place.
PLACES = ['Corewell Health', 'Trinity Health', 'Somewhere else', 'Not sure']
THIS_OFFICE = 'Here, at this office'
BY_MAIL = 'Cologuard, by mail'
SOMEWHERE_ELSE = 'Somewhere else'
_ASK_WHERE = {'key': 'ctx.ask_where', 'equals': True}


def _where(key, label, after, here=False, by_mail=False):
    options = ([THIS_OFFICE] if here else []) + list(PLACES)
    if by_mail:
        options.insert(options.index(SOMEWHERE_ELSE), BY_MAIL)
    return [
        {'key': key, 'type': 'choice', 'required': False, 'show_if': {'all': [_ASK_WHERE, after]},
         'label': label, 'options': options},
        {'key': key + '_other', 'type': 'text', 'required': False, 'max_length': 120,
         'show_if': {'all': [_ASK_WHERE, after, {'key': key, 'equals': SOMEWHERE_ELSE}]},
         'label': 'What is the name of the place?',
         'help': "The office's, hospital's or doctor's name is enough."},
    ]

PHYSICAL = {
    'key': 'physical',
    # 2: the diabetic eye exam questions and "Where was it done?" (2026-12-03).
    'version': 2,
    'title': 'Yearly physical',
    'minutes': 10,
    'layout': 'one_per_screen',
    'non_medicare_only': True,
    'min_age': 18,
    # 93: the iPad build that can put the photo midway (2026-11-30).
    'min_app_build': 93,
    # Answering these too would repeat questions this form asks.
    'includes': ['annual', 'phq9', 'gad7'],
    'intro': 'These questions help us plan your yearly physical. It takes about 10 minutes. '
             'Most questions can be skipped if you would rather not answer, and you can go back at any time.',
    # The face photo, midway after the medicines like the wellness form's
    # (decision 15); it reaches the chart only when staff tick it on review.
    'photo': copy.deepcopy(PHOTO_MIDWAY),
    'pages': [
        {
            'title': 'Your language',
            'fields': [_annual(k) for k in ('language', 'language_other', 'interpreter')],
        },
        {
            'title': 'How we work together',
            'intro': base._PARTNERSHIP,
            'fields': [_annual('partnership')],
        },
        {
            'title': 'What matters to you',
            'show_if': VALUE_NOT_TODAY,
            'fields': [_awv('what_matters'), _awv('matters_most')],
        },
        {
            'title': 'Your health',
            'fields': [_awv(k) for k in ('general_health', 'hospital_er', 'hospital_er_detail', 'new_diagnoses',
                                         'other_providers')] + [
                _awv('past_history', show_if=_FIRST),
                _awv('family_history', show_if=_FIRST),
            ],
        },
        {
            'title': 'About you',
            'fields': [_annual(k) for k in (
                'forms_help', 'disability', 'support',
                'caregiver', 'race', 'ethnicity', 'gender_identity', 'sexual_orientation')],
        },
        {
            'title': 'Your medicines',
            'fields': [_awv(k) for k in ('med_review', 'meds_changed', 'meds_changes', 'meds_questions',
                                         'pain_medicine', 'pain_medicine_more')],
        },
        {
            'title': 'Your mood',
            'intro': _MOOD_STEM,
            'fields': [_awv('phq9_%d' % i) for i in range(1, 10)] + [
                _lead(_item(k, l), _GAD_STEM) for k, l in _GAD7_ITEMS[:2]
            ] + [
                _lead(_item(k, l, show_if={'score': 'gad2', 'at_least': 3}), _GAD_STEM) for k, l in _GAD7_ITEMS[2:]
            ],
        },
        {
            'title': 'Habits',
            'fields': [_awv(k) for k in ('exercise_days', 'exercise_minutes', 'tobacco', 'tobacco_quit',
                                         'pack_years', 'quit_year', 'auditc_1', 'auditc_2', 'auditc_3',
                                         'drug_use', 'sleep_hours')],
        },
        {
            'title': 'Home and life',
            'intro': 'Many people have trouble with these. Your answers help us connect you with help '
                     'if you want it.',
            'fields': [
                _awv('housing'), _awv('food_worry'), _awv('food_ran_out'),
                _annual('transportation'), _annual('utilities'), _awv('money_basics'),
                _annual('safety'), _awv('firearms'), _awv('firearms_locked'), _annual('want_help'),
            ],
        },
        {
            'title': 'Screenings',
            'intro': 'A few questions about screening tests you may have had. Your best guess is fine.',
            'fields': [
                {'key': 'colon_screened', 'type': 'yesno', 'required': False, 'show_if': ages(45, 75),
                 'label': 'Have you had a colonoscopy or a stool test for colon cancer?'},
                {'key': 'colon_test', 'type': 'choice', 'required': False,
                 'show_if': {'key': 'colon_screened', 'equals': True},
                 'label': 'Which test did you have most recently?',
                 'options': ['Colonoscopy', 'Stool test, such as FIT or Cologuard', 'CT colonography', 'Not sure']},
                {'key': 'colon_when', 'type': 'choice', 'required': False,
                 'show_if': {'key': 'colon_screened', 'equals': True},
                 'label': 'When was that test?',
                 'options': ['In the past year', '1 to 3 years ago', '3 to 5 years ago', '5 to 10 years ago',
                             'More than 10 years ago']},
                *_where('colon_where', 'Where was that test done?',
                        {'key': 'colon_test', 'any_of': ['Colonoscopy', 'CT colonography', 'Not sure']}),
                *_where('stool_where', 'Where did you get that stool test?',
                        {'key': 'colon_test', 'equals': 'Stool test, such as FIT or Cologuard'}, by_mail=True),
                {'key': 'mammogram_last', 'type': 'choice', 'required': False,
                 'show_if': {'all': [_FEMALE, ages(40, 74)]},
                 'label': 'When was your last mammogram?',
                 'options': ['In the past year', '1 to 2 years ago', 'More than 2 years ago', 'Never', 'Not sure']},
                *_where('mammogram_where', 'Where was your last mammogram done?',
                        {'key': 'mammogram_last',
                         'any_of': ['In the past year', '1 to 2 years ago', 'More than 2 years ago']}),
                {'key': 'hysterectomy', 'type': 'yesno', 'required': False,
                 'show_if': {'all': [_FEMALE, ages(21, 65)]},
                 'label': 'Have you had a hysterectomy that removed your cervix?'},
                {'key': 'cervix_last', 'type': 'choice', 'required': False,
                 'show_if': {'all': [_FEMALE, ages(21, 65), {'not': {'key': 'hysterectomy', 'equals': True}}]},
                 'label': 'When was your last Pap test or HPV test?',
                 'options': ['In the past 3 years', '3 to 5 years ago', 'More than 5 years ago', 'Never',
                             'Not sure']},
                *_where('cervix_where', 'Where was your last Pap or HPV test done?',
                        {'key': 'cervix_last',
                         'any_of': ['In the past 3 years', '3 to 5 years ago', 'More than 5 years ago']},
                        here=True),
                {'key': 'lung_ct_past_year', 'type': 'yesno', 'required': False,
                 'show_if': {'all': [ages(50, 80), {'key': 'pack_years', 'at_least': 20}]},
                 'label': 'Have you had a low-dose CT scan of your lungs in the past year?'},
                *_where('lung_where', 'Where was your lung CT scan done?',
                        {'key': 'lung_ct_past_year', 'equals': True}),
                _awv('eye_last'), _awv('eye_doctor'),
            ],
        },
        {
            'title': 'Planning ahead',
            'fields': [
                _awv('advance_directive'), _awv('advance_directive_copy'), _annual('advance_directive_talk'),
                _awv('code_status_same'), _awv('code_status_thought'),
                # The Medicare form asks who is answering at its start.
                {'key': 'code_status_who', 'type': 'choice', 'required': False,
                 'show_if': {'any': [{'key': 'code_status_same', 'answered': True},
                                     {'key': 'code_status_thought', 'answered': True}]},
                 'label': 'Who answered the question about CPR?',
                 'options': ['Me, the patient', code_status.HELPER]},
                _awv('health_goal'), _awv('health_worry'),
            ],
        },
    ],
    'scoring': [
        _block(AWV, 'phq2'),
        _block(AWV, 'phq9'),
        # No code until the GAD-2 total's LOINC is confirmed (NLM's search
        # found none on 2026-11-30); the GAD-7 total carries 70274-6.
        {'key': 'gad2', 'name': 'GAD-2', 'items': ['gad7_1', 'gad7_2'],
         'bands': [[0, 2, 'negative'], [3, 6, 'positive']],
         'flag_at': 3, 'flag_label': 'GAD-2 positive'},
        _block(FORMS['gad7'], 'gad7'),
        _block(AWV, 'auditc'),
    ],
    'screens': [DEPRESSION_SCREEN],
    'done': 'Thank you. Please hand the iPad back to the front desk.',
}
