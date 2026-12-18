"""The registration forms on the check-in iPad (2026-12-03; SBR1
PLAN_REGISTRATION_FORMS_2026-12.md, owner and counsel decisions there).

Plain data in the check-in form shape (`emr.check_in_forms`), merged into
its FORMS. Each signed document is its own form with its own signature
(HIPAA keeps an authorization off any other document, 45 CFR 164.508(b)(3);
counsel 2026-12-03: one extra tap). The patient draws once per hand-off and
taps Sign on each later one (the iPad adopts the drawing).

**Nothing here names the practice's phone numbers or address.** This
repository is public, so "{office_phone}", "{after_hours_line}" and the like
are filled in from the server setting `PRACTICE_INFO` when the form is sent
(`emr.registration.practice_facts`). "{first_name}", "{coverage_line}" and
the other patient facts come from the chart at the same moment.

Bump a form's `version` when its meaning changes; set `resign_from_version`
to the version a patient must have signed for their consent to still count
(a typo fix leaves it alone, so no one is asked again).
"""

REGISTRATION_MIN_APP_BUILD = 95
AGREE = ['I agree', "I'd like to talk to staff first"]
TALK = "I'd like to talk to staff first"

# Owner 2026-12-05 (a patient objected to "Child"): every pair is its own word.
RELATIONSHIPS = ['Husband', 'Wife', 'Partner', 'Son', 'Daughter', 'Mother', 'Father', 'Brother', 'Sister',
                 'Grandparent', 'Friend', 'Caregiver', 'Other']
SUBSCRIBER_RELATIONSHIPS = ['Husband', 'Wife', 'Partner', 'Mother', 'Father', 'Step-parent', 'Legal guardian',
                            'Other']
PARENT_RELATIONSHIPS = ['Mother', 'Father', 'Step-mother', 'Step-father', 'Adoptive parent', 'Legal guardian',
                        'Foster parent', 'Other']
ADULT_RELATIONSHIPS = ['Grandparent', 'Step-parent', 'Aunt or uncle', 'Sitter', 'Other']
CARE_KINDS = ['Checkups', 'Sick visits', 'Vaccines', 'Tests', 'Prescriptions']
SIGNERS_ADULT = ['Me, the patient', 'Legal guardian', 'Patient advocate', 'Other']
SIGNERS_MINOR = ['Legal parent', 'Court-appointed guardian', 'Foster parent', 'Other']
COPY_WITH_EMAIL = ['Email it to me', 'Print it at the front desk', 'No thanks']
COPY_NO_EMAIL = ['Print it at the front desk', 'No thanks']

from emr import pharmacies  # noqa: E402 (a plain module: no models, no forms)

MINOR = {'key': 'ctx.minor', 'equals': True}
NOT_MINOR = {'not': {'key': 'ctx.minor', 'equals': True}}


def _answered(key):
    return {'key': key, 'answered': True}


# ---------------------------------------------------------------------------
# People already on file (owner 2026-12-17). A patient whose wife is their
# emergency contact, advocate and the person we may talk with typed her
# name and number on every form. Wherever a form asks for a person, the
# first question is now a list: each person the chart already names
# (`known_people`, built by `registration.people_extras` when the form is
# sent and again as each form of a hand-off opens), then "Someone else".
# A tap is the whole person; the name, relationship and phone boxes show
# only for "Someone else", or on a chart that names no one yet, where the
# forms read as they always did. `registration.person_answer` finds the
# tapped person again from the list kept with the session, never by
# matching names. Only who the person is comes from a tap: what they may
# hear, pick up or be told is asked for each role.
# ---------------------------------------------------------------------------

SOMEONE_ELSE = 'Someone else'
NO_ONE = 'No one'
_HAS_PEOPLE = {'key': 'ctx.has_people', 'equals': True}


def _both(*rules):
    rules = [r for r in rules if r]
    return rules[0] if len(rules) == 1 else {'all': rules}


def _typed_in(pick):
    """The name box shows: no one is on file, or "Someone else" was tapped."""
    return {'any': [{'not': _HAS_PEOPLE}, {'key': pick, 'equals': SOMEONE_ELSE}]}


def _picked(pick):
    """A person on file was tapped."""
    return {'all': [_answered(pick), {'not': {'key': pick, 'any_of': [SOMEONE_ELSE, NO_ONE]}}]}


def _named(prefix):
    """This slot names a person, tapped or typed."""
    return {'any': [_answered(prefix + '_name'), _picked(prefix + '_pick')]}


def _pick_field(prefix, label, when=None, no_one=False, help=None):
    field = {'key': prefix + '_pick', 'type': 'choice', 'required': True, 'prefill': 'reg',
             'show_if': _both(when, _HAS_PEOPLE), 'label': label, 'options_from': 'known_people',
             'options_tail': [SOMEONE_ELSE, NO_ONE] if no_one else [SOMEONE_ELSE]}
    if help:
        field['help'] = help
    return field



def signature_page(prefix='', copy=False, show_if=None, adult_signers=True):
    """Who is signing, their name when it isn't the patient, the signature,
    and (for an authorization) the copy the patient is offered. Field keys
    are the same in every form: `signer_adult`, `signer_minor`,
    `signer_name`, `signature`, `copy_email`, `copy`."""
    fields = []
    if adult_signers:
        fields.append({'key': 'signer_adult', 'type': 'choice', 'required': True, 'show_if': NOT_MINOR,
                       'label': 'Who is signing?', 'options': SIGNERS_ADULT})
    fields.append({'key': 'signer_minor', 'type': 'choice', 'required': True,
                   'show_if': MINOR if adult_signers else None,
                   'label': 'Who is signing for {first_name}?', 'options': SIGNERS_MINOR})
    if not adult_signers:
        fields[-1].pop('show_if')
    name_rule = {'any': [{'key': 'signer_adult', 'not_equals': 'Me, the patient'},
                         {'key': 'signer_minor', 'answered': True}]} if adult_signers else \
        {'key': 'signer_minor', 'answered': True}
    fields.append({'key': 'signer_name', 'type': 'text', 'required': True, 'max_length': 200,
                   'show_if': name_rule, 'label': 'Your full name'})
    fields.append({'key': 'signature', 'type': 'signature', 'required': True,
                   'label': 'Sign here',
                   'help': 'By signing, I agree to sign this form electronically. My electronic signature '
                           'means the same as signing on paper. I may ask for a paper copy.'})
    if copy:
        fields.append({'key': 'copy_email', 'type': 'choice', 'required': True,
                       'show_if': {'key': 'ctx.has_email', 'equals': True},
                       'label': 'Would you like a copy of this form?', 'options': COPY_WITH_EMAIL,
                       'flag_if': {'any_of': ['Email it to me', 'Print it at the front desk']},
                       'flag_label': 'Wants a copy of the signed form'})
        fields.append({'key': 'copy', 'type': 'choice', 'required': True,
                       'show_if': {'not': {'key': 'ctx.has_email', 'equals': True}},
                       'label': 'Would you like a copy of this form?', 'options': COPY_NO_EMAIL,
                       'flag_if': {'equals': 'Print it at the front desk'},
                       'flag_label': 'Wants a copy of the signed form'})
    page = {'title': 'Sign', 'fields': fields}
    if show_if:
        page['show_if'] = show_if
    return page


