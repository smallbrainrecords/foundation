"""The forms a check-in iPad can show (2026-11-17).

A form is plain data: the iPad draws whatever it is sent, so a question can
change here without an app build. Every submission records the form's key
and version, so an old answer is always read against the questions that
were asked. **Bump `version` whenever a question's meaning changes.**

Shape (also what the iPad receives):

    key, version, title
    intro            text on the first screen after the date-of-birth check
    photo            None, or {"required": bool, "prompt": str} — the iPad's
                     hands-free photo step, first; with "after_topic": <a
                     page title> it comes after that topic instead
                     (2026-11-30, one_per_screen forms only; iPad build 93)
    pages            [{"title": str, "fields": [field, ...]}]
    done             text on the last screen

A field:

    key              answer key; stable across versions where the meaning is
    type             text | multiline | phone | email | choice | multichoice
                     | yesno | date | agree (a box the patient ticks; when
                     required, only a tick answers it)
    label            the question
    help             optional smaller text under it
    required         must be answered (when shown)
    options          for choice / multichoice
    show_if          {"key": <other field>, "equals": <value>}: shown only
                     then; a hidden field's answer is dropped
    prefill          "phone" | "email": the chart's current value is offered
                     for the patient to confirm or change
    max_length       for the text kinds (default 2000; phone 20, email 254)
    flag_if          {"equals": <value>} or {"any_of": [options]}: an answer
                     the care team should follow up on (PCMH 10.5 — support
                     staff alert the team). The Mac's review and the filed
                     document list these first. `flag_label` names the need.

    urgent_if        like flag_if, for an answer someone must act on before the
                     patient leaves (PHQ-9 item 9). `urgent_label` names it.
    scores           for choice fields in a scored instrument: one number per
                     option, in order.

A page may carry `intro`: text shown under its title (the partnership
summary, for one).

A form may carry `scoring`: [{key, name, items: [field keys], bands:
[[low, high, label]], flag_at, flag_label}] — a total is reported only when
every item is answered; a total at or above `flag_at` is flagged.

Who a form is for (2026-11-30): `medicare_only` (the Medicare wellness form)
or `non_medicare_only` with `min_age` (the Yearly physical: adults not on
Medicare). The Mac's Check-In list offers a form by these, and the send
refuses one that breaks them (`form_conflict`, `form_not_for_medicare`,
`form_not_for_age`). `includes` names forms whose questions a form already
asks, so they aren't sent with it.

Owner decisions still open (PLAN_IPAD_CHECK_IN_2026-11.md): which questions
the clinic wants. These two forms are the starting point.

**The Mac's Help window lists every question of every form from here**
(2026-12-05, `emr.check_in_form_help`, route `GET /api/checkin/form-questions`),
read each time Help opens, so changing a question needs nothing else. A form
that starts using a new field type, rule, `ctx.*` key, placeholder, prefill
kind, format or attribute needs words in `check_in_form_help` first:
`CheckInFormHelpCoverageTests` fails, naming it, until it has them.
"""
import copy
import datetime
import re

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from emr.storable import storable_text

FIELD_TYPES = ('text', 'multiline', 'phone', 'email', 'choice', 'multichoice', 'yesno', 'date', 'agree',
               'number', 'drawing', 'med_review', 'word_registration', 'word_recall',
               # Registration (2026-12-03, SBR1 PLAN_REGISTRATION_FORMS_2026-12.md; iPad build 95):
               #   consent     a document the patient reads (`summary`, and `document_text`
               #               behind "Read the full text") and answers with one of `options`
               #               (the first agrees; the last asks to talk to staff first)
               #   signature   drawn once per hand-off, adopted with one tap on each
               #               later signature; uploaded like a drawing, answered with its ref
               #   card_photo  a card or ID photographed with either camera, uploaded
               #               like a drawing; answered {"ref", "barcode"?}, where `barcode`
               #               is what the iPad read from an ID's PDF417 (never the number)
               'consent', 'signature', 'card_photo')

# The registration forms' images go through the drawing upload route.
IMAGE_TYPES = ('drawing', 'signature', 'card_photo')

CONSENT_OPTIONS = ['I agree', "I'd like to talk to staff first"]

# What the iPad may send from an ID's barcode (AAMVA fields). Never the
# license number: Small Brain keeps no list of license numbers.
BARCODE_KEYS = ('first_name', 'last_name', 'date_of_birth', 'street', 'city', 'state', 'zip',
                'expires_on', 'issuing_state')

US_STATES = ('AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'DC', 'FL', 'GA', 'HI', 'ID', 'IL', 'IN', 'IA',
             'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH', 'NJ', 'NM',
             'NY', 'NC', 'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT', 'VT', 'VA', 'WA',
             'WV', 'WI', 'WY', 'PR', 'VI', 'GU', 'AS', 'MP', 'AA', 'AE', 'AP')

# A Medicare Beneficiary Identifier: 11 characters, never S, L, O, I, B or Z.
_MBI_LETTER = '[AC-HJKMNP-RT-Y]'
_MBI = re.compile('^[1-9]%s[%s0-9][0-9]%s[%s0-9][0-9]%s%s[0-9][0-9]$' % (
    _MBI_LETTER, _MBI_LETTER[1:-1], _MBI_LETTER, _MBI_LETTER[1:-1], _MBI_LETTER, _MBI_LETTER))


def mbi_ok(value):
    return bool(_MBI.match(re.sub(r'[\s-]', '', str(value or '')).upper()))


# A Medicare number from a card issued before 2018: the Health Insurance Claim
# Number, the Social Security number and a one- or two-character letter code
# (123456789A). Medicare replaced them with MBIs in 2018-2019 and has refused
# them on claims since 2020, but patients still carry the old cards and type
# what they show. The iPad takes one, and staff are asked to look up the
# current number (registration._old_medicare_number); a staff edit still needs
# an MBI. Old Railroad Retirement Board numbers (letters and six or nine
# digits, MA123456) are NOT taken: that shape is also an ordinary plan's
# member ID ("PH 900 412"), so the check would stop catching another card's
# number typed in the Medicare box.
_OLD_HICN = re.compile(r'^[0-9]{9}[A-Z][A-Z0-9]?$')


def old_medicare_number(value):
    return bool(_OLD_HICN.match(re.sub(r'[\s-]', '', str(value or '')).upper()))


# What a patient types when they can't answer: "Not with me", "n/a", "?".
# Taken as no answer (2026-12-07: a patient with no card typed "Not with me"
# into the required plan and number boxes, and it was saved as his insurance).
_FILLER = re.compile(
    r"^(n/?a|none|no|nope|unknown|not sure|unsure|idk|i don't know|don't know|no idea|not with me|"
    r"i don't have it( with me)?|don't have it( with me)?|don't have( one)?|not here|at home|home|"
    r"left it at home|it's at home|forgot( it)?|i forgot( it)?|no card|card at home|\?+|-+|x+|\.+)$")


def filler_answer(value):
    text = re.sub(r'\s+', ' ', str(value or '').replace('\u2019', "'").strip().lower()).strip(' .!')
    return text == '' or bool(_FILLER.match(text))


