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

RELATIONSHIPS = ['Spouse or partner', 'Parent', 'Step-parent', 'Child', 'Brother or sister', 'Grandparent',
                 'Friend', 'Caregiver', 'Other']
PARENT_RELATIONSHIPS = ['Mother', 'Father', 'Step-mother', 'Step-father', 'Adoptive parent', 'Legal guardian',
                        'Foster parent', 'Other']
ADULT_RELATIONSHIPS = ['Grandparent', 'Step-parent', 'Aunt or uncle', 'Sitter', 'Other']
CARE_KINDS = ['Checkups', 'Sick visits', 'Vaccines', 'Tests', 'Prescriptions']
SIGNERS_ADULT = ['Me, the patient', 'Legal guardian', 'Patient advocate', 'Other']
SIGNERS_MINOR = ['Legal parent', 'Court-appointed guardian', 'Foster parent', 'Other']
COPY_WITH_EMAIL = ['Email it to me', 'Print it at the front desk', 'No thanks']
COPY_NO_EMAIL = ['Print it at the front desk', 'No thanks']

MINOR = {'key': 'ctx.minor', 'equals': True}
NOT_MINOR = {'not': {'key': 'ctx.minor', 'equals': True}}


def _answered(key):
    return {'key': key, 'answered': True}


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

_CHANGED_OR_NEW = {'any': [{'key': 'coverage_same', 'equals': 'It changed'},
                           {'key': 'has_insurance', 'equals': True}]}
_HAS_ANY = {'all': [{'not': {'key': 'coverage_same', 'equals': "I don't have insurance now"}},
                    {'not': {'key': 'has_insurance', 'equals': False}}]}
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


COVERAGE = {
    'key': 'coverage',
    'version': 1,
    'title': 'Insurance and address',
    'intro': 'A quick check of your insurance and address. If nothing changed, it takes a few taps.',
    'minutes': 2,
    'registration': True,
    'min_app_build': REGISTRATION_MIN_APP_BUILD,
    'photo': None,
    'pages': [
        {
            'title': 'Your insurance',
            'fields': [
                {'key': 'coverage_same', 'type': 'choice', 'required': True,
                 'show_if': {'key': 'ctx.has_coverage', 'equals': True},
                 'label': 'Is this still your insurance?', 'help': '{coverage_line}',
                 'options': ['Still the same', 'It changed', "I don't have insurance now"],
                 'flag_if': {'equals': "I don't have insurance now"},
                 'flag_label': 'No insurance now: offer a Good Faith Estimate'},
                {'key': 'has_insurance', 'type': 'yesno', 'required': True,
                 'show_if': {'key': 'ctx.has_coverage', 'not_equals': True},
                 'label': 'Do you have health insurance?',
                 'flag_if': {'equals': False}, 'flag_label': 'No insurance: offer a Good Faith Estimate'},
                {'key': 'is_medicare', 'type': 'yesno', 'required': True, 'show_if': _CHANGED_OR_NEW,
                 'label': 'Is it Medicare (the red, white and blue card)?'},
                {'key': 'plan', 'type': 'text', 'required': True, 'max_length': 200, 'show_if': _CHANGED_OR_NEW,
                 'prefill': 'reg', 'label': 'Insurance company or plan name'},
                {'key': 'member_id', 'type': 'text', 'required': True, 'max_length': 60,
                 'show_if': _CHANGED_OR_NEW, 'format': 'mbi', 'format_if': {'key': 'is_medicare', 'equals': True},
                 'label': 'Member ID', 'help': 'Exactly as it is on the card.'},
                {'key': 'group_number', 'type': 'text', 'required': False, 'max_length': 60,
                 'show_if': _CHANGED_OR_NEW, 'prefill': 'reg', 'label': 'Group number (if there is one)'},
                {'key': 'in_your_name', 'type': 'yesno', 'required': True, 'show_if': _CHANGED_OR_NEW,
                 'label': 'Is the insurance in your name?',
                 'help': "For a child, choose No: it is in a parent's name."},
                {'key': 'subscriber_name', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': {'key': 'in_your_name', 'equals': False}, 'label': 'Whose name is it in?'},
                {'key': 'subscriber_dob', 'type': 'date', 'required': False,
                 'show_if': {'key': 'in_your_name', 'equals': False}, 'label': 'Their date of birth'},
                {'key': 'subscriber_relationship', 'type': 'choice', 'required': True,
                 'show_if': {'key': 'in_your_name', 'equals': False}, 'label': 'They are your…',
                 'options': ['Spouse or partner', 'Mother', 'Father', 'Step-parent', 'Legal guardian', 'Other']},
                {'key': 'other_insurance', 'type': 'yesno', 'required': True, 'show_if': _HAS_ANY,
                 'label': 'Do you have any other insurance?',
                 'help': 'For example, a Medicare supplement, or a Medicaid health plan card.'},
                {'key': 'plan2', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': {'key': 'other_insurance', 'equals': True}, 'prefill': 'reg',
                 'label': 'Other insurance company or plan name'},
                {'key': 'member_id2', 'type': 'text', 'required': True, 'max_length': 60,
                 'show_if': {'key': 'other_insurance', 'equals': True}, 'label': 'Its member ID'},
            ],
        },
        {
            'title': "Today's visit",
            'fields': [
                {'key': 'injury', 'type': 'choice', 'required': True,
                 'label': 'Is today’s visit because of…',
                 'options': ['A car accident', 'A work injury', 'Another injury someone else may be responsible for',
                             'None of these'],
                 'flag_if': {'any_of': ['A car accident', 'A work injury',
                                        'Another injury someone else may be responsible for']},
                 'flag_label': 'Injury: check who pays (no-fault auto, workers’ compensation)'},
                {'key': 'who_brought', 'type': 'choice', 'required': True, 'show_if': MINOR,
                 'label': 'Who brought {first_name} today?', 'options_from': 'who_brought_options',
                 'options_tail': ['Someone else'],
                 'flag_if': {'equals': 'Someone else'},
                 'flag_label': 'Brought by an adult who is not on the parents or adults list'},
                {'key': 'who_brought_name', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': {'key': 'who_brought', 'equals': 'Someone else'}, 'label': 'Their name'},
            ],
        },
        {
            'title': 'Your insurance card',
            'show_if': {'all': [_HAS_ANY, {'any': [_CHANGED_OR_NEW, {'key': 'ctx.card_due', 'equals': True}]}]},
            'fields': [
                {'key': 'card_with_you', 'type': 'choice', 'required': True,
                 'label': "Let's take a picture of your insurance card.",
                 'options': ['Take a picture', "I don't have it with me"]},
                {'key': 'insurance_card_front', 'type': 'card_photo', 'required': True, 'side': 'front',
                 'show_if': {'key': 'card_with_you', 'equals': 'Take a picture'},
                 'label': 'The front of your card', 'help': 'Hold the front of your card up to the camera.'},
                {'key': 'insurance_card_back', 'type': 'card_photo', 'required': False, 'side': 'back',
                 'show_if': _answered('insurance_card_front'),
                 'label': 'Now the back', 'help': 'Turn the card over.'},
                {'key': 'pharmacy_card', 'type': 'yesno', 'required': True,
                 'label': 'Do you have a separate pharmacy card?',
                 'help': 'Some plans give you a second card for prescriptions.'},
                {'key': 'pharmacy_card_front', 'type': 'card_photo', 'required': True, 'side': 'front',
                 'show_if': {'key': 'pharmacy_card', 'equals': True},
                 'label': 'The front of your pharmacy card', 'read_rx': True},
            ],
        },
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
                {'key': 'home2', 'type': 'yesno', 'required': True, 'show_if': MINOR,
                 'label': 'Does {first_name} live in a second home part of the time?'},
            ] + _address_fields('home2_', {'key': 'home2', 'equals': True}, ' of the second home') + [
                {'key': 'mail_elsewhere', 'type': 'yesno', 'required': True,
                 'label': 'Do you get mail somewhere else?'},
            ] + _address_fields('mail_', {'key': 'mail_elsewhere', 'equals': True}, ' for mail'),
        },
    ],
    'done': 'Thank you.',
}