# The Notice of Privacy Practices, as counsel approved it (2026-12-04). Contact
# details and the effective date come from PRACTICE_INFO.
NOTICE_OF_PRIVACY_PRACTICES = """{practice_name} — Notice of Privacy Practices

THIS NOTICE DESCRIBES HOW MEDICAL INFORMATION ABOUT YOU MAY BE USED AND DISCLOSED AND HOW YOU CAN GET ACCESS TO THIS INFORMATION. PLEASE REVIEW IT CAREFULLY.

Effective date: {npp_effective_date}

This notice applies to {practice_name}, its physicians, nurse practitioners, physician assistants, nurses, medical assistants and other staff.

Questions, requests or complaints: our Privacy Officer, {privacy_officer}, {privacy_phone}, {practice_address}.

Your rights

When it comes to your health information, you have certain rights. This section explains your rights and some of our responsibilities to help you.

Get a copy of your medical record
• You can ask to see or get a copy of your medical record and other health information we have about you, on paper or electronically. Ask us how.
• We will give you a copy or a summary, usually within 30 days of your request. We may charge a reasonable, cost-based fee.
• You can ask us to send a copy to another person or place you choose.

Ask us to correct your medical record
• You can ask us to correct health information about you that you think is wrong or incomplete. Ask us how.
• We may say "no" to your request, but we will tell you why in writing within 60 days.

Ask for confidential communications
• You can ask us to contact you in a specific way (for example, a different phone number or a different address).
• We will say "yes" to all reasonable requests.

Ask us to limit what we use or share
• You can ask us not to use or share certain health information for treatment, payment, or our operations. We are not required to agree, and we may say "no" if it would affect your care.
• If you pay for a service or health care item out of pocket in full, you can ask us not to share that information with your health insurer for payment or our operations. We will say "yes" unless a law requires us to share it.

Get a list of those with whom we have shared information
• You can ask for a list (an accounting) of the times we have shared your health information in the six years before the date you ask: who we shared it with, and why.
• The list includes all disclosures except those about treatment, payment, and health care operations, and certain others, such as any you asked us to make.
• We provide one list a year for free. We may charge a reasonable, cost-based fee if you ask for another within 12 months.

Get a copy of this notice
You can ask for a paper copy of this notice at any time, even if you have agreed to receive it electronically. We will give you a paper copy promptly.

Choose someone to act for you
• If you have given someone medical power of attorney (in Michigan, a patient advocate), or if someone is your legal guardian, that person can exercise your rights and make choices about your health information.
• We will make sure the person has this authority and can act for you before we take any action.

File a complaint if you feel your rights are violated
• You can complain to our Privacy Officer, {privacy_officer}, at {privacy_phone} or {practice_address}.
• You can also file a complaint with the U.S. Department of Health and Human Services Office for Civil Rights:
  • by letter to 200 Independence Avenue, S.W., Washington, D.C. 20201;
  • by calling 1-877-696-6775;
  • online at www.hhs.gov/ocr/privacy/hipaa/complaints/.
• We will not retaliate against you for filing a complaint.

Your choices

For certain health information, you can tell us your choices about what we share.

You have both the right and the choice to tell us to:
• share information with your family, close friends, or others involved in your care, or in paying for your care;
• share information in a disaster relief situation.

If you are not able to tell us your preference (for example, if you are unconscious), we may go ahead and share your information if we believe it is in your best interest. We may also share your information when needed to lessen a serious and imminent threat to health or safety.

We never share your information in these cases unless you give us written permission:
• marketing;
• sale of your information;
• most sharing of psychotherapy notes.

Fundraising: we do not contact patients for fundraising.

Our uses and disclosures

How we typically use or share your health information

• To treat you. We can use your health information and share it with other professionals who are treating you. Example: a specialist treating you asks your doctor about your overall health condition.
• To run our practice. We can use and share your health information to run our practice, improve your care, and contact you when necessary. Example: we use health information about you to manage your treatment and services, and to remind you of appointments and screenings that are due.
• To bill for your services. We can use and share your health information to bill and get payment from health plans or other entities. Example: we give information about you to your health insurance plan so it will pay for your services.
• With our business associates. We may share your information with companies that perform services for us, such as billing, record systems, or faxing. They must agree in a written contract to protect your information as we do.

How else can we use or share your health information?
We are allowed or required to share your information in other ways, usually in ways that contribute to the public good, such as public health and research. We have to meet many conditions in the law before we can share your information for these purposes.

• Public health and safety. For example:
  • preventing disease;
  • helping with product recalls;
  • reporting adverse reactions to medications;
  • reporting suspected abuse, neglect, or domestic violence;
  • preventing or reducing a serious threat to anyone's health or safety;
  • reporting vaccinations to the Michigan Care Improvement Registry, as Michigan law requires.
• Research. We can use or share your information for health research, under the conditions the law sets.
• When the law requires it. We will share information about you if state or federal laws require it, including with the Department of Health and Human Services if it wants to see that we are complying with federal privacy law.
• Organ and tissue donation. We can share health information about you with organ procurement organizations.
• Medical examiners and funeral directors. We can share health information with a coroner, medical examiner, or funeral director when an individual dies.
• Workers' compensation, law enforcement, and other government requests. We can use or share health information about you:
  • for workers' compensation claims;
  • for law enforcement purposes or with a law enforcement official;
  • with health oversight agencies for activities authorized by law;
  • for special government functions such as military, national security, and presidential protective services.
• Lawsuits and legal actions. We can share health information about you in response to a court or administrative order, or in response to a subpoena.

Substance use disorder treatment records
• If we receive or keep records of your substance use disorder treatment from a program covered by federal rules (42 CFR Part 2), those records have extra protection.
• We will not use or share them, or testimony about what they contain, in any civil, criminal, administrative, or legislative proceeding against you unless you give written consent, or a court orders it after notice and an opportunity to be heard, as federal law requires.
• If you consent to sharing these records for treatment, payment, and health care operations, we may use and share them for those purposes, and they may be shared again as federal law allows. You may cancel that consent in writing at any time.

Michigan law
• Michigan law gives extra protection to some health information, such as:
  • mental health treatment;
  • HIV and sexually transmitted infection testing and treatment;
  • substance use treatment;
  • certain care that a minor may consent to without a parent.
• When Michigan law is stricter than federal law, we follow Michigan law.
• In Michigan, a parent who does not have custody of a child may get the child's records unless a protective order prevents it.

Other uses need your written permission
• We will not use or share your information other than as described here unless you tell us we can in writing.
• If you tell us we can, you may change your mind at any time. Let us know in writing. A change of mind does not undo sharing that already happened.

Our responsibilities

• We are required by law to maintain the privacy and security of your protected health information.
• We will let you know promptly if a breach occurs that may have compromised the privacy or security of your information.
• We must follow the duties and privacy practices described in this notice and give you a copy of it.
• We will not use or share your information other than as described here unless you tell us we can in writing.

For more information, see www.hhs.gov/ocr/privacy/hipaa/understanding/consumers/noticepp.html.

Changes to the terms of this notice

We can change the terms of this notice, and the changes will apply to all information we have about you. The new notice will be available on request and in our office."""


# ---------------------------------------------------------------------------
# Insurance, photo ID and address — every visit (one tap each when nothing
# changed). No signature.
# ---------------------------------------------------------------------------

# The cards a patient can carry (owner 2026-12-05). The kind is what
# `emr.PatientCoverage.kind` stores; the words are the option the patient
# taps. A Medicare patient with an Advantage plan carries BOTH the red, white
# and blue card and the plan's card, and we keep both numbers and pictures.
CARD_MEDICARE = 'Medicare: the red, white and blue card'
CARD_ADVANTAGE = 'A Medicare Advantage plan card'
CARD_RX = 'A separate prescription (Rx) card'
CARD_SUPPLEMENT = 'A Medicare supplement card'
CARD_MEDICAID = 'Medicaid'
# Says what it is not (2026-12-11): it is listed after the supplement and
# the prescription card, and a patient can take it for either. The iPad has
# no line under an option, so the words carry it.
CARD_OTHER = 'Insurance from work or another plan (not a supplement or prescription card)'
CARD_OPTIONS = {'medicare': CARD_MEDICARE, 'advantage': CARD_ADVANTAGE, 'rx': CARD_RX,
                'supplement': CARD_SUPPLEMENT, 'medicaid': CARD_MEDICAID, 'other': CARD_OTHER}
CARD_KINDS = ('medicare', 'advantage', 'rx', 'supplement', 'medicaid', 'other')
TAKE_PICTURE = 'Take a picture'
NOT_WITH_ME = "I don't have it with me"
NO_LONGER = "I don't have this card anymore"

_INSURED = {'key': 'has_insurance', 'equals': True}
_UNCHANGED = {'all': [{'key': 'ctx.has_coverage', 'equals': True}, {'key': 'insurance_changed', 'equals': False}]}
_HAS_ANY = {'any': [_INSURED, _UNCHANGED]}


def _carries(kind):
    """The patient just told us they carry this card."""
    rule = {'key': 'cards', 'any_of': [CARD_OPTIONS[kind]]}
    if kind == 'supplement':
        return {'any': [rule, {'key': 'supplement_ask', 'equals': 'Yes'}]}
    return rule