def member_id_given(value):
    """A member ID worth keeping: not filler, and with a digit in it (every
    plan's member IDs have digits; "thme", the last four of "Not with me",
    does not)."""
    return not filler_answer(value) and any(ch.isdigit() for ch in str(value))


def normalize_zip(raw):
    """"49431" or "49431-1234" from five or nine digits, else None."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if len(digits) == 5:
        return digits
    if len(digits) == 9:
        return '%s-%s' % (digits[:5], digits[5:])
    return None

_DEFAULT_MAX = {'phone': 20, 'email': 254}


def LOINC(code):
    return {'system': 'LOINC', 'code': code}


def SNOMED(code):
    return {'system': 'SNOMEDCT', 'code': code}


# How CMS2 (depression screening and follow-up, v16) counts a screen: the
# assessment code with a positive or negative finding (2027 spec, read
# 2026-11-25). The first block in `from` that has a total decides.
DEPRESSION_SCREEN = {
    'key': 'depression_screen', 'name': 'Depression screen',
    'code': LOINC('73832-8'),
    'from': [['phq9', 10], ['phq2', 3]],
    'positive': SNOMED('428181000124104'), 'negative': SNOMED('428171000124102'),
}

FORMS = {
    'checkin': {
        'key': 'checkin',
        'version': 2,
        'visit_pages': True,
        'visit_min_app_build': 95,  # card pictures; only while registration is on
        'title': 'Check-in',
        'intro': 'A few questions before your visit. It takes about two minutes.',
        'photo': {
            'required': False,
            'prompt': 'We keep a photo in your chart so everyone here knows you.',
        },
        'pages': [
            {
                'title': "Today's visit",
                'fields': [
                    {'key': 'reason', 'type': 'multiline', 'required': True,
                     'label': 'What brings you in today?'},
                ],
            },
            {
                'title': 'How we reach you',
                'fields': [
                    {'key': 'phone', 'type': 'phone', 'required': False, 'prefill': 'phone',
                     'label': 'Best phone number'},
                    {'key': 'email', 'type': 'email', 'required': False, 'prefill': 'email',
                     'label': 'Email address'},
                ],
            },
            {
                'title': 'Medicines and allergies',
                'fields': [
                    {'key': 'meds_changed', 'type': 'yesno', 'required': True,
                     'label': 'Have any of your medicines changed since your last visit?'},
                    {'key': 'meds_changes', 'type': 'multiline', 'required': False,
                     'show_if': {'key': 'meds_changed', 'equals': True},
                     'label': 'What changed?',
                     'help': 'New medicines, stopped medicines, or a different dose.'},
                    {'key': 'new_allergies', 'type': 'yesno', 'required': True,
                     'label': 'Do you have any new allergies?'},
                    {'key': 'allergies_detail', 'type': 'multiline', 'required': False,
                     'show_if': {'key': 'new_allergies', 'equals': True},
                     'label': 'What are you allergic to, and what happens?'},
                ],
            },
            {
                'title': 'Anything else',
                'fields': [
                    {'key': 'other', 'type': 'multiline', 'required': False,
                     'label': 'Is there anything else you want the doctor to know today?'},
                ],
            },
        ],
        'done': 'Thank you. Please hand the iPad back to the front desk.',
    },
    'photo': {
        'key': 'photo',
        'version': 1,
        'title': 'Photo for your chart',
        'intro': '',
        'photo': {
            'required': True,
            'prompt': 'We keep a photo in your chart so everyone here knows you.',
        },
        'pages': [],
        'done': 'Thank you. Please hand the iPad back to the front desk.',
    },
}

# The annual PCMH form (2026-11-17). Built from the BCBSM PGIP PCMH and
# PCMH-N Interpretive Guidelines 2018-2019, the newest edition read:
#   1.x   Patient-Provider Partnership — discussed with each patient, the date
#         tracked, repeated at least every 2-3 years (the "How we work
#         together" page; the Mac shows when this form was last done).
#   2.20  Registry demographics that let the practice find disparities:
#         preferred language, social support, disability, health literacy,
#         social determinants (housing, transportation, food, violence).
#   2.21  Gender identity and sexual orientation.
#   4.x   Advance care planning tracked and offered.
#   10.5  An intake form or screening tool for social determinants of health,
#         then a conversation about community resources; staff alert the team.
#   11.7  Every patient, well patients included, is asked about a health goal.
# Checked again against BCBSM's Commercial HMO Quality Improvement Program
# Description 2026 (p. 61), which lists 2.20, 2.21, 2.25 (transportation,
# housing, interpersonal violence, food), 2.26 (social-needs data shared
# electronically with MiCMT — not done here; the answers are kept as
# structured data on the session so a feed can be built), 5.9 (interpreters),
# 5.10 (forms in every language spoken by 5% of established patients, at a
# plain reading level — this form is English only for now) and 10.6.
# **Language comes first** (owner 2026-11-28): the preferred-language and
# interpreter questions open the form (the wellness form: right after "Who
# is answering"), so a patient who would rather use another language says so
# before the long questions, not halfway through.
# Depression screening is NOT here: the guidelines name PHQ-2/9 only as an
# example tool, and the owner took PHQ-2 out of the product (2026-06-14).
# **The partnership text describes practice policy (after-hours calls, test
# results) and must be checked by the owner before this form is used.**
_PARTNERSHIP = (
    "Our practice is a Patient-Centered Medical Home. Your doctor and care team get to know you "
    "and coordinate all of your care, including care from specialists and hospitals.\n\n"
    "What we do: listen to you and make a plan with you; keep track of your tests and tell you the "
    "results; help you get the care you need, including help in the community.\n\n"
    "What we ask of you: tell us about all of your medicines and other doctors; bring your "
    "questions; tell us if the plan isn't working for you; call us first when you have a "
    "problem, unless it is an emergency."
)

_NEED_OPTIONS = ['Food', 'Housing', 'Transportation', 'Paying for medicine',
                 'Utilities (heat, electricity, water)', 'Loneliness or stress', 'Caring for someone']

FORMS['annual'] = {
    'key': 'annual',
    'version': 1,
    'title': 'Yearly update',
    'intro': 'Once a year we ask a few more questions so we can care for you well. '
             'It takes about five minutes. You can skip any question you would rather not answer.',
    'photo': None,
    'pages': [
        {
            'title': 'Your language',
            'fields': [
                {'key': 'language', 'carry': True, 'type': 'choice', 'required': False,
                 'label': 'What language do you prefer for your health care?',
                 'options': ['English', 'Spanish', 'Arabic', 'American Sign Language', 'Other']},
                {'key': 'language_other', 'carry': True, 'type': 'text', 'required': False,
                 'show_if': {'key': 'language', 'equals': 'Other'},
                 'label': 'Which language?', 'max_length': 80},
                {'key': 'interpreter', 'carry': True, 'type': 'yesno', 'required': False,
                 'label': 'Would you like an interpreter at your visits?',
                 'flag_if': {'equals': True}, 'flag_label': 'Wants an interpreter'},
            ],
        },
        {
            'title': 'How we work together',
            'intro': _PARTNERSHIP,
            'fields': [
                {'key': 'partnership', 'type': 'agree', 'required': True,
                 'label': 'I have read how we work together.'},
            ],
        },
        {
            'title': 'About you',
            'fields': [
                {'key': 'forms_help', 'type': 'choice', 'required': False,
                 'label': 'How sure are you about filling out medical forms by yourself?',
                 'options': ['Very sure', 'Somewhat sure', 'A little sure', 'Not sure at all'],
                 'flag_if': {'any_of': ['A little sure', 'Not sure at all']},
                 'flag_label': 'May need help with forms (health literacy)'},
                {'key': 'disability', 'carry': True, 'type': 'yesno', 'required': False,
                 'label': 'Do you have a disability that makes it hard to do everyday activities?'},
                {'key': 'support', 'type': 'yesno', 'required': False,
                 'label': 'Do you have someone you can count on to help you if you are sick?',
                 'flag_if': {'equals': False}, 'flag_label': 'No one to help when sick'},
                {'key': 'caregiver', 'carry': True, 'type': 'yesno', 'required': False,
                 'label': 'Do you take care of someone with an illness or disability?'},
                {'key': 'race', 'carry': True, 'type': 'multichoice', 'required': False,
                 'label': 'What is your race? (Choose all that apply)',
                 'options': ['American Indian or Alaska Native', 'Asian', 'Black or African American',
                             'Middle Eastern or North African', 'Native Hawaiian or Pacific Islander',
                             'White', 'Another race', 'Prefer not to say']},
                {'key': 'ethnicity', 'carry': True, 'type': 'choice', 'required': False,
                 'label': 'Are you Hispanic or Latino?',
                 'options': ['Yes', 'No', 'Prefer not to say']},
                {'key': 'gender_identity', 'type': 'choice', 'required': False,
                 'label': 'What is your gender identity?',
                 'options': ['Woman', 'Man', 'Transgender woman', 'Transgender man', 'Nonbinary',
                             'Another identity', 'Prefer not to say']},
                {'key': 'sexual_orientation', 'type': 'choice', 'required': False,
                 'label': 'What is your sexual orientation?',
                 'options': ['Straight', 'Gay or lesbian', 'Bisexual', 'Another orientation',
                             'Prefer not to say']},
            ],
        },
        {
            'title': 'Things that affect your health',
            'intro': 'Many people have trouble with these. Your answers help us connect you with help '
                     'if you want it.',
            'fields': [
                {'key': 'housing', 'type': 'choice', 'required': False,
                 'label': 'What is your living situation today?',
                 'options': ['I have a steady place to live',
                             'I have a place to live today, but I am worried about losing it',
                             'I do not have a steady place to live'],
                 'flag_if': {'any_of': ['I have a place to live today, but I am worried about losing it',
                                        'I do not have a steady place to live']},
                 'flag_label': 'Housing'},
                {'key': 'food_worry', 'type': 'yesno', 'required': False,
                 'label': 'In the past 12 months, did you worry that your food would run out before you '
                          'had money to buy more?',
                 'flag_if': {'equals': True}, 'flag_label': 'Food'},
                {'key': 'transportation', 'type': 'yesno', 'required': False,
                 'label': 'In the past 12 months, has a lack of transportation kept you from medical '
                          'appointments, work, or getting things you need?',
                 'flag_if': {'equals': True}, 'flag_label': 'Transportation'},
                {'key': 'utilities', 'type': 'yesno', 'required': False,
                 'label': 'In the past 12 months, has the electric, gas, oil, or water company threatened '
                          'to shut off services in your home?',
                 'flag_if': {'equals': True}, 'flag_label': 'Utilities'},
                {'key': 'safety', 'type': 'yesno', 'required': False,
                 'label': 'Do you ever feel unsafe at home, or has anyone hurt or threatened you?',
                 'flag_if': {'equals': True}, 'flag_label': 'Safety at home'},
                {'key': 'want_help', 'type': 'multichoice', 'required': False,
                 'label': 'Would you like information about help with any of these?',
                 'options': _NEED_OPTIONS,
                 'flag_if': {'any_of': _NEED_OPTIONS}, 'flag_label': 'Asked for help with'},
            ],
        },
        {
            'title': 'Planning ahead',
            'fields': [
                {'key': 'advance_directive', 'carry': True, 'type': 'choice', 'required': False,
                 'label': 'Do you have an advance directive or living will (written wishes about your '
                          'care if you could not speak for yourself)?',
                 'options': ['Yes', 'No', 'Not sure']},
                {'key': 'advance_directive_copy', 'carry': True, 'type': 'yesno', 'required': False,
                 'show_if': {'key': 'advance_directive', 'equals': 'Yes'},
                 'label': 'Do we have a copy?', 'flag_if': {'equals': False},
                 'flag_label': 'Has an advance directive we may not have a copy of'},
                {'key': 'advance_directive_talk', 'type': 'yesno', 'required': False,
                 'label': 'Would you like to talk with us about planning for your future care?',
                 'flag_if': {'equals': True}, 'flag_label': 'Wants to talk about advance care planning'},
                {'key': 'health_goal', 'type': 'multiline', 'required': False,
                 'label': 'What is one thing you would like to do for your health this year?',
                 'help': 'For example: walk more, sleep better, quit smoking, eat more vegetables.'},
            ],
        },
    ],
    'done': 'Thank you. Please hand the iPad back to the front desk.',
}

# Behavioral health screens (2026-11-17, owner: "add all the required pcmh
# forms"). BCBSM PCMH registry capabilities name PHQ-2/9 and GAD as example
# tools, and the 2026 Quality Improvement Program Description lists
# Depression Screening and Follow-Up among reported measures. PHQ-9 and GAD-7
# are free to reproduce; their wording must not be edited. The scores live on
# the session and the filed document only: no observation is written (the
# app's sync deliberately drops PHQ observations, 2026-06-14).
_FREQUENCY = ['Not at all', 'Several days', 'More than half the days', 'Nearly every day']
_FREQUENCY_SCORES = [0, 1, 2, 3]


def _item(key, label, **extra):
    field = {'key': key, 'type': 'choice', 'required': True, 'label': label,
             'options': list(_FREQUENCY), 'scores': list(_FREQUENCY_SCORES)}
    field.update(extra)
    return field


_PHQ9_ITEMS = [
    ('phq9_1', 'Little interest or pleasure in doing things'),
    ('phq9_2', 'Feeling down, depressed, or hopeless'),
    ('phq9_3', 'Trouble falling or staying asleep, or sleeping too much'),
    ('phq9_4', 'Feeling tired or having little energy'),
    ('phq9_5', 'Poor appetite or overeating'),
    ('phq9_6', 'Feeling bad about yourself — or that you are a failure or have let yourself or your family down'),
    ('phq9_7', 'Trouble concentrating on things, such as reading the newspaper or watching television'),
    ('phq9_8', 'Moving or speaking so slowly that other people could have noticed? Or the opposite — '
               'being so fidgety or restless that you have been moving around a lot more than usual'),
    ('phq9_9', 'Thoughts that you would be better off dead or of hurting yourself in some way'),
]

FORMS['phq9'] = {
    'key': 'phq9',
    'version': 1,
    'title': 'Depression screening (PHQ-9)',
    'intro': 'Over the last 2 weeks, how often have you been bothered by any of the following problems?',
    'photo': None,
    'pages': [
        {'title': 'Over the last 2 weeks',
         'intro': 'How often have you been bothered by any of the following problems?',
         'fields': [_item(k, l) for k, l in _PHQ9_ITEMS[:5]]},
        {'title': 'Over the last 2 weeks',
         'intro': 'How often have you been bothered by any of the following problems?',
         'fields': [_item(k, l) for k, l in _PHQ9_ITEMS[5:8]] + [
             _item('phq9_9', _PHQ9_ITEMS[8][1], code=LOINC('44260-8'),
                   urgent_if={'any_of': _FREQUENCY[1:]},
                   urgent_label='PHQ-9 item 9: thoughts of being better off dead or of self-harm — '
                                'speak with the patient before they leave'),
             {'key': 'phq9_difficulty', 'type': 'choice', 'required': False,
              'label': 'If you checked off any problems, how difficult have these problems made it for you '
                       'to do your work, take care of things at home, or get along with other people?',
              'options': ['Not difficult at all', 'Somewhat difficult', 'Very difficult',
                          'Extremely difficult']},
         ]},
    ],
    'scoring': [
        {'key': 'phq2', 'name': 'PHQ-2', 'items': ['phq9_1', 'phq9_2'],
         'bands': [[0, 2, 'negative'], [3, 6, 'positive']],
         'flag_at': 3, 'flag_label': 'PHQ-2 positive', 'code': LOINC('55758-7')},
        {'key': 'phq9', 'name': 'PHQ-9', 'items': [k for k, _ in _PHQ9_ITEMS],
         'bands': [[0, 4, 'minimal'], [5, 9, 'mild'], [10, 14, 'moderate'],
                   [15, 19, 'moderately severe'], [20, 27, 'severe']],
         'flag_at': 10, 'flag_label': 'PHQ-9 depression score', 'code': LOINC('44261-6')},
    ],
    'screens': [DEPRESSION_SCREEN],
    'done': 'Thank you. Please hand the iPad back to the front desk.',
}

_GAD7_ITEMS = [
    ('gad7_1', 'Feeling nervous, anxious, or on edge'),
    ('gad7_2', 'Not being able to stop or control worrying'),
    ('gad7_3', 'Worrying too much about different things'),
    ('gad7_4', 'Trouble relaxing'),
    ('gad7_5', 'Being so restless that it is hard to sit still'),
    ('gad7_6', 'Becoming easily annoyed or irritable'),
    ('gad7_7', 'Feeling afraid, as if something awful might happen'),
]

FORMS['gad7'] = {
    'key': 'gad7',
    'version': 1,
    'title': 'Anxiety screening (GAD-7)',
    'intro': 'Over the last 2 weeks, how often have you been bothered by the following problems?',
    'photo': None,
    'pages': [
        {'title': 'Over the last 2 weeks',
         'intro': 'How often have you been bothered by the following problems?',
         'fields': [_item(k, l) for k, l in _GAD7_ITEMS] + [
             {'key': 'gad7_difficulty', 'type': 'choice', 'required': False,
              'label': 'If you checked off any problems, how difficult have these made it for you to do '
                       'your work, take care of things at home, or get along with other people?',
              'options': ['Not difficult at all', 'Somewhat difficult', 'Very difficult',
                          'Extremely difficult']},
         ]},
    ],
    'scoring': [
        {'key': 'gad7', 'name': 'GAD-7', 'items': [k for k, _ in _GAD7_ITEMS],
         'bands': [[0, 4, 'minimal'], [5, 9, 'mild'], [10, 14, 'moderate'], [15, 21, 'severe']],
         'flag_at': 10, 'flag_label': 'GAD-7 anxiety score', 'code': LOINC('70274-6')},
    ],
    'done': 'Thank you. Please hand the iPad back to the front desk.',
}


FORM_ORDER = ('coverage', 'registration', 'emergency_contacts', 'advocate', 'minor_family', 'sharing',
              'records_from_others', 'checkin', 'annual',
              'awv', 'physical', 'phq9', 'gad7', 'photo', 'release', 'teen_private')

# The Mini-Cog's published word lists (standardized form v. 01.19.16). A
# repeat test uses a different list; the version is recorded with the score.
MINICOG_WORD_LISTS = {
    1: ['banana', 'sunrise', 'chair'],
    2: ['leader', 'season', 'table'],
    3: ['village', 'kitchen', 'baby'],
    4: ['river', 'nation', 'finger'],
    5: ['captain', 'garden', 'picture'],
    6: ['daughter', 'heaven', 'mountain'],
}

MED_STATUSES = {
    'taking': 'Still taking',
    'stopped': 'Stopped',
    'not_sure': 'Not sure',
    'question': 'Has a question',
}


def form(key):
    """A deep copy of the form, or None."""
    found = FORMS.get(key)
    return copy.deepcopy(found) if found else None


def summaries():
    return [{'key': k, 'title': FORMS[k]['title'], 'version': FORMS[k]['version'],
             'photo': FORMS[k]['photo'] is not None,
             'questions': sum(len(p['fields']) for p in FORMS[k]['pages']),
             'minutes': FORMS[k].get('minutes'),
             'includes': list(FORMS[k].get('includes', [])),
             'suggests': list(FORMS[k].get('suggests', [])),
             'min_app_build': FORMS[k].get('min_app_build'),
             'medicare_only': bool(FORMS[k].get('medicare_only')),
             'non_medicare_only': bool(FORMS[k].get('non_medicare_only')),
             'min_age': FORMS[k].get('min_age'),
             # Registration (2026-12-03): who the form is for and what it needs.
             'max_age': FORMS[k].get('max_age'),
             'minor_only': bool(FORMS[k].get('minor_only')),
             'adult_only': bool(FORMS[k].get('adult_only')),
             'registration': bool(FORMS[k].get('registration')),
             'needs_recipient': bool(FORMS[k].get('needs_recipient')),
             'private': bool(FORMS[k].get('private'))}
            for k in FORM_ORDER if k in FORMS]


class _Facts(dict):
    """Missing facts read as empty, never as a KeyError or a "{name}" left
    on screen."""
    def __missing__(self, key):
        return ''


def _fill(text, facts):
    if not isinstance(text, str) or '{' not in text:
        return text
    try:
        return text.format_map(facts)
    except (ValueError, IndexError, AttributeError):
        return text


def personalize(definition, facts):
    """The form as this patient sees it (2026-12-03): "{first_name}",
    "{coverage_line}", the practice's phone numbers and the like filled in
    from `facts` (computed when the form is sent and kept with the session),
    and a field's `options_from` list put into its `options`. Facts never
    change a key, a rule or a type, so answers are checked the same way.
    The practice's numbers come from a server setting, never from this
    public repository."""
    if definition is None:
        return None
    if not facts:
        return definition
    facts = _Facts(facts)
    out = copy.deepcopy(definition)
    for name in ('title', 'intro', 'done'):
        out[name] = _fill(out.get(name), facts)
    for page in out['pages']:
        page['title'] = _fill(page.get('title'), facts)
        if page.get('intro'):
            page['intro'] = _fill(page['intro'], facts)
        for field in page['fields']:
            for name in ('label', 'help', 'summary', 'document_text', 'lead_in'):
                if field.get(name):
                    field[name] = _fill(field[name], facts)
            if 'help' in field and not str(field['help'] or '').strip():
                # A help line that is only a fact this chart doesn't have (no
                # card of that kind on file, 2026-12-11): left out, not shown blank.
                del field['help']
            if field.get('options_from'):
                field['options'] = [str(o) for o in facts.get(field['options_from']) or []] + \
                    list(field.get('options_tail') or [])
            elif field.get('options'):
                field['options'] = [_fill(o, facts) for o in field['options']]
    return out


def fields(definition):
    return [f for page in definition['pages'] for f in page['fields']]


# ---------------------------------------------------------------------------
# Which questions are shown
# ---------------------------------------------------------------------------
#
# A rule (`show_if` on a field or a page):
#   {"key": k, "equals": v}          the answer is v
#   {"key": k, "not_equals": v}      answered, and not v
#   {"key": k, "any_of": [..]}       the answer (or one of a multichoice) is in the list
#   {"key": k, "at_least": n}        a number answer of at least n
#   {"key": k, "answered": true}     anything answered
#   {"score": s, "at_least": n}      the scoring block s is complete and at least n
#   {"all": [rules]} / {"any": [rules]} / {"not": rule}
# A key starting "ctx." reads the context the server adds after the date of
# birth check (age, sex, first_awv, medicare, has_meds_list, minicog); the
# patient never sees it. A rule may only name a question that comes before
# it (`validate_form`), so the iPad and the server can both decide in one
# pass, top to bottom, from the answers shown so far.
#
# `patient_only: true` on a page or field hides it when the form's
# `respondent_key` answer is anything but `respondent_patient` (someone
# else is answering for the patient). Unanswered counts as the patient.

def _rule_value(key, answers, context):
    if key.startswith('ctx.'):
        return (context or {}).get(key[4:])
    return answers.get(key)


def _quick_total(block, answers, by_key):
    total = 0
    for key in block['items']:
        if key not in answers:
            return None
        field = by_key[key]
        total += field['scores'][field['options'].index(answers[key])]
    return total


def rule_holds(rule, answers, context=None, definition=None):
    if not rule:
        return True
    if 'all' in rule:
        return all(rule_holds(r, answers, context, definition) for r in rule['all'])
    if 'any' in rule:
        return any(rule_holds(r, answers, context, definition) for r in rule['any'])
    if 'not' in rule:
        return not rule_holds(rule['not'], answers, context, definition)
    if 'score' in rule:
        block = next((b for b in (definition or {}).get('scoring', []) if b['key'] == rule['score']), None)
        if block is None:
            return False
        total = _quick_total(block, answers, {f['key']: f for f in fields(definition)})
        return total is not None and total >= rule.get('at_least', 0)
    value = _rule_value(rule['key'], answers, context)
    if 'equals' in rule:
        return value == rule['equals']
    if 'not_equals' in rule:
        return value is not None and value != rule['not_equals']
    if 'any_of' in rule:
        chosen = value if isinstance(value, list) else [value]
        return any(v in rule['any_of'] for v in chosen)
    if 'at_least' in rule:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= rule['at_least']
    if 'answered' in rule:
        return (value not in (None, '', [])) == bool(rule['answered'])
    return False


def _patient_ok(item, definition, answers):
    if not item.get('patient_only'):
        return True
    key = definition.get('respondent_key')
    if not key or key not in answers:
        return True
    return answers[key] == definition.get('respondent_patient')


def visible(definition, answers, context=None):
    """(keys of the shown questions, the answers to them), deciding top to
    bottom from the answers shown so far."""
    shown = []
    kept = {}
    for page in definition['pages']:
        page_on = rule_holds(page.get('show_if'), kept, context, definition) and _patient_ok(page, definition, kept)
        for field in page['fields']:
            if not page_on:
                continue
            if not rule_holds(field.get('show_if'), kept, context, definition):
                continue
            if not _patient_ok(field, definition, kept):
                continue
            shown.append(field['key'])
            if field['key'] in answers:
                kept[field['key']] = answers[field['key']]
    return shown, kept


def _shown(field, answers, context=None, definition=None):
    """Kept for the simple forms' callers: one field against the answers."""
    if definition is not None:
        return field['key'] in visible(definition, answers, context)[0]
    return rule_holds(field.get('show_if'), answers, context)


