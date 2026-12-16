"""The Medicare Annual Wellness Visit questionnaire for the check-in iPad
(2026-11-26, SBR1 PLAN_MEDICARE_AWV_QUESTIONNAIRE_2026-11.md).

The health risk assessment the AWV requires (self-rated health, activities
of daily living, psychosocial and behavioral risks, safety, other providers,
opioid review, cognition), built from the clinic's paper "Annual Health
Questionnaire" and the instruments named in the plan. Owner rulings,
2026-11-25, each load-bearing:

  * **It also counts as the year's PCMH yearly update** for a Medicare
    patient, so it carries every question of the `annual` form under the same
    key and wording (copied from that form here, never retyped;
    `CheckInAwvFormTests.test_every_annual_question_is_carried_unchanged`).
  * **The iPad gives the Mini-Cog**: speaks one of the published word lists,
    checks the repeat, takes the clock drawing, asks for the words back. The
    physician scores the clock and confirms the recall. Dr. Borson's letter
    gives permission for giving it this way (owner, 2026-11-26). Shown while
    `CHECK_IN_MINICOG_ENABLED` is on, the default (context `minicog`).
  * **"What matters most"**: open question first, then up to three choices
    (Patient Priorities Care values, IHI Age-Friendly "What Matters"). A
    topic of its own right after "How we work together" (owner 2026-12-01:
    at the end, the first patients left it blank).
  * **Code status** (owner 2026-12-15, reversing "not asked"): the patient is
    shown what is on file, in plain words, and asked if it is still what they
    want; with nothing that can be shown, whether they have thought about
    CPR. An answer never writes a status (`emr.code_status`).
  * The stretching question sits with the falls
    screen; the core-muscle question is dropped; prayer or meditation stays.
  * **Smoking history** (pack-years, the year they quit) for current and
    former smokers aged 50-80, for lung screening (owner, 2026-11-29; the
    Yearly physical asks the same two questions, `SMOKING_HISTORY`).
  * **A face photo midway**, after "Your medicines" (owner decision 23,
    2026-11-29; `PHOTO_MIDWAY`, iPad build 93): optional, and it reaches the
    chart only when staff tick it on review.

Scored instruments keep their published wording: PHQ-2/PHQ-9, CDC STEADI
"Stay Independent", AUDIT-C, the three-item loneliness scale, the Hunger
Vital Sign. AD8 and HHIE-S are left out until their permissions are known.

**Bump `version` when a question's meaning changes.**
"""
import copy

from emr import check_in_forms as base
from emr import code_status
from emr.check_in_forms import DEPRESSION_SCREEN, LOINC, FORMS, _FREQUENCY, _PHQ9_ITEMS, _item

PATIENT = 'Me, the patient'

CODE_STATUS = [
    {'key': 'code_status_same', 'type': 'choice', 'required': False,
     'show_if': {'key': 'ctx.code_status_shown', 'equals': True},
     'label': 'Our records say this about CPR: {code_status_line}. Is this still what you want?',
     'help': 'CPR means pressing on the chest to restart the heart. Your answer is for your care team to talk '
             'over with you. It does not change your records by itself.',
     'options': [code_status.SAME_YES, code_status.WANTS_CHANGE, code_status.NOT_SURE, code_status.RATHER_TALK],
     'flag_if': {'any_of': [code_status.WANTS_CHANGE, code_status.NOT_SURE, code_status.RATHER_TALK]},
     'flag_label': code_status.FLAG, 'filed_note': code_status.FILED_NOTE},
    {'key': 'code_status_thought', 'type': 'choice', 'required': False,
     'show_if': {'key': 'ctx.code_status_general', 'equals': True},
     'label': 'Have you thought about whether you would want CPR if your heart stopped?',
     'help': 'CPR means pressing on the chest to restart the heart. Your answer is for your care team to talk '
             'over with you. It does not change your records by itself.',
     'options': [code_status.TELL_DOCTOR, code_status.NOT_YET, code_status.RATHER_TALK],
     'flag_if': {'any_of': [code_status.TELL_DOCTOR, code_status.RATHER_TALK]},
     'flag_label': code_status.FLAG, 'filed_note': code_status.FILED_NOTE},
]


def _annual(key, **changes):
    """A question from the yearly update, unchanged unless `changes` add
    display-only keys (show_if, flag_if_hidden...)."""
    for field in base.fields(FORMS['annual']):
        if field['key'] == key:
            found = copy.deepcopy(field)
            found.update(changes)
            return found
    raise KeyError(key)