def _card_page(kind, title, plan_label=None, plan_help=None, id_label='Member ID', group=False, back=True,
               subscriber=False, read_rx=False):
    """One card. "Let's take a picture of this card." comes first (2026-12-07):
    the number came first and was required, so a patient without the card
    typed "Not with me" into it, and one with a pre-2018 Medicare card could
    not go on. Now:
      - card in hand: its pictures, then the plan name (required, it is
        printed on the card), the number and the group number. The number is
        optional (owner 2026-12-07): staff copy it from the picture.
      - no card: the plan name "if you know it" (`<kind>_plan_known`,
        optional) and no number; what is on file is kept.
    Whose name the insurance is in is asked either way. The picture is also
    asked when nothing changed but the picture on file is missing or over a
    year old (`ctx.photo_due_<kind>`); then nothing else is.

    The picture question is two questions in the same words (2026-12-11):
    `card_<kind>_with_you` when the patient just ticked the card, and
    `card_<kind>_on_file` when nothing changed and its picture is due. Only
    the second offers "I don't have this card anymore", which marks the
    card no longer held (`registration._cards_no_longer_held`); after a tick it
    would contradict the tick. Both name the card on file in their help line
    (`{card_line_<kind>}`: "We have: Blue Cross Blue Shield · ID ending in
    1234"), because "Your insurance card" after Medicare and the supplement
    read as "Insurance?" to a patient (owner 2026-12-11). With no card of
    that kind on file the line is left out.

    Order matters: the iPad and the server decide what shows field by field
    in page order, so the card question must come before what depends on it."""
    has = _carries(kind)
    due = {'all': [_UNCHANGED, {'key': 'ctx.photo_due_' + kind, 'equals': True}]}
    with_you = 'card_%s_with_you' % kind
    on_file = 'card_%s_on_file' % kind
    in_hand = {'all': [has, {'key': with_you, 'equals': TAKE_PICTURE}]}
    not_here = {'all': [has, {'key': with_you, 'equals': NOT_WITH_ME}]}
    named = '{card_line_%s}' % kind
    front = {'key': 'card_%s_front' % kind, 'type': 'card_photo', 'required': True, 'side': 'front',
             'show_if': {'any': [{'key': with_you, 'equals': TAKE_PICTURE}, {'key': on_file, 'equals': TAKE_PICTURE}]},
             'label': 'The front of the card', 'help': 'Hold the front of the card up to the camera.'}
    if read_rx:
        front['read_rx'] = True
    fields = [{'key': with_you, 'type': 'choice', 'required': True, 'show_if': has,
               'label': "Let's take a picture of this card.", 'help': named, 'options': [TAKE_PICTURE, NOT_WITH_ME]},
              {'key': on_file, 'type': 'choice', 'required': True, 'show_if': due,
               'label': "Let's take a picture of this card.", 'help': named,
               'options': [TAKE_PICTURE, NOT_WITH_ME, NO_LONGER]},
              front]
    if back:
        fields.append({'key': 'card_%s_back' % kind, 'type': 'card_photo', 'required': False, 'side': 'back',
                       'show_if': _answered('card_%s_front' % kind), 'label': 'Now the back',
                       'help': 'Turn the card over.'})
    if plan_label:
        fields.append({'key': kind + '_plan', 'type': 'text', 'required': True, 'max_length': 200,
                       'show_if': in_hand, 'prefill': 'reg', 'label': plan_label})
        known = {'key': kind + '_plan_known', 'type': 'text', 'required': False, 'max_length': 200,
                 'show_if': not_here, 'label': plan_label + ' (if you know it)'}
        if plan_help:
            fields[-1]['help'] = plan_help
            known['help'] = plan_help
        fields.append(known)
    number = {'key': kind + '_member_id', 'type': 'text', 'required': False, 'max_length': 60, 'show_if': in_hand,
              'mask': True, 'label': id_label,
              'help': 'Exactly as it is on the card. If it is hard to read, leave it: we will copy it from the '
                      'picture.'}
    if kind == 'medicare':
        number['format'] = 'mbi'
        number['help'] = ('The 11 letters and numbers on the red, white and blue card. If it is hard to read, '
                          'leave it: we will copy it from the picture.')
    fields.append(number)
    if group:
        fields.append({'key': kind + '_group', 'type': 'text', 'required': False, 'max_length': 60,
                       'show_if': in_hand, 'prefill': 'reg', 'label': 'Group number (if there is one)'})
    if subscriber:
        mine = kind + '_in_your_name'
        other = {'all': [has, {'key': mine, 'equals': False}]}
        who = kind + '_subscriber'
        typed = {'all': [other, _typed_in(who + '_pick')]}
        fields += [
            {'key': mine, 'type': 'yesno', 'required': True, 'show_if': has,
             'label': 'Is the insurance in your name?',
             'help': "For a child, choose No: it is in a parent's name."},
            _pick_field(who, 'Whose name is it in?', when=other),
            {'key': who + '_name', 'type': 'text', 'required': True, 'max_length': 200,
             'show_if': typed, 'label': 'Whose name is it in?'},
            {'key': who + '_dob', 'type': 'date', 'required': False, 'show_if': other,
             'label': 'Their date of birth'},
            {'key': who + '_relationship', 'type': 'choice', 'required': True, 'show_if': typed,
             'label': 'They are your…', 'options': SUBSCRIBER_RELATIONSHIPS},
        ]
    return {'title': title, 'fields': fields, 'show_if': {'any': [has, due]}}


def insurance_pages():
    """The insurance questions, shared by Check-in (every visit) and the
    Insurance and address form (sent by hand): any changes; if so, every card
    the patient carries, then each card's number and pictures."""
    return [
        {
            'title': 'Your insurance',
            'fields': [
                {'key': 'insurance_changed', 'type': 'yesno', 'required': True,
                 'show_if': {'key': 'ctx.has_coverage', 'equals': True},
                 'label': 'Any changes to your insurance since your last visit?', 'help': '{coverage_line}'},
                {'key': 'has_insurance', 'type': 'yesno', 'required': True,
                 'show_if': {'any': [{'key': 'ctx.has_coverage', 'not_equals': True},
                                     {'key': 'insurance_changed', 'equals': True}]},
                 'label': 'Do you have health insurance now?',
                 'flag_if': {'equals': False}, 'flag_label': 'No insurance now: offer a Good Faith Estimate'},
                {'key': 'cards', 'type': 'multichoice', 'required': True, 'show_if': _INSURED,
                 'label': 'Which cards do you have?', 'help': 'Tap every card you carry.',
                 'options': [CARD_OPTIONS[k] for k in CARD_KINDS]},
                {'key': 'supplement_ask', 'type': 'choice', 'required': True,
                 'show_if': {'all': [{'key': 'cards', 'any_of': [CARD_MEDICARE]},
                                     {'not': {'key': 'cards', 'any_of': [CARD_ADVANTAGE, CARD_SUPPLEMENT]}}]},
                 'label': 'Do you have a Medicare supplement?',
                 'help': "A second card that pays what Medicare doesn't. Sometimes called Medigap.",
                 'options': ['Yes', 'No', 'Not sure']},
            ],
        },
        _card_page('medicare', 'Your red, white and blue card', id_label='Medicare number', back=False),
        _card_page('advantage', 'Your Medicare Advantage card', plan_label='Plan name',
                   plan_help='The company on the card, for example Priority Health Medicare.', group=True),
        _card_page('supplement', 'Your Medicare supplement card', plan_label='Company name'),
        _card_page('rx', 'Your prescription card', plan_label='Plan name', back=False, read_rx=True),
        _card_page('medicaid', 'Your Medicaid card', plan_label='Health plan name',
                   plan_help='The plan on the card, or "Medicaid".', id_label='Medicaid ID'),
        _card_page('other', 'Your insurance card', plan_label='Insurance company or plan name', group=True,
                   subscriber=True),
    ]