def validate_form(definition):
    """Problems with a form's own definition, as strings (empty = fine)."""
    problems = []
    seen = set()
    by_key = {}
    scoring_keys = {b['key'] for b in definition.get('scoring', [])}

    def check_rule(rule, where):
        if not rule:
            return
        for combo in ('all', 'any'):
            if combo in rule:
                for r in rule[combo]:
                    check_rule(r, where)
                return
        if 'not' in rule:
            check_rule(rule['not'], where)
            return
        if 'score' in rule:
            if rule['score'] not in scoring_keys:
                problems.append('%s: unknown score %s' % (where, rule['score']))
            return
        key = rule.get('key', '')
        if key.startswith('ctx.'):
            return
        if key not in seen:
            problems.append('%s: show_if names %r, which is not an earlier question' % (where, key))

    for page in definition['pages']:
        check_rule(page.get('show_if'), 'page %s' % page.get('title'))
        for field in page['fields']:
            key = field['key']
            if key in by_key:
                problems.append('duplicate key %s' % key)
            if field['type'] not in FIELD_TYPES:
                problems.append('%s: unknown type %s' % (key, field['type']))
            if field['type'] in ('choice', 'multichoice') and not field.get('options') and not field.get('options_from'):
                problems.append('%s: no options' % key)
            if field['type'] == 'consent' and not field.get('document_text'):
                problems.append('%s: a consent needs its document_text' % key)
            if 'scores' in field and len(field['scores']) != len(field.get('options', [])):
                problems.append('%s: scores and options differ in length' % key)
            if field.get('carry'):
                if field['type'] not in CARRY_TYPES:
                    problems.append('%s: carry on a %s question' % (key, field['type']))
                if 'scores' in field or field.get('options_from') or field.get('prefill'):
                    problems.append('%s: carry on a scored, chart-filled or fact-built question' % key)
                if key in CARRY_NEVER:
                    problems.append('%s: never carried (shown to whoever holds the iPad)' % key)
            check_rule(field.get('show_if'), key)
            by_key[key] = field
            seen.add(key)
    for block in definition.get('scoring', []):
        for item in block['items']:
            if item not in by_key or 'scores' not in by_key[item]:
                problems.append('scoring %s: %s is not a scored question' % (block['key'], item))
    for screen in definition.get('screens', []):
        for block_key, _ in screen['from']:
            if block_key not in scoring_keys:
                problems.append('screen %s: unknown score %s' % (screen['key'], block_key))
    if definition.get('respondent_key') and definition['respondent_key'] not in by_key:
        problems.append('respondent_key names no question')
    photo = definition.get('photo') or {}
    if photo and not photo.get('prompt'):
        problems.append('photo has no prompt (the iPad needs one)')
    if photo.get('after_topic') is not None:
        titles = [page.get('title') for page in definition['pages']]
        if titles.count(photo['after_topic']) != 1:
            problems.append('photo.after_topic names %r, which is not exactly one topic' % photo['after_topic'])
        if definition.get('layout') != 'one_per_screen':
            problems.append('photo.after_topic needs the one_per_screen layout')
    return problems