_MOOD_STEM = 'Over the last 2 weeks, how often have you been bothered by any of the following problems?'
_STATEMENT_STEM = 'Please answer "Yes" or "No" for each statement.'


def _lead(field, text):
    """The topic's lead-in again on a question it belongs to: one question a
    screen, "Feeling tired" means nothing without "Over the last 2 weeks".
    Display only; the iPad shows it under the topic title."""
    field = dict(field)
    field['lead_in'] = text
    return field


def _yes_no_scored(key, label, points, **extra):
    field = {'key': key, 'type': 'choice', 'required': False, 'label': label,
             'options': ['Yes', 'No'], 'scores': [points, 0]}
    field.update(extra)
    return field


def _never_skip(key):
    return {'key': key, 'not_equals': 'Never'}


_STEADI = [
    ('steadi_1', 'I have fallen in the past year.', 2),
    ('steadi_2', 'I use or have been advised to use a cane or walker to get around safely.', 2),
    ('steadi_3', 'Sometimes I feel unsteady when I am walking.', 1),
    ('steadi_4', 'I steady myself by holding onto furniture when walking at home.', 1),
    ('steadi_5', 'I am worried about falling.', 1),
    ('steadi_6', 'I need to push with my hands to stand up from a chair.', 1),
    ('steadi_7', 'I have some trouble stepping up onto a curb.', 1),
    ('steadi_8', 'I often have to rush to the toilet.', 1),
    ('steadi_9', 'I have lost some feeling in my feet.', 1),
    ('steadi_10', 'I take medicine that sometimes makes me feel light-headed or more tired than usual.', 1),
    ('steadi_11', 'I take medicine to help me sleep or improve my mood.', 1),
    ('steadi_12', 'I often feel sad or depressed.', 1),
]

_LONELY = ['Hardly ever', 'Some of the time', 'Often']

_MATTERS = [
    'Being with family and friends',
    'Doing things for myself',
    'Staying in my own home',
    'Hobbies and things I enjoy',
    'Faith or spiritual life',
    'Being comfortable, without pain',
    'Keeping my mind sharp',
    'Living as long as possible',
    'Not being a burden',
    'Driving and getting around',
    'Work or volunteering',
    'Something else',
]

# ---------------------------------------------------------------------------
# The personal value on Check-in (owner 2026-12-10): adults are asked what
# matters most to them once a year, one answer, and at every other visit see
# it back for a one-tap "still true?". The answer files itself when the form
# is sent in (`mobile_api.check_in._record_value`). The context is set at the
# send: `value_page` (18 or older, and switched on), `has_value`, `value_due`
# (none on file, or the last full answer is a year old) and `value_today`
# (answered or confirmed today already).
# ---------------------------------------------------------------------------
VALUE_SOMETHING_ELSE = _MATTERS[-1]
VALUE_STILL_TRUE = 'Yes'
VALUE_CHANGED = 'No, it changed'
_VALUE_TODAY = {'key': 'ctx.value_today', 'equals': True}
# The wellness forms' own "What matters to you" page: not asked again on a
# day the patient already answered or confirmed it (read again as the form
# opens, so an answer on the Check-in before it in the hand-off counts, and
# a skipped one doesn't).
VALUE_NOT_TODAY = {'not': _VALUE_TODAY}
VALUE_PAGE = {
    'title': 'What matters to you',
    'show_if': {'all': [{'key': 'ctx.value_page', 'equals': True}, VALUE_NOT_TODAY]},
    'fields': [
        {'key': 'value_same', 'type': 'choice', 'required': False,
         'show_if': {'all': [{'key': 'ctx.has_value', 'equals': True},
                             {'not': {'key': 'ctx.value_due', 'equals': True}}]},
         'label': 'You told us what matters most to you is \u201c{value_line}\u201d. Is that still true?',
         'options': [VALUE_STILL_TRUE, VALUE_CHANGED]},
        {'key': 'value_pick', 'type': 'choice', 'required': False,
         'show_if': {'any': [{'not': {'key': 'ctx.has_value', 'equals': True}},
                             {'key': 'ctx.value_due', 'equals': True},
                             {'key': 'value_same', 'equals': VALUE_CHANGED}]},
         'label': 'What matters most to you in your life right now?',
         'help': 'Pick the one that fits best.', 'options': list(_MATTERS)},
        {'key': 'value_other', 'type': 'text', 'required': False, 'max_length': 200,
         'show_if': {'key': 'value_pick', 'equals': VALUE_SOMETHING_ELSE},
         'label': 'In your own words, what matters most to you?'},
    ],
}