# The injury question ("Is today's visit because of a car accident, a work
# injury…") was removed 2026-12-09 (owner: "we don't need the accident
# questions"). Answers already filed keep the key `injury`; nothing reads it.
WHO_BROUGHT = [
    {'key': 'who_brought', 'type': 'choice', 'required': True, 'show_if': MINOR,
     'label': 'Who brought {first_name} today?', 'options_from': 'who_brought_options',
     'options_tail': ['Someone else'],
     'flag_if': {'equals': 'Someone else'},
     'flag_label': 'Brought by an adult who is not on the parents or adults list'},
    {'key': 'who_brought_name', 'type': 'text', 'required': True, 'max_length': 200,
     'show_if': {'key': 'who_brought', 'equals': 'Someone else'}, 'label': 'Their name'},
]

_ADDRESS_NEW = {'any': [{'key': 'ctx.has_address', 'not_equals': True},
                        {'key': 'address_same', 'equals': 'No, it changed'}]}


def _address_fields(prefix, show_if, label_suffix=''):
    rule = show_if
    return [
        {'key': prefix + 'line1', 'type': 'text', 'required': True, 'max_length': 200, 'show_if': rule,
         'prefill': 'reg', 'label': 'Street address' + label_suffix},
        {'key': prefix + 'line2', 'type': 'text', 'required': False, 'max_length': 200, 'show_if': rule,
         'prefill': 'reg', 'label': 'Apartment or unit (if any)'},
        {'key': prefix + 'city', 'type': 'text', 'required': True, 'max_length': 100, 'show_if': rule,
         'prefill': 'reg', 'label': 'City'},
        {'key': prefix + 'state', 'type': 'text', 'required': True, 'max_length': 2, 'format': 'state',
         'show_if': rule, 'prefill': 'reg', 'label': 'State (two letters)'},
        {'key': prefix + 'zip', 'type': 'text', 'required': True, 'max_length': 10, 'format': 'zip',
         'show_if': rule, 'prefill': 'reg', 'label': 'ZIP code'},
    ]


def visit_pages():
    """The photo ID (when one is due) and the address check."""
    return [
        {
            'title': 'Your photo ID',
            'show_if': {'key': 'ctx.id_due', 'equals': True},
            'fields': [
                {'key': 'id_kind', 'type': 'choice', 'required': True,
                 'label': 'Now your photo ID.',
                 'help': 'A driver’s license or state ID is best. For a child, use the ID of the parent or '
                         'guardian filling this in.',
                 'options': ["Driver's license or state ID", 'Passport', 'Other photo ID',
                             "I don't have it with me"]},
                {'key': 'id_front', 'type': 'card_photo', 'required': True, 'side': 'front',
                 'show_if': {'key': 'id_kind', 'any_of': ["Driver's license or state ID", 'Passport',
                                                          'Other photo ID']},
                 'label': 'The front of your ID', 'help': 'Hold the front up to the camera.'},
                {'key': 'id_back', 'type': 'card_photo', 'required': False, 'side': 'back', 'barcode': True,
                 'show_if': {'key': 'id_kind', 'equals': "Driver's license or state ID"},
                 'label': 'Now turn it over', 'help': 'So we can see the barcode.'},
            ],
        },
        {
            'title': 'Where you live',
            'fields': [
                {'key': 'address_same', 'type': 'choice', 'required': True,
                 'show_if': {'key': 'ctx.has_address', 'equals': True},
                 'label': 'Is this where you live now?', 'help': '{address_line}',
                 'options': ['Yes', 'No, it changed']},
            ] + _address_fields('', _ADDRESS_NEW) + [
                {'key': 'home2', 'carry': True, 'type': 'yesno', 'required': True, 'show_if': MINOR,
                 'label': 'Does {first_name} live in a second home part of the time?'},
            ] + _address_fields('home2_', {'key': 'home2', 'equals': True}, ' of the second home') + [
                {'key': 'mail_elsewhere', 'carry': True, 'type': 'yesno', 'required': True,
                 'label': 'Do you get mail somewhere else?'},
            ] + _address_fields('mail_', {'key': 'mail_elsewhere', 'equals': True}, ' for mail'),
        },
    ]


COVERAGE = {
    'key': 'coverage',
    'version': 2,
    'title': 'Insurance and address',
    'intro': 'A quick check of your insurance and address. If nothing changed, it takes a few taps.',
    'minutes': 2,
    'registration': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': insurance_pages() + [
        {'title': "Today's visit", 'fields': WHO_BROUGHT},
    ] + visit_pages(),
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# The registration bundle: welcome, contact, who pays (the emergency contacts
# and the patient advocate are forms of their own since 2026-12-05, sent with
# it),
# care, payment, privacy notice — one signature.
# ---------------------------------------------------------------------------

WELCOME = (
    "We are a Patient-Centered Medical Home. That means your care team gets to know you and helps "
    "coordinate all of your care, including care from specialists, hospitals, and services in the "
    "community.\n\n"
    "What we do for you: listen to you and make a care plan with you; keep track of your tests and tell "
    "you the results, normal or not; help you get the care you need, when you need it, and help you find "
    "support in the community; remind you about checkups, screenings, and vaccines.\n\n"
    "What we ask of you: tell us about all of your medicines, supplements, and other doctors; bring your "
    "questions, and tell us if the plan isn't working for you; call us first when you have a health "
    "problem, unless it is an emergency; let us know when your address, phone, or insurance changes; bring "
    "your insurance card and a photo ID to your first visit and whenever they change.\n\n"
    "Reaching us: office hours {office_hours}. Phone {office_phone}. {after_hours_line} For an emergency, "
    "call 911 or go to the nearest emergency room.\n\n"
    "If you need an interpreter, sign language, or help reading, tell us. It is free. "
    "Ayuda con el idioma gratis: avísenos."
)

CARE_TEXT = (
    "Agreement for care\n\n"
    "I agree to receive care from {practice_name}. That includes the physicians, nurse practitioners, "
    "physician assistants, nurses, medical assistants, and other staff who work with them.\n\n"
    "What this covers: examinations, routine tests (such as blood and urine tests), X-ray and other imaging "
    "orders, injections, vaccines, and treatments my care team recommends. For a procedure with special "
    "risks, my clinician will explain it, and I will be asked to agree to it separately. Before each "
    "vaccine, I will be given the official information sheet about it.\n\n"
    "My choices: I may ask questions at any time. I may say no to any test or treatment, and I may stop care "
    "at any time. No one can promise a particular result.\n\n"
    "Visits by video or phone (telehealth): some visits may be done by video or phone. I agree to "
    "telehealth when I choose a telehealth visit. I may ask for an in-person visit instead. A telehealth "
    "visit can have limits, such as no physical exam.\n\n"
    "Photos: we take a photo of me for my record, so staff can make sure they have the right person. My "
    "clinician may also take photos of a skin problem or wound for my record.\n\n"
    "Chaperones: a chaperone is present for the exams of all female patients. Any patient may ask for a "
    "chaperone at any exam.\n\n"
    "Vaccine registry: we report vaccines to the Michigan Care Improvement Registry (MCIR) as Michigan law "
    "requires.\n\n"
    "Sharing for my care: my care team may share my information with other clinicians, hospitals, labs, and "
    "pharmacies that are caring for me. The law allows this without a separate form.\n\n"
    "After hours and emergencies: this office is not an emergency room. {after_hours_line} In an emergency, "
    "I should call 911 or go to the nearest emergency room."
)

PAYMENT_TEXT = (
    "Payment agreement\n\n"
    "I authorize my insurance to pay {practice_name} directly for my care. I authorize the practice to send "
    "my insurance the information it needs to pay my claims.\n\n"
    "I understand I am responsible for copays, deductibles, and coinsurance; care my insurance does not "
    "cover; and the whole bill if I have no insurance. Copays are due at the time of the visit. I will tell "
    "the practice when my insurance or address changes.\n\n"
    "Medicare: I request that payment of authorized Medicare benefits be made either to me or on my behalf "
    "to {practice_name} for any services furnished to me by that provider. I authorize any holder of medical "
    "information about me to release to the Centers for Medicare & Medicaid Services and its agents any "
    "information needed to determine these benefits or the benefits payable for related services.\n\n"
    "Car accidents and work injuries: if my visit is because of a car accident, I will tell the practice. "
    "In Michigan, my auto insurance may have to pay first. If my visit is because of a work injury, "
    "workers' compensation may pay. Either way, I will give the practice the claim information.\n\n"
    "If I don't have insurance or don't use it: I have the right to receive a \"Good Faith Estimate\" "
    "explaining how much my medical care will cost. I may ask for one before my visit.\n\n"
    "Missed appointments: we do not charge a fee for missed appointments. Please call us if you can't come, "
    "so we can offer the time to another patient."
)