# ---------------------------------------------------------------------------
# Carried answers (2026-12-11, SBR1 PLAN_CHECKIN_IPAD_FLOW_2026-12.md section 2)
# ---------------------------------------------------------------------------
#
# A question marked `carry: True` starts with the patient's newest filed
# answer to it, from any form that asked it, no older than CARRY_DAYS, for
# them to confirm or change. Skipped the last time it was asked: nothing is
# carried. The filed form marks an answer kept as it was ("same as
# 12/2025"), so the doctor can tell a confirmed answer from a new one.
#
# Never on a question that measures how the patient is now: `validate_form`
# refuses `carry` on a scored question, one the chart fills in (`prefill`)
# and one whose options come from facts.
#
# The iPads take carried text and choice answers as ordinary filled-in
# answers (CARRY_AS_PREFILL), with no iPad build; a yes/no, several-choice,
# date or number answer needs the iPad build that reads `carried`.

CARRY_DAYS = 456   # about fifteen months
CARRY_TYPES = ('text', 'multiline', 'phone', 'choice', 'multichoice', 'yesno', 'date', 'number')
CARRY_AS_PREFILL = ('text', 'multiline', 'phone', 'choice')
# Never carried (2026-12-11 review): a carried answer opens already filled in
# for whoever holds the iPad, and a family member or caregiver may be the
# one answering ("Who is answering" comes after the form opens). These say
# what a patient may not want them to see.
CARRY_NEVER = ('gender_identity', 'sexual_orientation', 'other_providers', 'past_history', 'family_history',
               'code_status_same', 'code_status_thought', 'code_status_who')