_ADLS = ['Bathing', 'Getting dressed', 'Eating', 'Using the toilet',
         'Getting in or out of bed or a chair', 'Walking around the house']
_IADLS = ['Shopping', 'Cooking', 'Housework', 'Laundry', 'Using the telephone',
          'Taking medicines the right way', 'Managing money', 'Getting places beyond walking distance']

_HELPED = {'key': 'home_helper', 'equals': True}

# Smoking history for lung screening (owner, 2026-11-29: asked on this form
# and the Yearly physical, of current and former smokers aged 50-80). The
# lung screening rule is 20 or more pack-years, smoking now or quit within 15
# years; the form asks, and the screening module decides.
EVER_SMOKED = ['Yes, every day', 'Yes, some days', 'I used to, but I quit']


def ages(low, high):
    """`ctx.age` from `low` to `high`, both included. An unknown age (a chart
    with no date of birth) shows nothing."""
    return {'all': [{'key': 'ctx.age', 'at_least': low}, {'not': {'key': 'ctx.age', 'at_least': high + 1}}]}


# The diabetic eye exam (2026-12-03, SBR1 PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md):
# asked only of a patient with an active diabetes problem, while the eye
# exam is switched on (`ctx.diabetes`, set at the send). The answer becomes a
# patient-reported eye exam (`emr.screening_check_in`), and the eye doctor's
# name tells staff where to ask for the report. On this form and the Yearly
# physical, under the same keys.
_DIABETES = {'key': 'ctx.diabetes', 'equals': True}

# Check-in asks about hospital stays and changed medicines at every visit,
# so these forms skip those questions when Check-in goes in the same
# hand-off or was filled in today (owner 2026-12-08). Sent without it, they
# still ask.
_NO_CHECKIN = {'not': {'key': 'ctx.checkin_today', 'equals': True}}
EYE_LAST_OPTIONS = ['In the past year', '1 to 2 years ago', 'More than 2 years ago', 'Never', 'Not sure']
EYE_EXAM = [
    {'key': 'eye_last', 'type': 'choice', 'required': False, 'show_if': _DIABETES,
     'label': 'When was your last eye exam with drops in your eyes, or photos of the back of your eyes?',
     'options': list(EYE_LAST_OPTIONS)},
    {'key': 'eye_doctor', 'carry': True, 'type': 'text', 'required': False, 'max_length': 120,
     'show_if': {'all': [_DIABETES, {'key': 'eye_last', 'any_of': EYE_LAST_OPTIONS[:3]}]},
     'label': 'Who is your eye doctor?',
     'help': "The doctor's name or the office's name is enough."},
]


PHOTO_MIDWAY = {
    'required': False,
    'prompt': 'We keep a photo in your chart so everyone here knows you.',
    # About halfway, once the patient is used to the iPad (decision 23).
    'after_topic': 'Your medicines',
}

SMOKING_HISTORY = [
    {'key': 'pack_years', 'type': 'number', 'required': False, 'min': 0, 'max': 200,
     'unit': 'pack-years', 'code': LOINC('8664-5'),
     'show_if': {'all': [ages(50, 80), {'key': 'tobacco', 'any_of': list(EVER_SMOKED)}]},
     'label': 'About how many pack-years have you smoked?',
     'help': 'Packs a day times the number of years you smoked. For example, 1 pack a day for 20 years is 20; '
             'half a pack a day for 30 years is 15. Use 0 if you never smoked cigarettes.'},
    {'key': 'quit_year', 'type': 'number', 'required': False, 'min': 1920, 'max': 2100,
     'code': LOINC('74010-0'),
     'show_if': {'all': [ages(50, 80), {'key': 'tobacco', 'equals': 'I used to, but I quit'}]},
     'label': 'In what year did you quit smoking?',
     'help': 'Your best guess is fine.'},
]