_GUARANTOR_TYPED = {'all': [{'key': 'guarantor', 'equals': True}, _typed_in('guarantor_pick')]}

REGISTRATION = {
    'key': 'registration',
    'version': 2,
    'resign_from_version': 1,
    'consent_kind': 'registration',
    'title': 'Registration',
    'intro': 'Welcome to {practice_name}. These forms take about five minutes.',
    'minutes': 5,
    'registration': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'Welcome to your medical home',
            'intro': WELCOME,
            'fields': [
                {'key': 'welcome_read', 'type': 'agree', 'required': True,
                 'label': 'I have read how we work together.'},
            ],
        },
        {
            'title': 'How we contact you',
            'fields': [
                {'key': 'voicemail', 'carry': True, 'type': 'choice', 'required': True,
                 'label': 'May we leave a detailed message (results, instructions) on your phone?',
                 'options': ['Yes', 'Only ask me to call back']},
                {'key': 'texts', 'carry': True, 'type': 'yesno', 'required': True,
                 'label': 'May we send appointment reminders and messages by text?',
                 'help': 'Message and data rates may apply. Reply STOP to stop.'},
                {'key': 'email_ok', 'carry': True, 'type': 'yesno', 'required': True, 'label': 'May we email you?',
                 'help': 'Email may not be private.'},
            ],
        },
        {
            'title': 'Paying for care',
            'show_if': NOT_MINOR,
            'fields': [
                {'key': 'guarantor', 'carry': True, 'type': 'yesno', 'required': True,
                 'label': 'Does someone else pay your medical bills?'},
                _pick_field('guarantor', 'Who pays them?', when={'key': 'guarantor', 'equals': True}),
                {'key': 'guarantor_name', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': _GUARANTOR_TYPED, 'label': 'Their name'},
                {'key': 'guarantor_relationship', 'type': 'choice', 'required': True,
                 'show_if': _GUARANTOR_TYPED, 'label': 'Their relationship to you',
                 'options': RELATIONSHIPS},
                {'key': 'guarantor_phone', 'type': 'phone', 'required': False,
                 'show_if': _GUARANTOR_TYPED, 'label': 'Their phone number'},
                {'key': 'guarantor_address', 'carry': True, 'type': 'text', 'required': False, 'max_length': 300,
                 'show_if': {'key': 'guarantor', 'equals': True}, 'label': 'Their mailing address'},
            ],
        },
        {
            'title': 'Agreement for care',
            'fields': [
                {'key': 'care_consent', 'type': 'consent', 'required': True, 'options': AGREE,
                 'label': 'Agreement for care',
                 'summary': 'You agree to care from our clinicians and staff. You can ask questions, say no to '
                            'anything, and ask for a chaperone. A chaperone is present for the exams of all '
                            'female patients. Telehealth visits are your choice.',
                 'document_text': CARE_TEXT,
                 'flag_if': {'equals': TALK}, 'flag_label': 'Wants to talk to staff about the agreement for care'},
            ],
        },
        {
            'title': 'Payment agreement',
            'fields': [
                {'key': 'payment_consent', 'type': 'consent', 'required': True, 'options': AGREE,
                 'label': 'Payment agreement',
                 'summary': 'Your insurance pays us directly. You pay copays at the visit and anything your '
                            'insurance doesn’t cover. We don’t charge for missed appointments.',
                 'document_text': PAYMENT_TEXT,
                 'flag_if': {'equals': TALK}, 'flag_label': 'Wants to talk to staff about the payment agreement'},
            ],
        },
        {
            'title': 'Privacy notice',
            'fields': [
                {'key': 'privacy_ack', 'type': 'consent', 'required': True,
                 'options': ['I was offered a copy of the notice', TALK],
                 'print_text': False,  # the notice is its own document, never inside the form
                 'label': 'Notice of Privacy Practices',
                 'summary': 'Our Notice of Privacy Practices explains how we use and share your health '
                            'information, and your rights. Tap Read the full text to see it. You may ask for a '
                            'paper copy at any time. Questions: our Privacy Officer, {privacy_officer}, '
                            '{privacy_phone}.',
                 'document_text': NOTICE_OF_PRIVACY_PRACTICES,
                 'flag_if': {'equals': TALK}, 'flag_label': 'Wants to talk to staff about the privacy notice'},
            ],
        },
        signature_page(),
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# People we may talk with (HIPAA 164.510(b)) — its own signature.
# ---------------------------------------------------------------------------

MAX_PEOPLE = 4


def _people_fields():
    out = []
    for n in range(1, MAX_PEOPLE + 1):
        prefix = 'person%d' % n
        asked = None if n == 1 else {'key': 'add_person%d' % n, 'equals': True}
        typed = _answered(prefix + '_name')
        rule = _named(prefix)
        out.append(_pick_field(prefix, 'Who may we talk with?' if n == 1 else 'Who else?', when=asked,
                               no_one=n == 1))
        out.append({'key': prefix + '_name', 'type': 'text', 'required': n > 1, 'max_length': 200,
                    'show_if': _both(asked, _typed_in(prefix + '_pick')),
                    'label': 'Name' if n > 1 else 'Name of someone we may talk with',
                    'help': None if n > 1 else 'Leave this blank if there is no one.'})
        out += [
            {'key': prefix + '_relationship', 'type': 'choice', 'required': True, 'show_if': typed,
             'label': 'Their relationship to you', 'options': RELATIONSHIPS},
            {'key': prefix + '_phone', 'type': 'phone', 'required': False, 'show_if': typed,
             'label': 'Their phone number'},
            {'key': prefix + '_hears', 'type': 'choice', 'required': True, 'show_if': rule, 'prefill': 'reg',
             'label': 'They may hear', 'options': ['Everything', 'Only appointments and billing']},
            # From the record only (2026-12-11): last year's first person may
            # not be this year's, so a past answer is never carried here.
            {'key': prefix + '_voicemail', 'type': 'yesno', 'required': True, 'show_if': rule,
             'prefill': 'reg', 'label': 'May we leave detailed messages for them?'},
            {'key': prefix + '_pickup', 'type': 'yesno', 'required': True, 'show_if': rule,
             'prefill': 'reg', 'label': 'May they pick up prescriptions or records for you?'},
        ]
        if n < MAX_PEOPLE:
            out.append({'key': 'add_person%d' % (n + 1), 'type': 'yesno', 'required': True, 'show_if': rule,
                        'prefill': 'reg', 'label': 'Add another person?'})
    for field in out:
        if field.get('help') is None:
            field.pop('help', None)
    return out


_SOMEONE_LISTED = {'any': [_named('person1')] +
                   [{'key': 'keep_parent_%d' % n, 'equals': True} for n in range(1, 5)]}

SHARING = {
    'key': 'sharing',
    'version': 2,
    'resign_from_version': 1,
    'consent_kind': 'sharing_people',
    'expires_days': 365,
    'title': 'People we may talk with',
    'intro': 'Who may talk with us about your care. It takes a minute.',
    'minutes': 1,
    'registration': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': "You're 18 now",
            'show_if': {'key': 'ctx.turned_18', 'equals': True},
            'intro': 'You’re 18 now. That means you make your own health care decisions, and your health '
                     'information is yours.',
            'fields': [
                {'key': 'keep_parent_%d' % n, 'type': 'yesno', 'required': True,
                 'show_if': {'key': 'ctx.parent_count', 'at_least': n},
                 'label': 'Do you want {parent_%d} to keep being able to talk with us about your care?' % n}
                for n in range(1, 5)
            ],
        },
        {
            'title': 'People we may talk with',
            'intro': 'These people may talk with your care team about your health and care. They may make '
                     'appointments for you and hear test results and instructions. You do not need to list '
                     'your other doctors: the law lets your care team share with clinicians who are treating '
                     'you.',
            'fields': _people_fields(),
        },
        signature_page(show_if=_SOMEONE_LISTED),
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# A minor's parents and the adults who may bring the child — signed by a
# legal parent or guardian (counsel 2026-12-03: on the iPad is fine; a
# step-parent has no authority by marriage alone).
# ---------------------------------------------------------------------------

MAX_PARENTS = 4
MAX_ADULTS = 3


def _parent_fields():
    out = []
    for n in range(1, MAX_PARENTS + 1):
        name = 'parent%d_name' % n
        rule = _answered(name)
        first = {'key': name, 'type': 'text', 'required': True, 'max_length': 200, 'prefill': 'reg',
                 'label': 'Parent’s full name' if n == 1 else 'Next parent’s full name'}
        if n > 1:
            first['show_if'] = {'key': 'add_parent%d' % n, 'equals': True}
        out.append(first)
        out += [
            {'key': 'parent%d_relationship' % n, 'type': 'choice', 'required': True, 'show_if': rule,
             'prefill': 'reg', 'label': 'They are {first_name}’s…', 'options': PARENT_RELATIONSHIPS},
            {'key': 'parent%d_legal' % n, 'type': 'yesno', 'required': True, 'show_if': rule,
             'label': 'Is this person a legal parent or court-appointed guardian?',
             'help': 'A step-parent is not, unless they adopted {first_name}.'},
            {'key': 'parent%d_lives' % n, 'type': 'choice', 'required': True, 'show_if': rule,
             'label': 'Does {first_name} live with them?', 'options': ['Yes', 'Part of the time', 'No']},
            {'key': 'parent%d_phone' % n, 'type': 'phone', 'required': False, 'show_if': rule, 'prefill': 'reg',
             'label': 'Their phone number'},
            {'key': 'parent%d_email' % n, 'type': 'email', 'required': False, 'show_if': rule, 'prefill': 'reg',
             'label': 'Their email (if any)'},
            {'key': 'parent%d_insurance' % n, 'type': 'yesno', 'required': True, 'show_if': rule,
             'label': 'Do they carry {first_name}’s insurance?'},
            {'key': 'parent%d_bills' % n, 'type': 'yesno', 'required': True, 'show_if': rule,
             'label': 'Do they pay the bills?'},
        ]
        if n < MAX_PARENTS:
            out.append({'key': 'add_parent%d' % (n + 1), 'type': 'yesno', 'required': True, 'show_if': rule,
                        'label': 'Does {first_name} have another parent or step-parent to list?'})
    return out


def _adult_fields():
    out = []
    for n in range(1, MAX_ADULTS + 1):
        name = 'adult%d_name' % n
        rule = _answered(name)
        first = {'key': name, 'type': 'text', 'required': True, 'max_length': 200, 'label': 'Their full name',
                 'show_if': {'key': 'wants_adults', 'equals': True} if n == 1 else
                 {'key': 'add_adult%d' % n, 'equals': True}}
        out.append(first)
        out += [
            {'key': 'adult%d_relationship' % n, 'type': 'choice', 'required': True, 'show_if': rule,
             'label': 'Their relationship to {first_name}', 'options': ADULT_RELATIONSHIPS},
            {'key': 'adult%d_phone' % n, 'type': 'phone', 'required': False, 'show_if': rule,
             'label': 'Their phone number'},
            {'key': 'adult%d_may' % n, 'type': 'multichoice', 'required': True, 'show_if': rule,
             'label': 'They may agree to', 'options': CARE_KINDS},
        ]
        if n < MAX_ADULTS:
            out.append({'key': 'add_adult%d' % (n + 1), 'type': 'yesno', 'required': True, 'show_if': rule,
                        'label': 'Add another adult?'})
    return out


MINOR_FAMILY = {
    'key': 'minor_family',
    'version': 1,
    'resign_from_version': 1,
    'consent_kind': 'minor_parents',
    'title': "{first_name}'s parents",
    'intro': 'A parent or guardian fills this in. It takes about two minutes.',
    'minutes': 2,
    'registration': True,
    'minor_only': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': "{first_name}'s parents",
            'intro': 'Please list all of {first_name}’s parents, including step-parents.',
            'fields': _parent_fields(),
        },
        {
            'title': 'Court orders and foster care',
            'fields': [
                {'key': 'court_order', 'type': 'yesno', 'required': True,
                 'label': 'Is there a court order about {first_name}’s care or records?',
                 'help': 'Custody, guardianship, or a protective order. If yes, please bring a copy; staff will '
                         'add it to the chart.',
                 'flag_if': {'equals': True}, 'flag_label': 'Court order: ask for a copy to scan'},
                {'key': 'foster', 'type': 'yesno', 'required': True, 'label': 'Is {first_name} in foster care?',
                 'help': 'Staff will photograph the medical authorization card from the caseworker.',
                 'flag_if': {'equals': True},
                 'flag_label': 'Foster care: photograph the DHS-3762 card (routine and emergency care only)'},
            ],
        },
        {
            'title': 'Adults who may bring {first_name}',
            'intro': 'You can list adults who may bring {first_name} to us when you are not there, such as a '
                     'grandparent, step-parent or sitter. They may agree to the care you mark and hear about '
                     'that visit. This lasts 180 days, unless you end it sooner. You remain {first_name}’s '
                     'parent or guardian, and we may contact you at any time. Some care a teenager may get on '
                     'their own under Michigan law, such as certain counseling, sexual health, pregnancy, and '
                     'substance use care, is not covered.',
            'fields': [
                {'key': 'wants_adults', 'type': 'yesno', 'required': True,
                 'label': 'Would you like to list adults who may bring {first_name}?'},
            ] + _adult_fields(),
        },
        signature_page(adult_signers=False),
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# Sending records to someone not treating the patient (HIPAA 164.508) —
# sent by staff when the request comes up, recipient filled in.
# ---------------------------------------------------------------------------

RELEASE_TERMS = (
    "What I understand\n\n"
    "This permission ends on the date I chose on this form.\n\n"
    "I may cancel it at any time by telling the practice in writing or in person; staff will record it. "
    "Canceling does not undo anything already shared. Questions: our Privacy Officer, {privacy_officer}, "
    "{privacy_phone}.\n\n"
    "My care, payment, and insurance do not depend on whether I sign this form.\n\n"
    "Once information is shared with someone outside the practice, the privacy law may no longer protect "
    "it, and they could share it again. Records from an alcohol or drug treatment program carry their own "
    "federal limits on sharing again.\n\n"
    "This form does not cover psychotherapy notes.\n\n"
    "I may have a copy of this form."
)

RELEASE = {
    'key': 'release',
    'version': 1,
    'resign_from_version': 1,
    'consent_kind': 'records_release',
    'title': 'Sending your records',
    'intro': 'You asked us to send your records to: {recipient_line}',
    'minutes': 2,
    'registration': True,
    'needs_recipient': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'What to send',
            'fields': [
                {'key': 'release_scope', 'type': 'choice', 'required': True, 'label': 'Send',
                 'options': ['My whole record', 'Records from certain dates', 'Only certain parts']},
                {'key': 'release_from', 'type': 'date', 'required': True,
                 'show_if': {'key': 'release_scope', 'equals': 'Records from certain dates'}, 'label': 'From'},
                {'key': 'release_to', 'type': 'date', 'required': True,
                 'show_if': {'key': 'release_scope', 'equals': 'Records from certain dates'}, 'label': 'To'},
                {'key': 'release_parts', 'type': 'multichoice', 'required': True,
                 'show_if': {'key': 'release_scope', 'equals': 'Only certain parts'}, 'label': 'Which parts?',
                 'options': ['Visit notes', 'Test results', 'Imaging reports', 'Vaccine record', 'Other']},
                {'key': 'release_parts_other', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': {'key': 'release_parts', 'any_of': ['Other']}, 'label': 'What else?'},
                {'key': 'release_purpose', 'type': 'choice', 'required': True, 'label': 'Why?',
                 'options': ['At my request', 'School, camp, or sports', 'Work or disability', 'Insurance',
                             'Legal', 'Other']},
                {'key': 'release_purpose_other', 'type': 'text', 'required': True, 'max_length': 100,
                 'show_if': {'key': 'release_purpose', 'equals': 'Other'}, 'label': 'What is it for?'},
                {'key': 'release_sensitive', 'type': 'multichoice', 'required': False,
                 'label': 'Sensitive information is sent only if you tick it',
                 'options': ['Mental health', 'Alcohol or drug use treatment',
                             'HIV/AIDS and sexually transmitted infections', 'Genetic testing']},
                {'key': 'release_ends', 'type': 'choice', 'required': True, 'label': 'This permission ends',
                 'options': ['One year after I sign', 'On a date I choose']},
                {'key': 'release_end_date', 'type': 'date', 'required': True,
                 'show_if': {'key': 'release_ends', 'equals': 'On a date I choose'}, 'label': 'End date'},
                {'key': 'release_terms', 'type': 'consent', 'required': True, 'options': AGREE,
                 'label': 'What I understand',
                 'summary': 'You can cancel this at any time. Your care never depends on signing it. Once '
                            'shared, the receiver could share it again.',
                 'document_text': RELEASE_TERMS,
                 'flag_if': {'equals': TALK}, 'flag_label': 'Wants to talk to staff about the records release'},
            ],
        },
        signature_page(copy=True),
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# Get my records from my other doctors (2026-12-04, PLAN_OUTSIDE_STUDY_
# REPORTS_2026-12.md step 4; the owner's go-ahead relayed by that session).
# The opposite direction from RELEASE: outside providers send records TO the
# practice. Its own document and signature. The records-request faxes attach
# the current unrevoked ConsentRecord of kind 'records_from_others'.
# ---------------------------------------------------------------------------

RECORDS_FROM_OTHERS_TEXT = (
    "Send my health records to my primary care doctor\n\n"
    "I ask every doctor, hospital, imaging center, laboratory, eye doctor and other health care provider "
    "who has cared for me to send copies of my health records to: {practice_name}, {physician_name}, "
    "{practice_address} · Fax {practice_fax}.\n\n"
    "What to send: test results and reports, including imaging (such as mammograms and CT scans), bone "
    "density scans, eye exams, colonoscopy and other procedure reports, and pathology; consult and office "
    "notes; and hospital and emergency room records.\n\n"
    "Not included: records of substance use disorder treatment from a federally assisted program, "
    "psychotherapy notes, and HIV or sexually transmitted infection test results.\n\n"
    "Why: so my primary care doctor has my records for my care.\n\n"
    "How long: until I am no longer a patient of {practice_name}, or until I cancel it in writing.\n\n"
    "I can cancel this at any time by telling {practice_name} in writing. Canceling does not undo records "
    "already sent. Questions: our Privacy Officer, {privacy_officer}, {privacy_phone}.\n\n"
    "Signing is my choice. My care at {practice_name} does not depend on it.\n\n"
    "Records sent under this form may be shared again by whoever receives them, and federal privacy rules "
    "may no longer protect them once they are.\n\n"
    "I can ask for a copy of this form."
)

RECORDS_FROM_OTHERS = {
    'key': 'records_from_others',
    'version': 2,
    'resign_from_version': 1,
    'consent_kind': 'records_from_others',
    # Signed once (owner 2026-12-05): no end date; it ends when the patient cancels it
    # or leaves the practice. Staff send it again only when needed.
    'once': True,
    'title': 'Get my records from my other doctors',
    'intro': 'So your other doctors can send us your records. It takes a minute.',
    'minutes': 1,
    'registration': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'Get my records from my other doctors',
            'fields': [
                {'key': 'records_consent', 'type': 'consent', 'required': True,
                 'options': ['I agree', 'No thanks', TALK],
                 'label': 'Send my health records to my primary care doctor',
                 'summary': 'Lets every provider who has cared for you send us your records, until you cancel it. '
                            'Signing is your choice; your care never depends on it.',
                 'document_text': RECORDS_FROM_OTHERS_TEXT,
                 'flag_if': {'equals': TALK},
                 'flag_label': 'Wants to talk to staff about getting records from other doctors'},
            ],
        },
        signature_page(copy=True, show_if={'key': 'records_consent', 'equals': 'I agree'}),
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# A teen's private page (ages 14–17, after the parent steps away). Answers
# are shown on the Mac to physicians and mid-levels only.
# ---------------------------------------------------------------------------

TEEN_PRIVATE = {
    'key': 'teen_private',
    'version': 1,
    'title': 'Just for you',
    'intro': 'Please ask your parent to step away for a moment. Your answers here go only to your doctor. '
             'They are not shown to your parent.',
    'minutes': 1,
    'registration': True,
    'private': True,
    'min_age': 14,
    'max_age': 17,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'Just for you',
            'fields': [
                {'key': 'teen_phone', 'type': 'phone', 'required': False,
                 'label': 'Is there a phone number where we can reach you privately?'},
                {'key': 'teen_time_alone', 'type': 'yesno', 'required': True,
                 'label': 'Would you like some time alone with your doctor today?',
                 'flag_if': {'equals': True}, 'flag_label': 'Teen would like time alone with the doctor'},
            ],
        },
    ],
    'done': 'Thank you. Please hand the iPad back.',
}