# ---------------------------------------------------------------------------
# The registration bundle: welcome, contact, patient advocate, who pays,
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

REGISTRATION = {
    'key': 'registration',
    'version': 1,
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
                {'key': 'voicemail', 'type': 'choice', 'required': True,
                 'label': 'May we leave a detailed message (results, instructions) on your phone?',
                 'options': ['Yes', 'Only ask me to call back']},
                {'key': 'texts', 'type': 'yesno', 'required': True,
                 'label': 'May we send appointment reminders and messages by text?',
                 'help': 'Message and data rates may apply. Reply STOP to stop.'},
                {'key': 'email_ok', 'type': 'yesno', 'required': True, 'label': 'May we email you?',
                 'help': 'Email may not be private.'},
                {'key': 'emergency_name', 'type': 'text', 'required': False, 'max_length': 200, 'prefill': 'reg',
                 'label': 'Emergency contact: name',
                 'help': 'Being an emergency contact does not by itself let someone hear about your care.'},
                {'key': 'emergency_relationship', 'type': 'choice', 'required': True,
                 'show_if': _answered('emergency_name'), 'prefill': 'reg',
                 'label': 'Their relationship to you', 'options': RELATIONSHIPS},
                {'key': 'emergency_phone', 'type': 'phone', 'required': True, 'prefill': 'reg',
                 'show_if': _answered('emergency_name'), 'label': 'Their phone number'},
            ],
        },
        {
            'title': 'Planning ahead',
            'show_if': NOT_MINOR,
            'fields': [
                {'key': 'advocate', 'type': 'choice', 'required': True, 'prefill': 'reg',
                 'label': 'Do you have a patient advocate?',
                 'help': 'A patient advocate (sometimes called a health care power of attorney) is someone '
                         'you have named in writing to make medical decisions for you if you can’t.',
                 'options': ['Yes', 'No', "I'm not sure"]},
                {'key': 'advocate_name', 'type': 'text', 'required': True, 'max_length': 200, 'prefill': 'reg',
                 'show_if': {'key': 'advocate', 'equals': 'Yes'}, 'label': 'Their name',
                 'help': 'Please bring a copy of the paper next time, and we’ll add it to your record.'},
                {'key': 'advocate_relationship', 'type': 'choice', 'required': True, 'prefill': 'reg',
                 'show_if': {'key': 'advocate', 'equals': 'Yes'}, 'label': 'Their relationship to you',
                 'options': RELATIONSHIPS},
                {'key': 'advocate_phone', 'type': 'phone', 'required': False, 'prefill': 'reg',
                 'show_if': {'key': 'advocate', 'equals': 'Yes'}, 'label': 'Their phone number'},
                {'key': 'advocate_info', 'type': 'yesno', 'required': True,
                 'show_if': {'key': 'advocate', 'any_of': ['No', "I'm not sure"]},
                 'label': 'Would you like information about naming one?',
                 'flag_if': {'equals': True}, 'flag_label': 'Wants information about naming a patient advocate'},
                {'key': 'guarantor', 'type': 'yesno', 'required': True,
                 'label': 'Does someone else pay your medical bills?'},
                {'key': 'guarantor_name', 'type': 'text', 'required': True, 'max_length': 200,
                 'show_if': {'key': 'guarantor', 'equals': True}, 'label': 'Their name'},
                {'key': 'guarantor_relationship', 'type': 'choice', 'required': True,
                 'show_if': {'key': 'guarantor', 'equals': True}, 'label': 'Their relationship to you',
                 'options': RELATIONSHIPS},
                {'key': 'guarantor_phone', 'type': 'phone', 'required': False,
                 'show_if': {'key': 'guarantor', 'equals': True}, 'label': 'Their phone number'},
                {'key': 'guarantor_address', 'type': 'text', 'required': False, 'max_length': 300,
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
        name = 'person%d_name' % n
        rule = _answered(name)
        out.append({'key': name, 'type': 'text', 'required': n > 1, 'max_length': 200, 'prefill': 'reg',
                    'show_if': None if n == 1 else {'key': 'add_person%d' % n, 'equals': True},
                    'label': 'Name' if n > 1 else 'Name of someone we may talk with',
                    'help': None if n > 1 else 'Leave this blank if there is no one.'})
        out += [
            {'key': 'person%d_relationship' % n, 'type': 'choice', 'required': True, 'show_if': rule,
             'prefill': 'reg', 'label': 'Their relationship to you', 'options': RELATIONSHIPS},
            {'key': 'person%d_phone' % n, 'type': 'phone', 'required': False, 'show_if': rule, 'prefill': 'reg',
             'label': 'Their phone number'},
            {'key': 'person%d_hears' % n, 'type': 'choice', 'required': True, 'show_if': rule, 'prefill': 'reg',
             'label': 'They may hear', 'options': ['Everything', 'Only appointments and billing']},
            {'key': 'person%d_voicemail' % n, 'type': 'yesno', 'required': True, 'show_if': rule,
             'label': 'May we leave detailed messages for them?'},
            {'key': 'person%d_pickup' % n, 'type': 'yesno', 'required': True, 'show_if': rule,
             'label': 'May they pick up prescriptions or records for you?'},
        ]
        if n < MAX_PEOPLE:
            out.append({'key': 'add_person%d' % (n + 1), 'type': 'yesno', 'required': True, 'show_if': rule,
                        'label': 'Add another person?'})
    for field in out:
        if field.get('show_if') is None:
            field.pop('show_if', None)
        if field.get('help') is None:
            field.pop('help', None)
    return out


_SOMEONE_LISTED = {'any': [_answered('person1_name')] +
                   [{'key': 'keep_parent_%d' % n, 'equals': True} for n in range(1, 5)]}

SHARING = {
    'key': 'sharing',
    'version': 1,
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
    "How long: until {one_year_from_today}.\n\n"
    "I can cancel this at any time by telling {practice_name} in writing. Canceling does not undo records "
    "already sent. Questions: our Privacy Officer, {privacy_officer}, {privacy_phone}.\n\n"
    "Signing is my choice. My care at {practice_name} does not depend on it.\n\n"
    "Records sent under this form may be shared again by whoever receives them, and federal privacy rules "
    "may no longer protect them once they are.\n\n"
    "I can ask for a copy of this form."
)

RECORDS_FROM_OTHERS = {
    'key': 'records_from_others',
    'version': 1,
    'resign_from_version': 1,
    'consent_kind': 'records_from_others',
    'expires_days': 365,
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
                 'summary': 'Lets every provider who has cared for you send us your records, for one year. '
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

REGISTRATION_FORMS = {f['key']: f for f in (COVERAGE, REGISTRATION, MINOR_FAMILY, SHARING, RECORDS_FROM_OTHERS,
                                            RELEASE, TEEN_PRIVATE)}