AWV = {
    'key': 'awv',
    # 2: the diabetic eye exam questions (2026-12-03).
    'version': 2,
    'title': 'Medicare wellness',
    'minutes': 15,
    'layout': 'one_per_screen',
    'medicare_only': True,
    # 93: the iPad build that can put the photo midway (2026-11-30).
    'min_app_build': 93,
    # Answering these too would repeat questions this form asks.
    'includes': ['annual', 'phq9'],
    # BCBSM PCMH 9.10 asks for a yearly screen that includes anxiety.
    'suggests': ['gad7'],
    'respondent_key': 'respondent',
    'respondent_patient': PATIENT,
    'intro': 'These questions help us plan your yearly wellness visit. It takes about 15 minutes. '
             'Most questions can be skipped if you would rather not answer, and you can go back at any time.',
    # A face photo for the chart, midway (owner decision 23, 2026-11-29). It
    # reaches the chart only when staff tick it on review.
    'photo': copy.deepcopy(PHOTO_MIDWAY),
    'pages': [
        {
            'title': 'Who is answering',
            'fields': [
                {'key': 'respondent', 'type': 'choice', 'required': True,
                 'label': 'Who is answering these questions?',
                 'options': [PATIENT, 'A family member', 'A caregiver', 'Someone else']},
                {'key': 'respondent_name', 'type': 'text', 'required': False, 'max_length': 120,
                 'show_if': {'key': 'respondent', 'not_equals': PATIENT},
                 'label': 'Your name and how you know the patient'},
            ],
        },
        {
            # Right after who is answering (owner 2026-11-28): language first.
            'title': 'Your language',
            'fields': [_annual(k) for k in ('language', 'language_other', 'interpreter')],
        },
        {
            'title': 'How we work together',
            'intro': base._PARTNERSHIP,
            'fields': [_annual('partnership')],
        },
        {
            # Early, before patients tire (owner 2026-12-01): at the end, after
            # 15-20 minutes, the first patients left them blank. Same place
            # as on the Yearly physical.
            'title': 'What matters to you',
            'show_if': VALUE_NOT_TODAY,
            'fields': [
                {'key': 'what_matters', 'type': 'multiline', 'required': False, 'code': LOINC('81363-4'),
                 'label': 'What matters most to you in your life right now?',
                 'help': 'You can type or tap the microphone and speak.'},
                {'key': 'matters_most', 'type': 'multichoice', 'required': False, 'max_choices': 3,
                 'label': 'Which of these matter most to you? Pick up to three.', 'options': list(_MATTERS)},
            ],
        },
        {
            'title': 'Your health',
            'fields': [
                {'key': 'general_health', 'type': 'choice', 'required': False,
                 'label': 'Would you say that in general your health is:',
                 'options': ['Excellent', 'Very good', 'Good', 'Fair', 'Poor'],
                 'flag_if': {'any_of': ['Poor']}, 'flag_label': 'Rates own health as poor'},
                {'key': 'hospital_er', 'type': 'yesno', 'required': False, 'show_if': _NO_CHECKIN,
                 'label': 'Since your last visit here, have you been in the hospital or an emergency room?',
                 'flag_if': {'equals': True}, 'flag_label': 'Hospital or ER visit since last visit'},
                {'key': 'hospital_er_detail', 'type': 'multiline', 'required': False,
                 'show_if': {'key': 'hospital_er', 'equals': True},
                 'label': 'Where, when, and what for?'},
                {'key': 'new_diagnoses', 'type': 'multiline', 'required': False,
                 'label': 'Have you had any new illnesses, diagnoses or surgeries in the past year that we may not know about?'},
                {'key': 'other_providers', 'type': 'multiline', 'required': False,
                 'label': 'Which other doctors, specialists, therapists, home health agencies or medical supply '
                          'companies take care of you?',
                 'help': 'For example: eye doctor, heart doctor, physical therapy, oxygen company.'},
                {'key': 'past_history', 'type': 'multiline', 'required': False,
                 'show_if': {'key': 'ctx.first_awv', 'equals': True},
                 'label': 'Please list past surgeries and serious illnesses, with the year if you know it.'},
                {'key': 'family_history', 'type': 'multiline', 'required': False,
                 'show_if': {'key': 'ctx.first_awv', 'equals': True},
                 'label': 'Have your parents, brothers, sisters or children had heart disease, stroke, '
                          'cancer, diabetes, dementia or other serious illnesses? Who, and which?'},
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
            'fields': [
                {'key': 'med_review', 'type': 'med_review', 'required': False,
                 'show_if': {'key': 'ctx.has_meds_list', 'equals': True},
                 'label': 'This is the list of medicines we have for you. For each one, tell us if you still '
                          'take it.',
                 'help': 'Tap "Add one" for any medicine, vitamin or supplement that is not on the list.'},
                {'key': 'meds_changed', 'type': 'yesno', 'required': False,
                 'show_if': {'all': [{'not': {'key': 'ctx.has_meds_list', 'equals': True}}, _NO_CHECKIN]},
                 'label': 'Have any of your medicines changed since your last visit?'},
                {'key': 'meds_changes', 'type': 'multiline', 'required': False,
                 'show_if': {'key': 'meds_changed', 'equals': True},
                 'label': 'What changed?', 'help': 'New medicines, stopped medicines, or a different dose.'},
                {'key': 'meds_questions', 'type': 'multiline', 'required': False,
                 'label': 'Do you have any questions about your medicines?'},
                {'key': 'pain_medicine', 'type': 'yesno', 'required': False,
                 'label': 'Do you take a prescription pain medicine such as oxycodone, hydrocodone, morphine '
                          'or tramadol?'},
                {'key': 'pain_medicine_more', 'type': 'yesno', 'required': False,
                 'show_if': {'key': 'pain_medicine', 'equals': True},
                 'label': 'Do you ever take more of it than prescribed, or take it for reasons other than pain?',
                 'flag_if': {'equals': True}, 'flag_label': 'Opioid: takes more than prescribed'},
                {'key': 'drug_use', 'type': 'number', 'required': False, 'min': 0, 'max': 365,
                 'unit': 'times', 'code': LOINC('68524-8'),
                 'label': 'How many times in the past year have you used an illegal drug or used a '
                          'prescription medicine for non-medical reasons?',
                 'help': 'For example, because of the experience or feeling it caused.',
                 'flag_if': {'at_least': 1}, 'flag_label': 'Drug use in the past year'},
            ],
        },
        {
            'title': 'Everyday activities',
            'fields': [
                {'key': 'adl_help', 'type': 'multichoice', 'required': False,
                 'label': 'Do you need help from another person with any of these everyday activities?',
                 'help': 'Choose all that apply. Leave them all unchosen if you need no help.',
                 'options': list(_ADLS),
                 'flag_if': {'any_of': list(_ADLS)}, 'flag_label': 'Needs help with'},
                {'key': 'iadl_help', 'type': 'multichoice', 'required': False,
                 'label': 'Do you need help from another person with any of these household tasks or errands?',
                 'help': 'Choose all that apply. Leave them all unchosen if you need no help.',
                 'options': list(_IADLS),
                 'flag_if': {'any_of': list(_IADLS)}, 'flag_label': 'Needs help with'},
                {'key': 'helper', 'type': 'text', 'required': False, 'max_length': 200,
                 'show_if': {'any': [{'key': 'adl_help', 'answered': True}, {'key': 'iadl_help', 'answered': True}]},
                 'label': 'Who helps you?'},
                {'key': 'help_enough', 'type': 'yesno', 'required': False,
                 'show_if': {'any': [{'key': 'adl_help', 'answered': True}, {'key': 'iadl_help', 'answered': True}]},
                 'label': 'Do you get all the help you need?',
                 'flag_if': {'equals': False}, 'flag_label': 'Not getting the help needed at home'},
            ],
        },
        {
            'title': 'Getting around',
            'intro': _STATEMENT_STEM,
            'fields': [
                _lead(_yes_no_scored(k, label, points, **({'code': LOINC('52552-7')} if k == 'steadi_1' else {})),
                      _STATEMENT_STEM)
                for k, label, points in _STEADI
            ] + [
                {'key': 'stretching_days', 'type': 'number', 'required': False, 'min': 0, 'max': 7,
                 'unit': 'days a week',
                 'label': 'How many days a week do you do stretching or balance exercises (such as tai chi '
                          'or yoga)?'},
                {'key': 'hearing', 'type': 'yesno', 'required': False,
                 'label': 'Do you or your family think you have trouble hearing?',
                 'flag_if': {'equals': True}, 'flag_label': 'Hearing trouble'},
                {'key': 'vision', 'type': 'yesno', 'required': False,
                 'label': 'Do you have trouble seeing, even with glasses?',
                 'flag_if': {'equals': True}, 'flag_label': 'Vision trouble'},
                {'key': 'driving', 'carry': True, 'type': 'choice', 'required': False,
                 'label': 'Do you drive?',
                 'options': ['Yes', 'No, I stopped', 'I have never driven']},
                {'key': 'driving_worry', 'type': 'yesno', 'required': False,
                 'show_if': {'key': 'driving', 'equals': 'Yes'},
                 'label': 'In the past year, have you had a near miss or accident, or has anyone worried about '
                          'your driving?',
                 'flag_if': {'equals': True}, 'flag_label': 'Driving safety'},
                _annual('transportation'),
            ],
        },
        {
            'title': 'Your mood',
            'intro': _MOOD_STEM,
            'fields': [_lead(_item(k, l), _MOOD_STEM) for k, l in _PHQ9_ITEMS[:2]] + [
                _lead(_item(k, l, show_if={'score': 'phq2', 'at_least': 3}), _MOOD_STEM)
                for k, l in _PHQ9_ITEMS[2:8]
            ] + [
                _lead(_item('phq9_9', _PHQ9_ITEMS[8][1], code=LOINC('44260-8'),
                            show_if={'score': 'phq2', 'at_least': 3},
                            urgent_if={'any_of': _FREQUENCY[1:]},
                            urgent_label='PHQ-9 item 9: thoughts of being better off dead or of self-harm — '
                                         'speak with the patient before they leave'),
                      _MOOD_STEM),
                {'key': 'lonely_companionship', 'type': 'choice', 'required': False,
                 'label': 'How often do you feel that you lack companionship?',
                 'options': list(_LONELY), 'scores': [1, 2, 3]},
                {'key': 'lonely_left_out', 'type': 'choice', 'required': False,
                 'label': 'How often do you feel left out?',
                 'options': list(_LONELY), 'scores': [1, 2, 3]},
                {'key': 'lonely_isolated', 'type': 'choice', 'required': False,
                 'label': 'How often do you feel isolated from others?',
                 'options': list(_LONELY), 'scores': [1, 2, 3]},
                {'key': 'prayer_days', 'type': 'number', 'required': False, 'min': 0, 'max': 7,
                 'unit': 'days a week',
                 'label': 'How many days a week do you take time for prayer, meditation or quiet reflection?'},
            ],
        },
        {
            'title': 'Habits',
            'fields': [
                {'key': 'exercise_days', 'type': 'number', 'required': False, 'min': 0, 'max': 7,
                 'unit': 'days a week', 'code': LOINC('89555-7'),
                 'label': 'On average, how many days a week do you do moderate or strenuous exercise, '
                          'like a brisk walk?'},
                {'key': 'exercise_minutes', 'type': 'number', 'required': False, 'min': 0, 'max': 300,
                 'unit': 'minutes',
                 'show_if': {'key': 'exercise_days', 'at_least': 1},
                 'label': 'On those days, for how many minutes, on average?'},
                {'key': 'exercise_learn', 'type': 'yesno', 'required': False,
                 'label': 'Would you like to learn more about exercise that is right for you?'},
                {'key': 'fruit_veg', 'type': 'number', 'required': False, 'min': 0, 'max': 20,
                 'unit': 'servings a day',
                 'label': 'How many servings of fruits and vegetables do you eat on a typical day?'},
                {'key': 'nutrition_questions', 'type': 'yesno', 'required': False,
                 'label': 'Do you have questions about eating well, or your weight?'},
                {'key': 'tobacco', 'type': 'choice', 'required': False, 'code': LOINC('72166-2'),
                 'label': 'Do you smoke cigarettes, cigars or a pipe, chew tobacco, or vape?',
                 'options': ['Yes, every day', 'Yes, some days', 'I used to, but I quit', 'I have never used it'],
                 'flag_if': {'any_of': ['Yes, every day', 'Yes, some days']}, 'flag_label': 'Uses tobacco'},
                {'key': 'tobacco_quit', 'type': 'yesno', 'required': False,
                 'show_if': {'key': 'tobacco', 'any_of': ['Yes, every day', 'Yes, some days']},
                 'label': 'Would you like help to quit?'},
            ] + copy.deepcopy(SMOKING_HISTORY) + [
                {'key': 'auditc_1', 'type': 'choice', 'required': False,
                 'label': 'How often do you have a drink containing alcohol?',
                 'options': ['Never', 'Monthly or less', '2-4 times a month', '2-3 times a week',
                             '4 or more times a week'], 'scores': [0, 1, 2, 3, 4]},
                {'key': 'auditc_2', 'type': 'choice', 'required': False, 'show_if': _never_skip('auditc_1'),
                 # Owner 2026-12-09: "on a typical day" read as every day. Same
                 # choices and scores, so the AUDIT-C score is unchanged.
                 'label': 'On a day when you drink, how many drinks do you usually have?',
                 'help': 'One drink is a 12 oz beer, a 5 oz glass of wine, or 1½ oz of liquor.',
                 'options': ['1 or 2', '3 or 4', '5 or 6', '7 to 9', '10 or more'], 'scores': [0, 1, 2, 3, 4]},
                {'key': 'auditc_3', 'type': 'choice', 'required': False, 'show_if': _never_skip('auditc_1'),
                 'label': 'How often do you have 6 or more drinks at one time?',
                 'options': ['Never', 'Less than monthly', 'Monthly', 'Weekly', 'Daily or almost daily'],
                 'scores': [0, 1, 2, 3, 4]},
                {'key': 'cannabis', 'type': 'choice', 'required': False,
                 'label': 'In the past year, how often have you used marijuana or cannabis?',
                 'options': ['Never', 'Less than monthly', 'Monthly', 'Weekly', 'Daily or almost daily']},
                {'key': 'sleep_hours', 'type': 'number', 'required': False, 'min': 0, 'max': 24,
                 'unit': 'hours', 'label': 'How many hours do you usually sleep at night?'},
                {'key': 'snoring', 'type': 'yesno', 'required': False,
                 'label': 'Has anyone told you that you snore loudly or stop breathing in your sleep?',
                 'flag_if': {'equals': True}, 'flag_label': 'Possible sleep apnea'},
                {'key': 'urine_leak', 'type': 'yesno', 'required': False,
                 'label': 'In the past 6 months, have you leaked urine, even a small amount?'},
                {'key': 'urine_leak_bother', 'type': 'choice', 'required': False,
                 'show_if': {'key': 'urine_leak', 'equals': True},
                 'label': 'How much does it bother you?',
                 'options': ['Not at all', 'A little', 'A medium amount', 'A lot'],
                 'flag_if': {'any_of': ['A medium amount', 'A lot']}, 'flag_label': 'Bothered by urine leakage'},
            ],
        },
        {
            'title': 'Home and life',
            'intro': 'Many people have trouble with these. Your answers help us connect you with help '
                     'if you want it.',
            'fields': [
                {'key': 'home_helper', 'type': 'yesno', 'required': False,
                 'show_if': {'key': 'respondent', 'equals': PATIENT},
                 'label': 'Is someone helping you answer these questions right now?'},
                _annual('housing', code=LOINC('71802-3')),
                _annual('food_worry', code=LOINC('88122-7')),
                {'key': 'food_ran_out', 'type': 'yesno', 'required': False,
                 'label': "In the past 12 months, did the food you bought just not last, and you didn't have "
                          'money to get more?',
                 'flag_if': {'equals': True}, 'flag_label': 'Food'},
                _annual('utilities'),
                {'key': 'money_basics', 'type': 'choice', 'required': False,
                 'label': 'How hard is it for you to pay for the very basics like food, housing, medical care '
                          'and heating?',
                 'options': ['Very hard', 'Somewhat hard', 'Not hard at all'],
                 'flag_if': {'any_of': ['Very hard', 'Somewhat hard']}, 'flag_label': 'Trouble paying for basics'},
                _annual('safety', patient_only=True, show_if={'not': _HELPED},
                        flag_if_hidden={'key': 'home_helper', 'equals': True},
                        flag_if_hidden_label='Ask about safety at home privately (someone was helping answer)'),
                {'key': 'elder_harm', 'type': 'yesno', 'required': False, 'patient_only': True,
                 'show_if': {'not': _HELPED},
                 'label': 'Has anyone close to you taken your money or belongings without asking, made you '
                          'afraid, or failed to help you when you needed it?',
                 'flag_if': {'equals': True}, 'flag_label': 'Possible elder mistreatment'},
                {'key': 'smoke_detector', 'carry': True, 'type': 'yesno', 'required': False,
                 'label': 'Do you have working smoke detectors at home?',
                 'flag_if': {'equals': False}, 'flag_label': 'No working smoke detector'},
                {'key': 'grab_bars', 'carry': True, 'type': 'yesno', 'required': False,
                 'label': 'Do you have grab bars or non-slip mats in your bathroom?'},
                {'key': 'firearms', 'carry': True, 'type': 'yesno', 'required': False,
                 'label': 'Are there guns in your home?'},
                {'key': 'firearms_locked', 'carry': True, 'type': 'yesno', 'required': False,
                 'show_if': {'key': 'firearms', 'equals': True},
                 'label': 'Are they stored locked and unloaded?',
                 'flag_if': {'equals': False}, 'flag_label': 'Guns not stored locked'},
                _annual('want_help'),
            ],
        },
        {
            'title': 'Your eyes',
            'show_if': _DIABETES,
            'fields': [copy.deepcopy(f) for f in EYE_EXAM],
        },
        {
            'title': 'Planning ahead',
            'fields': [
                _annual('advance_directive', code=LOINC('75320-2')),
                _annual('advance_directive_copy'),
                {'key': 'patient_advocate', 'type': 'choice', 'required': False,
                 'label': 'Have you named a patient advocate (someone to make medical decisions for you if '
                          'you cannot)?', 'options': ['Yes', 'No', 'Not sure']},
                {'key': 'mi_post', 'carry': True, 'type': 'choice', 'required': False,
                 'label': 'Do you have a MI-POST form (a medical order about life-sustaining treatment)?',
                 'options': ['Yes', 'No', 'Not sure']},
                _annual('advance_directive_talk'),
                *copy.deepcopy(CODE_STATUS),
                _annual('health_goal', code=LOINC('87528-6')),
                {'key': 'health_worry', 'type': 'multiline', 'required': False,
                 'label': 'What worries you most about your health?'},
            ],
        },
        {
            'title': 'Memory',
            'patient_only': True,
            'show_if': {'key': 'ctx.minicog', 'equals': True},
            'intro': 'Please put down anything you are holding, and make sure no one helps you with this part.',
            'fields': [
                {'key': 'memory_change', 'type': 'yesno', 'required': False,
                 'label': 'Has your memory or thinking changed in the past year?',
                 'flag_if': {'equals': True}, 'flag_label': 'Reports memory change'},
                {'key': 'minicog_register', 'type': 'word_registration', 'required': False,
                 'label': 'Listen to three words, then say them back.'},
                {'key': 'minicog_clock', 'type': 'drawing', 'required': False,
                 'label': 'Draw a clock. Put in all the numbers, then set the hands to 10 past 11.',
                 'help': 'Use your finger or the pencil inside the circle.', 'time_limit_seconds': 180},
                {'key': 'minicog_recall', 'type': 'word_recall', 'required': False,
                 'label': 'What were the three words?',
                 'help': 'Say them, or type them.'},
            ],
        },
        {
            'title': 'Memory',
            'show_if': {'key': 'respondent', 'not_equals': PATIENT},
            'fields': [
                {'key': 'informant_memory', 'type': 'yesno', 'required': False,
                 'label': "In the past year, have you noticed changes in the patient's memory or thinking?",
                 'flag_if': {'equals': True}, 'flag_label': 'Family or caregiver notices memory change'},
                {'key': 'informant_memory_detail', 'type': 'multiline', 'required': False,
                 'show_if': {'key': 'informant_memory', 'equals': True},
                 'label': 'What have you noticed?'},
            ],
        },
    ],
    'scoring': [
        {'key': 'phq2', 'name': 'PHQ-2', 'items': ['phq9_1', 'phq9_2'],
         'bands': [[0, 2, 'negative'], [3, 6, 'positive']],
         'flag_at': 3, 'flag_label': 'PHQ-2 positive', 'code': LOINC('55758-7')},
        {'key': 'phq9', 'name': 'PHQ-9', 'items': [k for k, _ in _PHQ9_ITEMS],
         'bands': [[0, 4, 'minimal'], [5, 9, 'mild'], [10, 14, 'moderate'],
                   [15, 19, 'moderately severe'], [20, 27, 'severe']],
         'flag_at': 10, 'flag_label': 'PHQ-9 depression score', 'code': LOINC('44261-6')},
        {'key': 'steadi', 'name': 'STEADI Stay Independent', 'items': [k for k, _, _ in _STEADI],
         'bands': [[0, 3, 'lower risk'], [4, 14, 'at risk of falling']],
         'flag_at': 4, 'flag_label': 'Fall risk (STEADI)', 'code': LOINC('97885-8')},
        {'key': 'auditc', 'name': 'AUDIT-C', 'items': ['auditc_1', 'auditc_2', 'auditc_3'],
         'hidden_counts_zero': True, 'flag_at': 3, 'flag_at_by_sex': {'male': 4},
         'flag_label': 'AUDIT-C positive', 'code': LOINC('75626-2')},
        {'key': 'loneliness', 'name': 'Loneliness (3-item)',
         'items': ['lonely_companionship', 'lonely_left_out', 'lonely_isolated'],
         'bands': [[3, 5, 'not lonely'], [6, 9, 'lonely']],
         'flag_at': 6, 'flag_label': 'Lonely', 'code': LOINC('106421-1')},
    ],
    'screens': [DEPRESSION_SCREEN],
    'done': 'Thank you. Please hand the iPad back to the front desk.',
}