# ---------------------------------------------------------------------------
# Emergency contacts and the patient advocate: forms of their own (owner
# 2026-12-05), sent with Registration and by themselves whenever something
# changes. Neither is signed.
# ---------------------------------------------------------------------------

MAX_EMERGENCY = 2
_EMERGENCY_ASK = {'any': [{'key': 'ctx.has_emergency', 'not_equals': True},
                          {'key': 'emergency_same', 'equals': 'Something changed'}]}


def _emergency_fields():
    out = [{'key': 'emergency_same', 'type': 'choice', 'required': True,
            'show_if': {'key': 'ctx.has_emergency', 'equals': True},
            'label': 'Are these still your emergency contacts?', 'help': '{emergency_line}',
            'options': ['Still the same', 'Something changed']}]
    for n in range(1, MAX_EMERGENCY + 1):
        prefix = 'emergency%d' % n
        typed = _answered(prefix + '_name')
        if n == 1:
            asked = _EMERGENCY_ASK
            out.append(_pick_field(prefix, 'Who should we call in an emergency?', when=asked, no_one=True))
            out.append({'key': prefix + '_name', 'type': 'text', 'required': False, 'max_length': 200,
                        'show_if': _both(asked, _typed_in(prefix + '_pick')), 'label': 'Emergency contact: name',
                        'help': 'Leave this blank if there is no one.'})
        else:
            asked = {'key': 'emergency%d_add' % n, 'equals': True}
            out.append({'key': 'emergency%d_add' % n, 'type': 'yesno', 'required': True,
                        'show_if': _named('emergency%d' % (n - 1)),
                        'label': 'Add a second emergency contact?'})
            out.append(_pick_field(prefix, 'Who is the second person?', when=asked))
            out.append({'key': prefix + '_name', 'type': 'text', 'required': True, 'max_length': 200,
                        'show_if': _both(asked, _typed_in(prefix + '_pick')), 'label': 'Their name'})
        out += [
            {'key': prefix + '_relationship', 'type': 'choice', 'required': True, 'show_if': typed,
             'label': 'They are your…', 'options': RELATIONSHIPS},
            {'key': prefix + '_phone', 'type': 'phone', 'required': True, 'show_if': typed,
             'label': 'Their phone number'},
        ]
    return out