def carried_value(field, value):
    """A past answer, cleaned for `field` as it is now; None when it is empty,
    filler ("n/a"), or no longer fits (an option renamed, a shorter limit)."""
    if value is None or not field.get('carry') or field['type'] not in CARRY_TYPES:
        return None
    try:
        value = _typed(field, value)
    except AnswerError:
        return None
    if value in ('', None, []):
        return None
    if field['type'] in ('text', 'multiline') and filler_answer(value):
        return None
    return value


def carried_mark(carried, key, value):
    """" (same as 12/2025)" when `value` is the answer carried in for `key`."""
    item = (carried or {}).get(key)
    if not isinstance(item, dict) or item.get('value') != value:
        return ''
    try:
        day = datetime.date.fromisoformat(str(item.get('on')))
    except ValueError:
        return ' (same as before)'
    return ' (same as %d/%d)' % (day.month, day.year)


# ---------------------------------------------------------------------------
# Cleaning answers
# ---------------------------------------------------------------------------

def normalize_phone(raw):
    """"231-555-1234" from any way of typing a US number, else None."""
    digits = re.sub(r'\D', '', str(raw or ''))
    if len(digits) == 11 and digits[0] == '1':
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return '%s-%s-%s' % (digits[:3], digits[3:6], digits[6:])


