"""Which screening an order's words name (2026-12-02).

SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md, part B, "Todos": the nightly
job makes no screening todo while an earlier one is still open, and the app
asks what happened when a screening todo is checked off. Both need to know
whether an open todo is a screening order: "Colonoscopy", "Screening
mammogram", "DEXA", or the job's own "Breast cancer screening due".

Pure, and the same rules as the app's `ScreeningOrderMatch`
(SBR1/Services/Screening/ScreeningRules.swift): the app reads a todo's title
with them when it is checked off, and the server reads open todos with them
when it decides what blocks a reminder. They must agree; the vectors in
`emr/tests/test_screening_todos.py` (`TITLE_VECTORS`) are the same list as
the app's `ScreeningTests.orderTitleVectors`. Change both or neither.

Matching is on whole words: the title is lowercased and split on anything
that is not a letter or a digit. "fit" alone is too common a word, so it
counts only as the whole title or beside "test", "kit" or "card"; an HPV
vaccine is not a test; "dexa" never matches inside "dexamethasone".
"""
import re

from . import screening as rules

_SPLIT = re.compile(r'[\W_]+')


def _tokens(text):
    return [t for t in _SPLIT.split((text or '').lower()) if t]


def match(text):
    """-> (screening key, test type) for an order's words, or None. The test
    type is '' when the words name the screening but not the test ("Colon
    cancer screening due")."""
    tokens = _tokens(text)
    if not tokens:
        return None
    joined = ' %s ' % ' '.join(tokens)

    def has(phrase):
        return (' %s ' % phrase) in joined

    # Colon.
    if has('colonoscopy'):
        return rules.COLON, 'colonoscopy'
    if has('cologuard') or has('stool dna'):
        return rules.COLON, 'stool_dna'
    if has('ifobt') or has('fit test') or has('fit kit') or has('fit card') or tokens == ['fit']:
        return rules.COLON, 'fit'
    if has('fobt') or has('hemoccult') or has('guaiac') or has('occult blood'):
        return rules.COLON, 'fobt'
    if has('sigmoidoscopy'):
        return rules.COLON, 'flexible_sigmoidoscopy'
    if has('colonography'):
        return rules.COLON, 'ct_colonography'
    if (has('colon cancer screening') or has('colorectal cancer screening') or has('colon screening')
            or has('colorectal screening') or has('crc screening') or has('colon ca screening')):
        return rules.COLON, ''

    # Breast.
    if has('mammogram') or has('mammo') or has('mammography') or has('mammograms') or has('tomosynthesis'):
        return rules.BREAST, 'mammogram'
    if has('breast cancer screening') or has('breast screening'):
        return rules.BREAST, ''

    # Cervix. An HPV vaccine is not a test.
    vaccine = has('vaccine') or has('vaccination') or has('gardasil')
    if not vaccine:
        pap = has('pap') or has('pap smear') or has('cervical cytology')
        hpv = has('hpv')
        if pap and hpv:
            return rules.CERVIX, 'cotest'
        if pap:
            return rules.CERVIX, 'cytology'
        if hpv:
            return rules.CERVIX, 'hpv'
    if has('cervical cancer screening') or has('cervical screening'):
        return rules.CERVIX, ''

    # Lung.
    if (has('ldct') or has('low dose ct') or has('lung cancer screening') or has('lung screening')
            or has('lung ca screening')):
        return rules.LUNG, 'ldct'

    # Bone density (whole words, so dexamethasone never matches).
    if (has('dexa') or has('dxa') or has('bone density') or has('bone densitometry')
            or has('bone mineral density')):
        return rules.BONE_DENSITY, 'dexa'

    # Aortic aneurysm.
    if (has('aaa') or has('aortic ultrasound') or has('aorta ultrasound') or has('abdominal aorta')
            or has('abdominal aortic aneurysm')):
        return rules.AAA, 'aaa_ultrasound'

    # Prostate (2026-12-07): the PSA by name. Whole words, so "psalm" never
    # matches.
    if has('psa') or has('prostate specific antigen') or has('prostate cancer screening'):
        return rules.PROSTATE, 'psa'

    # Diabetic eye exam (2026-12-03). "Ophthalmology" alone is not one: on
    # the owner's charts it is mostly a follow-up for something else.
    if (has('retinal photo') or has('retinal photos') or has('retinal imaging') or has('fundus photo')
            or has('fundus photos') or has('fundus photography')):
        return rules.DIABETIC_EYE, 'retinal_photo'
    if (has('eye exam') or has('eye examination') or has('retinal exam') or has('dilated eye')
            or has('retinopathy screening') or has('diabetic eye')):
        return rules.DIABETIC_EYE, 'eye_exam'
    return None


def screening_for(text):
    """The screening key an order's words name, or None."""
    found = match(text)
    return found[0] if found else None


def todo_title(screening):
    """The title of the todo the nightly job makes: the screening's name and
    "due", which `match` reads back as that screening."""
    if screening == rules.BONE_DENSITY:
        # The local hospital's own name for the test (owner 2026-12-07), so
        # the requisition names something it can schedule.
        return BONE_DENSITY_TITLE
    return '%s due' % rules.RULES[screening].title


#: An order's title by test (2026-12-15, Mark as Ordered). Each says
#: "screening", so its requisition prints the screening code, and names the
#: test, so `match` reads it back. The eye exam has no screening code.
ORDER_TITLES = {
    'colonoscopy': 'Screening colonoscopy',
    'stool_dna': 'Screening Cologuard',
    'fit': 'Screening FIT test',
    'ct_colonography': 'Screening CT colonography',
    'mammogram': 'Screening mammogram',
    'cotest': 'Screening Pap with HPV',
    'cytology': 'Screening Pap smear',
    'hpv': 'Screening HPV test',
    'ldct': 'Screening low dose CT chest',
    'dexa': 'Screening bone density, axial, with VFA if indicated',
    'aaa_ultrasound': 'Screening AAA ultrasound',
    'psa': 'PSA screening',
    'eye_exam': 'Diabetic eye exam',
    'retinal_photo': 'Retinal photos',
}

#: A colonoscopy that follows the patient's own disease is surveillance, not
#: screening: the word "screening" would print a screening code on it.
SURVEILLANCE_REASONS = ('adenoma', 'ibd', 'cancer')


def order_tests(screening):
    """The tests Mark as Ordered offers for a screening, the usual first."""
    return [test for test in ORDER_TITLES if rules.TEST_SCREENING.get(test) == screening]


def order_title(test_type, risk_reason=''):
    if test_type == 'colonoscopy' and risk_reason in SURVEILLANCE_REASONS:
        return 'Surveillance colonoscopy'
    return ORDER_TITLES[test_type]


#: The app's ghost row uses the same words (`ScreeningGhostRules.orderTitle`).
BONE_DENSITY_TITLE = 'Screening bone density, axial, with VFA if indicated'