EMERGENCY_CONTACTS = {
    'key': 'emergency_contacts',
    'version': 1,
    'title': 'Emergency contacts',
    'intro': 'Who we should call in an emergency. It takes a minute.',
    'minutes': 1,
    'registration': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'Emergency contacts',
            'intro': 'Being an emergency contact does not by itself let someone hear about your care.',
            'fields': _emergency_fields(),
        },
    ],
    'done': 'Thank you.',
}

_HAS_ADVOCATE = {'key': 'advocate', 'equals': 'Yes'}
# "Yes" to a second person only counts while there is a first.
_HAS_SUCCESSOR = {'all': [_HAS_ADVOCATE, {'key': 'successor', 'equals': True}]}
_ADVOCATE_TYPED = {'all': [_HAS_ADVOCATE, _typed_in('advocate_pick')]}
_SUCCESSOR_TYPED = {'all': [_HAS_SUCCESSOR, _typed_in('successor_pick')]}

ADVOCATE = {
    'key': 'advocate',
    'version': 1,
    'title': 'Patient advocate',
    'intro': 'Who makes medical decisions for you if you can’t. It takes a minute.',
    'minutes': 1,
    'registration': True,
    'adult_only': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'Patient advocate',
            'fields': [
                {'key': 'advocate', 'type': 'choice', 'required': True, 'prefill': 'reg',
                 'label': 'Do you have a patient advocate?',
                 'help': 'A patient advocate (sometimes called a health care power of attorney) is someone '
                         'you have named in writing to make medical decisions for you if you can’t.',
                 'options': ['Yes', 'No', "I'm not sure"]},
                _pick_field('advocate', 'Who is your patient advocate?', when=_HAS_ADVOCATE,
                            help='Please bring a copy of the paper next time, and we’ll add it to your record.'),
                {'key': 'advocate_name', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': _ADVOCATE_TYPED, 'label': 'Their name',
                 'help': 'Please bring a copy of the paper next time, and we’ll add it to your record.'},
                {'key': 'advocate_relationship', 'type': 'choice', 'required': True,
                 'show_if': _ADVOCATE_TYPED, 'label': 'They are your…', 'options': RELATIONSHIPS},
                {'key': 'advocate_phone', 'type': 'phone', 'required': False,
                 'show_if': _ADVOCATE_TYPED, 'label': 'Their phone number'},
                {'key': 'successor', 'carry': True, 'type': 'yesno', 'required': True, 'show_if': _HAS_ADVOCATE,
                 'label': 'Did you also name a second person, in case the first can’t do it?',
                 'help': 'Sometimes called a successor advocate.'},
                _pick_field('successor', 'Who is the second person?', when=_HAS_SUCCESSOR),
                {'key': 'successor_name', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': _SUCCESSOR_TYPED, 'label': 'The second person’s name'},
                {'key': 'successor_relationship', 'type': 'choice', 'required': True,
                 'show_if': _SUCCESSOR_TYPED, 'label': 'They are your…',
                 'options': RELATIONSHIPS},
                {'key': 'successor_phone', 'type': 'phone', 'required': False,
                 'show_if': _SUCCESSOR_TYPED, 'label': 'Their phone number'},
                {'key': 'advocate_info', 'type': 'yesno', 'required': True,
                 'show_if': {'key': 'advocate', 'any_of': ['No', "I'm not sure"]},
                 'label': 'Would you like information about naming one?',
                 'flag_if': {'equals': True}, 'flag_label': 'Wants information about naming a patient advocate'},
            ],
        },
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# Check-in, every visit (owner 2026-12-05): the hospital question PCMH asks
# for, then the insurance and address check that used to be a form of its
# own. The insurance, ID and address pages show only while registration is
# switched on (`ctx.registration`).
# ---------------------------------------------------------------------------

_REG_ON = {'key': 'ctx.registration', 'equals': True}

SINCE_LAST_VISIT = {
    'title': 'Since your last visit',
    'fields': [
        {'key': 'hospital_er', 'type': 'yesno', 'required': True,
         'label': 'Any hospital stays or emergency room visits since your last appointment?',
         'flag_if': {'equals': True},
         'flag_label': 'Hospital stay or ER visit since the last appointment: get the records'},
        {'key': 'hospital_er_kind', 'type': 'choice', 'required': True,
         'show_if': {'key': 'hospital_er', 'equals': True}, 'label': 'Which was it?',
         'options': ['A hospital stay', 'An emergency room visit', 'Both']},
        {'key': 'hospital_er_where', 'type': 'text', 'required': True, 'max_length': 200,
         'show_if': {'key': 'hospital_er', 'equals': True}, 'label': 'Where?',
         'help': 'The name of the hospital.'},
        {'key': 'hospital_er_when', 'type': 'text', 'required': False, 'max_length': 100,
         'show_if': {'key': 'hospital_er', 'equals': True}, 'label': 'About when?',
         'help': 'For example, "two weeks ago" or "in October".'},
        # The wellness forms asked "what for" and now leave the question to
        # Check-in (owner 2026-12-08).
        {'key': 'hospital_er_why', 'type': 'text', 'required': False, 'max_length': 200,
         'show_if': {'key': 'hospital_er', 'equals': True}, 'label': 'What was it for?',
         'help': 'A few words are enough.'},
    ],
}


# The pharmacy (owner 2026-12-08): asked once, then confirmed at each visit
# like the address. The stores offered are the twelve on the area list
# nearest the home address (`emr.pharmacies`); the mail-order list puts the
# insurance's own pharmacy first.
_PHARMACY_PICK = {'any': [{'not': {'key': 'ctx.has_pharmacy', 'equals': True}},
                          {'key': 'pharmacy_same', 'equals': 'No, it changed'}]}
_MAIL_ORDER_ASK = {'any': [{'not': {'key': 'ctx.has_mail_pharmacy', 'equals': True}},
                           {'key': 'mail_order_same', 'equals': 'No'}]}

PHARMACY = {
    'title': 'Your pharmacy',
    'fields': [
        {'key': 'pharmacy_same', 'type': 'choice', 'required': True,
         'show_if': {'key': 'ctx.has_pharmacy', 'equals': True},
         'label': 'Is this still your pharmacy?', 'help': '{pharmacy_line}',
         'options': ['Yes', 'No, it changed']},
        {'key': 'pharmacy_pick', 'type': 'choice', 'required': True, 'show_if': _PHARMACY_PICK,
         'label': 'Which pharmacy do you use?', 'help': 'The nearest are first.',
         'options_from': 'nearby_pharmacies', 'options_tail': [pharmacies.SOMEWHERE_ELSE, pharmacies.NO_LOCAL],
         # The iPad shows the six nearest, then "Show More Choices"
         # (2026-12-11, no "More below"); older iPads show all of them.
         'short_list': 6},
        {'key': 'pharmacy_other', 'type': 'text', 'required': True, 'max_length': 200,
         'show_if': {'key': 'pharmacy_pick', 'equals': pharmacies.SOMEWHERE_ELSE},
         'label': 'Which pharmacy?', 'help': 'Its name and town are enough.'},
        {'key': 'mail_order_same', 'type': 'choice', 'required': True,
         'show_if': {'key': 'ctx.has_mail_pharmacy', 'equals': True},
         'label': 'Do you still get medicines by mail from this pharmacy?', 'help': '{mail_pharmacy_line}',
         'options': ['Yes', 'No']},
        {'key': 'mail_order', 'carry': True, 'type': 'yesno', 'required': True, 'show_if': _MAIL_ORDER_ASK,
         'label': 'Do you get any of your medicines by mail?'},
        {'key': 'mail_order_pick', 'type': 'choice', 'required': True,
         'show_if': {'key': 'mail_order', 'equals': True}, 'label': 'Which mail-order pharmacy?',
         'options_from': 'mail_pharmacies', 'options_tail': [pharmacies.ANOTHER_MAIL], 'short_list': 6},
        {'key': 'mail_order_other', 'type': 'text', 'required': True, 'max_length': 200,
         'show_if': {'key': 'mail_order_pick', 'equals': pharmacies.ANOTHER_MAIL},
         'label': 'Which one?', 'help': 'Its name is enough.'},
    ],
}


def _gated(page, rule):
    page = dict(page)
    page['show_if'] = {'all': [rule, page['show_if']]} if page.get('show_if') else rule
    return page


def checkin_pages(pages):
    """Check-in's own pages with the every-visit questions added: who brought
    a minor on "Today's visit", "Since your last visit" after it, and the
    insurance, photo ID, address and pharmacy pages before "Anything else"."""
    pages = [dict(p) for p in pages]
    first, last = pages[0], pages[-1]
    first['fields'] = list(first['fields']) + [
        dict(f, show_if={'all': [_REG_ON, f['show_if']]}) for f in WHO_BROUGHT]
    middle = [_gated(p, _REG_ON) for p in insurance_pages() + visit_pages() + [PHARMACY]]
    return [first, SINCE_LAST_VISIT] + pages[1:-1] + middle + [last]


REGISTRATION_FORMS = {f['key']: f for f in (COVERAGE, REGISTRATION, EMERGENCY_CONTACTS, ADVOCATE, MINOR_FAMILY,
                                            SHARING, RECORDS_FROM_OTHERS, RELEASE, TEEN_PRIVATE)}