class AnswerError(ValueError):
    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


# Questions taken off the forms. An iPad that had a form open when one was
# removed, or a draft saved before, still sends its answer: it is dropped,
# never refused, so the patient can still send the form. `injury` (car
# accident / work injury) was removed 2026-12-09.
RETIRED_FIELDS = frozenset({'injury'})


def clean_answers(definition, raw, context=None, prefill=None, partial=False):
    """The answers the server keeps: known fields only, each the right type,
    hidden ones dropped, phone and email normalized. Raises AnswerError
    (`not_an_object`, `unknown_field`, `bad_value`, `too_long`, `required`)
    naming the field. `partial` (a draft) skips the required check."""
    if not isinstance(raw, dict):
        raise AnswerError('not_an_object')
    by_key = {f['key']: f for f in fields(definition)}
    raw = {k: v for k, v in raw.items() if not (k in RETIRED_FIELDS and k not in by_key)}
    for key in raw:
        if key not in by_key:
            raise AnswerError('unknown_field', key)

    typed = {}
    for key, field in by_key.items():
        if key not in raw or raw[key] is None:
            continue
        value = _typed(field, raw[key], prefill)
        if value is not None and value != '' and value != []:
            typed[key] = value

    shown, kept = visible(definition, typed, context)
    if not partial:
        for key in shown:
            if by_key[key].get('required') and key not in kept:
                raise AnswerError('required', key)
    # A Medicare number is checked only when the answer before it says the
    # card is Medicare's (`format_if`). A number from an old card is taken.
    for key, value in kept.items():
        field = by_key[key]
        if field.get('format') == 'mbi' and rule_holds(field.get('format_if'), kept, context, definition) \
                and not (mbi_ok(value) or old_medicare_number(value)):
            raise AnswerError('bad_value', key)
    return kept


def _number(field, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AnswerError('bad_value', field['key'])
    if field.get('integer', True):
        if value != int(value):
            raise AnswerError('bad_value', field['key'])
        value = int(value)
    if 'min' in field and value < field['min']:
        raise AnswerError('bad_value', field['key'])
    if 'max' in field and value > field['max']:
        raise AnswerError('bad_value', field['key'])
    return value


def _short_text(value, limit, key):
    if not isinstance(value, str):
        raise AnswerError('bad_value', key)
    value = storable_text(value.strip())
    if len(value) > limit:
        raise AnswerError('too_long', key)
    return value


def _med_review(field, value, prefill):
    key = field['key']
    if not isinstance(value, dict):
        raise AnswerError('bad_value', key)
    known = {str(m.get('id')) for m in (prefill or {}).get('meds', [])}
    items = []
    for item in value.get('items') or []:
        if not isinstance(item, dict):
            raise AnswerError('bad_value', key)
        med_id = str(item.get('id', ''))
        if med_id not in known or item.get('status') not in MED_STATUSES:
            raise AnswerError('bad_value', key)
        items.append({'id': med_id, 'status': item['status'],
                      'note': _short_text(item.get('note') or '', 500, key)})
    added = []
    for item in value.get('added') or []:
        if not isinstance(item, dict):
            raise AnswerError('bad_value', key)
        name = _short_text(item.get('name') or '', 200, key)
        if name:
            added.append({'name': name, 'note': _short_text(item.get('note') or '', 500, key)})
    if len(items) + len(added) > 100:
        raise AnswerError('too_long', key)
    if not items and not added:
        return None
    return {'items': items, 'added': added}


def _card_photo(field, value):
    key = field['key']
    if isinstance(value, str):
        value = {'ref': value}
    if not isinstance(value, dict):
        raise AnswerError('bad_value', key)
    ref = value.get('ref')
    if not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', ref):
        raise AnswerError('bad_value', key)
    out = {'ref': ref}
    barcode = value.get('barcode')
    if barcode is not None:
        if not isinstance(barcode, dict) or any(k not in BARCODE_KEYS for k in barcode):
            raise AnswerError('bad_value', key)
        out['barcode'] = {k: _short_text(v, 120, key) for k, v in barcode.items() if v not in (None, '')}
    return out


def _typed(field, value, prefill=None):
    kind = field['type']
    key = field['key']
    if kind in ('text', 'multiline', 'phone', 'email', 'date', 'word_recall'):
        if not isinstance(value, str):
            raise AnswerError('bad_value', key)
        # An emoji typed on the iPad (2026-12-18, session 399): production's
        # database connection refuses four-byte characters (emr.storable), so
        # a kept answer never holds one. Every write of an answer (the filed
        # form's text, registration, the value, File What's Answered on
        # answers saved before this) reads the cleaned answers.
        value = storable_text(value.strip())
        limit = field.get('max_length') or _DEFAULT_MAX.get(kind, 300 if kind == 'word_recall' else 2000)
        if len(value) > limit:
            raise AnswerError('too_long', key)
        if not value:
            return ''
        if kind == 'phone':
            phone = normalize_phone(value)
            if phone is None:
                raise AnswerError('bad_value', key)
            return phone
        if kind == 'email':
            try:
                validate_email(value)
            except ValidationError:
                raise AnswerError('bad_value', key)
            return value.lower()
        if kind == 'date':
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                raise AnswerError('bad_value', key)
        if field.get('format') == 'zip':
            value = normalize_zip(value)
            if value is None:
                raise AnswerError('bad_value', key)
        elif field.get('format') == 'state':
            value = value.upper()
            if value not in US_STATES:
                raise AnswerError('bad_value', key)
        elif field.get('format') == 'mbi':
            value = re.sub(r'[\s-]', '', value).upper()
        return value
    if kind == 'consent':
        if value not in (field.get('options') or CONSENT_OPTIONS):
            raise AnswerError('bad_value', key)
        return value
    if kind == 'signature':
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', value):
            raise AnswerError('bad_value', key)
        return value
    if kind == 'card_photo':
        return _card_photo(field, value)
    if kind == 'yesno':
        if not isinstance(value, bool):
            raise AnswerError('bad_value', key)
        return value
    if kind == 'agree':
        if not isinstance(value, bool):
            raise AnswerError('bad_value', key)
        # An unticked box is no answer: a required one stays unanswered.
        return value if value else None
    if kind == 'choice':
        if value not in field.get('options', []):
            raise AnswerError('bad_value', key)
        return value
    if kind == 'multichoice':
        if not isinstance(value, list) or any(v not in field.get('options', []) for v in value):
            raise AnswerError('bad_value', key)
        chosen = [o for o in field['options'] if o in value]
        if field.get('max_choices') and len(chosen) > field['max_choices']:
            raise AnswerError('bad_value', key)
        return chosen
    if kind == 'number':
        return _number(field, value)
    if kind == 'drawing':
        # The id the drawing upload answered; checked against the session
        # by the caller.
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', value):
            raise AnswerError('bad_value', key)
        return value
    if kind == 'med_review':
        return _med_review(field, value, prefill)
    if kind == 'word_registration':
        if not isinstance(value, dict):
            raise AnswerError('bad_value', key)
        tries = value.get('tries')
        if isinstance(tries, bool) or not isinstance(tries, int) or not 0 <= tries <= 3:
            raise AnswerError('bad_value', key)
        if not isinstance(value.get('repeated'), bool) or not isinstance(value.get('shown', False), bool):
            raise AnswerError('bad_value', key)
        return {'tries': tries, 'repeated': value['repeated'], 'shown': value.get('shown', False)}
    raise AnswerError('bad_value', key)


# ---------------------------------------------------------------------------
# Reading answers back
# ---------------------------------------------------------------------------

def _word_forms(word):
    return {word, word + 's', word + 'es'}


def _close(a, b):
    """At most one letter added, dropped or changed."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def recalled_words(transcript, words):
    """The list words the patient said back, in the list's order. Plurals
    and one-letter slips (of words of five letters or more) count; the
    physician confirms the count."""
    said = re.findall(r'[a-z]+', (transcript or '').lower())
    found = []
    for word in words:
        for token in said:
            if token in _word_forms(word) or (len(word) >= 5 and _close(token, word)):
                found.append(word)
                break
    return found


def word_list(prefill):
    version = (prefill or {}).get('minicog_list')
    return version, MINICOG_WORD_LISTS.get(version, [])


def answer_text(field, value, prefill=None):
    kind = field['type']
    if kind in ('yesno', 'agree'):
        return 'Yes' if value else 'No'
    if field.get('mask'):
        # An insurance number: the filed form shows only its ending. The whole
        # number is kept with the insurance (emr.PatientCoverage).
        digits = ''.join(ch for ch in str(value) if ch.isalnum())
        return 'ending in %s' % digits[-4:] if len(digits) > 4 else '(given)'
    if kind == 'multichoice':
        return ', '.join(value)
    if kind == 'number':
        return '%s %s' % (value, field['unit']) if field.get('unit') else str(value)
    if kind == 'drawing':
        return '(drawing — see the picture)'
    if kind == 'signature':
        return '(signed — see the signature)'
    if kind == 'consent':
        return str(value)
    if kind == 'card_photo':
        text = '(photographed — filed as its own document)'
        barcode = value.get('barcode') or {}
        if barcode.get('expires_on'):
            text += '; the ID expires %s' % barcode['expires_on']
        return text
    if kind == 'med_review':
        names = {str(m.get('id')): m for m in (prefill or {}).get('meds', [])}
        lines = []
        for item in value.get('items', []):
            med = names.get(item['id'], {})
            shown = ' '.join(x for x in (med.get('name', 'Unknown medicine'), med.get('dose', '')) if x)
            line = '%s — %s' % (shown, MED_STATUSES[item['status']])
            if item.get('note'):
                line += ' (%s)' % item['note']
            lines.append(line)
        for item in value.get('added', []):
            line = 'Not on our list: %s' % item['name']
            if item.get('note'):
                line += ' (%s)' % item['note']
            lines.append(line)
        return '\n'.join(lines)
    if kind == 'word_registration':
        text = ('Repeated the three words (%d %s)' % (value['tries'], 'try' if value['tries'] == 1 else 'tries')
                if value['repeated'] else 'Could not repeat the three words after %d tries' % value['tries'])
        if value.get('shown'):
            text += '; the words were shown on screen (could not hear them)'
        return text
    if kind == 'word_recall':
        version, words = word_list(prefill)
        if not words:
            return value
        found = recalled_words(value, words)
        return '"%s" — matched %d of 3 (%s; word list version %s). The physician confirms.' % (
            value, len(found), ', '.join(found) or 'none', version)
    return str(value)


def answered_items(definition, answers, context=None, prefill=None):
    """[(field, question, answer text)] in the form's order, for shown
    questions only; an unanswered optional question reads "(not answered)"."""
    shown, kept = visible(definition, answers, context)
    carried = (prefill or {}).get('carried')
    items = []
    for field in fields(definition):
        if field['key'] not in shown:
            continue
        if field['key'] in kept:
            value = kept[field['key']]
            items.append((field, field['label'],
                          answer_text(field, value, prefill) + carried_mark(carried, field['key'], value)
                          + (' (%s)' % field['filed_note'] if field.get('filed_note') else '')))
        else:
            items.append((field, field['label'], '(not answered)'))
    return items


def answered_lines(definition, answers, context=None, prefill=None):
    """[(question, answer)] in the form's order, for shown questions only;
    an unanswered optional question reads "(not answered)"."""
    return [(q, a) for _, q, a in answered_items(definition, answers, context, prefill)]


def _flagged(rule, value):
    if not rule:
        return False
    if 'equals' in rule:
        return value == rule['equals']
    if 'any_of' in rule:
        chosen = value if isinstance(value, list) else [value]
        return any(v in rule['any_of'] for v in chosen)
    if 'at_least' in rule:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= rule['at_least']
    return False


def flags(definition, answers, context=None, prefill=None):
    """What the care team should follow up on: "Food", "Asked for help with:
    Transportation, Food", in the form's order. PCMH 10.5: support staff alert
    the team to psychosocial needs."""
    shown, kept = visible(definition, answers, context)
    out = []
    for field in fields(definition):
        if field['key'] not in kept:
            # A question hidden for privacy can still ask for a follow-up.
            if field['key'] not in shown and field.get('flag_if_hidden') and \
                    rule_holds(field['flag_if_hidden'], kept, context, definition):
                out.append(field.get('flag_if_hidden_label') or field['label'])
            continue
        value = kept[field['key']]
        if field['type'] == 'med_review':
            asked = [i for i in value.get('items', []) if i['status'] in ('stopped', 'not_sure', 'question')]
            if asked or value.get('added'):
                out.append('Medicine list: %d to go over' % (len(asked) + len(value.get('added', []))))
            continue
        if not _flagged(field.get('flag_if'), value):
            continue
        label = field.get('flag_label') or field['label']
        if isinstance(value, list):
            label = '%s: %s' % (label, ', '.join(v for v in value if v in field['flag_if'].get('any_of', value)))
        out.append(label)
    for score in scores(definition, answers, context):
        if score['flagged']:
            out.append('%s %d (%s)' % (score['flag_label'], score['total'], score['band']))
    return out


def scores(definition, answers, context=None):
    """[{key, name, total, band, flagged, flag_label}] for each scoring block
    whose shown items are all answered. A partly answered instrument has no
    score. `hidden_counts_zero` blocks count a hidden item as 0 (AUDIT-C's
    later questions after "Never")."""
    by_key = {f['key']: f for f in fields(definition)}
    shown, kept = visible(definition, answers, context)
    sex = (context or {}).get('sex')
    out = []
    for block in definition.get('scoring', []):
        total = 0
        complete = True
        for key in block['items']:
            field = by_key[key]
            if key not in kept:
                if key not in shown and block.get('hidden_counts_zero'):
                    continue
                complete = False
                break
            total += field['scores'][field['options'].index(kept[key])]
        if not complete:
            continue
        flag_at = block.get('flag_at_by_sex', {}).get(sex, block.get('flag_at', 10 ** 6))
        band = next((label for low, high, label in block.get('bands', []) if low <= total <= high), '')
        if block.get('flag_at_by_sex') and not band:
            band = 'positive' if total >= flag_at else 'negative'
        out.append({'key': block['key'], 'name': block['name'], 'total': total, 'band': band,
                    'flagged': total >= flag_at,
                    'flag_label': block.get('flag_label', block['name']),
                    'code': block.get('code')})
    return out


def urgent(definition, answers, context=None):
    """Answers someone must act on before the patient leaves."""
    shown, kept = visible(definition, answers, context)
    out = []
    for field in fields(definition):
        rule = field.get('urgent_if')
        if not rule or field['key'] not in kept:
            continue
        value = kept[field['key']]
        hit = value == rule['equals'] if 'equals' in rule else _flagged(rule, value)
        if hit:
            out.append('%s (answered "%s")' % (field.get('urgent_label') or field['label'],
                                               answer_text(field, value)))
    return out


def results(definition, answers, context=None):
    """The coded results a submitted form yields, for `CheckInResult`:
    [{key, system, code, value, value_system, value_code, unit}]. Scores with
    a code, screens (CMS2's assessment with a positive or negative finding),
    and questions that carry a `code`."""
    out = []
    totals = {}
    for score in scores(definition, answers, context):
        totals[score['key']] = score['total']
        if score['code']:
            out.append({'key': score['key'], 'system': score['code']['system'], 'code': score['code']['code'],
                        'value': str(score['total']), 'value_system': '', 'value_code': '', 'unit': ''})
    for screen in definition.get('screens', []):
        for block_key, positive_at in screen['from']:
            if block_key in totals:
                finding = screen['positive'] if totals[block_key] >= positive_at else screen['negative']
                out.append({'key': screen['key'], 'system': screen['code']['system'],
                            'code': screen['code']['code'],
                            'value': 'positive' if finding is screen['positive'] else 'negative',
                            'value_system': finding['system'], 'value_code': finding['code'], 'unit': ''})
                break
    shown, kept = visible(definition, answers, context)
    for field in fields(definition):
        if not field.get('code') or field['key'] not in kept:
            continue
        value = kept[field['key']]
        text = answer_text(field, value) if field['type'] != 'number' else str(value)
        out.append({'key': field['key'], 'system': field['code']['system'], 'code': field['code']['code'],
                    'value': text[:255], 'value_system': '', 'value_code': '', 'unit': field.get('unit', '')})
    return out


from emr.check_in_awv import AWV  # noqa: E402  (the form uses the helpers above)

FORMS['awv'] = AWV

from emr.check_in_physical import PHYSICAL  # noqa: E402  (copies questions from the forms above)

FORMS['physical'] = PHYSICAL

from emr.registration_forms import REGISTRATION_FORMS, checkin_pages  # noqa: E402  (plain data)

FORMS.update(REGISTRATION_FORMS)
# Check-in asks the every-visit insurance and address questions itself
# (owner 2026-12-05); `visit_pages: True` tells the send and the submit.
FORMS['checkin']['pages'] = checkin_pages(FORMS['checkin']['pages'])
# What matters most to the patient comes first (owner 2026-12-10).
from emr.check_in_awv import VALUE_PAGE, VALUE_SOMETHING_ELSE, VALUE_STILL_TRUE  # noqa: E402,F401  (plain data)

# No new version: no key or meaning changed, so a form stopped today still
# resumes.
FORMS['checkin']['pages'].insert(0, copy.deepcopy(VALUE_PAGE))
