"""Every check-in form's questions, in words, for the Mac's Help window (2026-12-05).

The forms are data (`emr.check_in_forms`) and change on the server without an
app build, so the Help window asks for them each time it opens instead of
keeping a copy that would drift (`GET /api/checkin/form-questions`). This
module turns a form into what a person reads: each question as the patient
sees it, the kind of answer it takes, when it is asked, and what it flags for
the care team.

**A form that gains something new needs words here.** Every field type, rule
shape, context key (`ctx.*`), placeholder, prefill kind, format and attribute
the forms use either has words below or is listed as not for people
(`NOT_SHOWN_*`). `CheckInFormHelpTests` fails, naming the thing, when a form
uses one that has neither. Nothing here is read by the iPad or changes how a
form behaves.

What a patient would see filled in from their own chart ("{first_name}", the
insurance on file) is shown as a stand-in in brackets. The practice's own
details (`PRACTICE_INFO`) are filled in as the iPad fills them.
"""
import re

from emr import check_in_forms as forms

# ---------------------------------------------------------------------------
# What a patient's own chart fills in, as stand-ins
# ---------------------------------------------------------------------------

PATIENT_STAND_INS = {
    'code_status_line': '[the code status on file, in plain words]',
    'first_name': '[first name]',
    'coverage_line': '[the insurance on file]',
    'card_line_medicare': '[the Medicare card on file]',
    'card_line_advantage': '[the Medicare Advantage card on file]',
    'card_line_supplement': '[the supplement card on file]',
    'card_line_rx': '[the prescription card on file]',
    'card_line_medicaid': '[the Medicaid card on file]',
    'card_line_other': '[the work or other plan on file]',
    'address_line': '[the address on file]',
    'emergency_line': '[the emergency contacts on file]',
    'parent_1': '[first parent on file]',
    'parent_2': '[second parent on file]',
    'parent_3': '[third parent on file]',
    'parent_4': '[fourth parent on file]',
    'recipient_line': '[where staff said the records go]',
    'one_year_from_today': '[one year from today]',
    'pharmacy_line': '[the pharmacy on file]',
    'mail_pharmacy_line': '[the mail-order pharmacy on file]',
    'value_line': '[what they said matters most]',
}

# Used only where `PRACTICE_INFO` leaves a detail empty.
PRACTICE_STAND_INS = {
    'practice_name': '[practice name]',
    'physician_name': '[physician]',
    'office_hours': '[office hours]',
    'office_phone': '[office phone]',
    'after_hours_line': '[after-hours number]',
    'privacy_officer': '[Privacy Officer]',
    'privacy_phone': "[Privacy Officer's phone]",
    'practice_address': '[practice address]',
    'practice_fax': '[practice fax]',
    'npp_effective_date': '[effective date]',
}

# A field's `options_from` list, as a stand-in option.
OPTION_STAND_INS = {
    'who_brought_options': ['[each parent and adult on file]'],
    'known_people': ['[each person already on file]'],
    'nearby_pharmacies': ['[the twelve pharmacies nearest the home address]'],
    'mail_pharmacies': ["[the mail-order pharmacies, the insurance's own first]"],
}

_PLACEHOLDER = re.compile(r'\{([a-z][a-z0-9_]*)\}')

# ---------------------------------------------------------------------------
# Words for the parts of a form
# ---------------------------------------------------------------------------

ANSWER_WORDS = {
    'text': 'Typed in',
    'multiline': 'Typed in (several lines)',
    'phone': 'Phone number',
    'email': 'Email address',
    'date': 'A date',
    'yesno': 'Yes or No',
    'agree': 'A box to tick',
    'choice': 'One of',
    'multichoice': 'Any of',
    'number': 'A number',
    'drawing': 'Drawn with a finger on the screen',
    'med_review': 'For each medicine on the list the Mac sent from OpenEMR: %s'
                  % ' · '.join(forms.MED_STATUSES.values()),
    'word_registration': 'The iPad says three words and the patient says them back (a Mini-Cog word list)',
    'word_recall': 'The patient says the three words again; the physician confirms them on review',
    'consent': 'Read, then answered',
    'signature': 'Signed with a finger (signed once, then adopted with one tap on later signatures in the '
                 'same hand-off)',
    'card_photo': 'A photo of the card, with either camera',
}

FORMAT_WORDS = {
    'mbi': 'checked as a Medicare number (MBI); a number from an old card (before 2018) is taken, '
           'and staff are asked to look up the current one',
    'state': 'checked as a two-letter state',
    'zip': 'checked as a 5- or 9-digit ZIP code',
}

PREFILL_WORDS = {
    'phone': "The chart's phone number is filled in for the patient to confirm or change.",
    'email': "The chart's email address is filled in for the patient to confirm or change.",
    'reg': "What's on file is filled in for the patient to confirm or change.",
}

# A question marked `carry` (2026-12-11).
CARRY_WORDS = ("Starts with the patient's last answer to it (up to 15 months old, from any form) for them "
               "to confirm or change; the filed form marks an answer kept as it was.")

# Context the server adds when the form is sent (`ctx.<name>`): what it
# means when it holds, and when it doesn't.
CONTEXT_WORDS = {
    'minor': ('the patient is under 18', 'the patient is 18 or older'),
    'turned_18': ('the patient has turned 18 since a parent registered them',
                  "the patient hasn't turned 18 since a parent registered them"),
    'medicare': ('staff marked the patient as on Medicare when sending',
                 "staff didn't mark the patient as on Medicare"),
    'first_awv': ('staff ticked \u201cfirst Medicare wellness visit\u201d when sending',
                  "it isn't the patient's first Medicare wellness visit"),
    'first_physical': ('the patient has never finished a Yearly physical form',
                       'the patient has finished a Yearly physical form before'),
    'has_meds_list': ('the Mac sent the medicine list from OpenEMR', 'no medicine list was sent from OpenEMR'),
    'minicog': ('the memory test (Mini-Cog) is switched on', 'the memory test (Mini-Cog) is switched off'),
    'diabetes': ('the chart has an active diabetes problem and the diabetic eye exam is switched on',
                 'the chart has no active diabetes problem, or the diabetic eye exam is switched off'),
    'code_status_shown': ('the code status on file is in wording that can be shown to the patient',
                          "the code status on file can't be shown to the patient, or there is none"),
    'code_status_general': ('there is no code status on file that can be shown to the patient',
                            'the code status on file can be shown to the patient'),
    'ask_where': ('\u201cWhere was it done?\u201d is switched on', '\u201cWhere was it done?\u201d is switched off'),
    'checkin_today': ('Check-in goes with this form or was filled in today, with registration on',
                      "Check-in doesn't go with this form and wasn't filled in today, or registration is off"),
    'value_page': ('the patient is 18 or older and the personal value question is switched on',
                   'the patient is under 18 (or has no birth date), or the personal value question is switched off'),
    'has_value': ('what matters most to the patient is on file', 'what matters most to the patient is not on file'),
    'value_due': ('what matters most was never asked, or was last asked a year or more ago',
                  'what matters most was asked within the past year'),
    'value_today': ('the patient already said or confirmed what matters most today',
                    "the patient hasn't said or confirmed what matters most today"),
    'has_coverage': ('insurance is on file', 'no insurance is on file'),
    'has_address': ('an address is on file', 'no address is on file'),
    'has_pharmacy': ('a pharmacy is on file', 'no pharmacy is on file'),
    'has_mail_pharmacy': ('a mail-order pharmacy is on file', 'no mail-order pharmacy is on file'),
    'has_email': ('an email address is on file', 'no email address is on file'),
    'has_emergency': ('an emergency contact is on file', 'no emergency contact is on file'),
    'has_people': ('the chart already names a person', 'the chart names no one yet'),
    'registration': ('the registration forms are switched on', 'the registration forms are switched off'),
    'photo_due_medicare': ("the picture of the red, white and blue card is missing or over a year old",
                           'a current picture of the red, white and blue card is on file'),
    'photo_due_advantage': ('the picture of the Medicare Advantage card is missing or over a year old',
                            'a current picture of the Medicare Advantage card is on file'),
    'photo_due_supplement': ('the picture of the Medicare supplement card is missing or over a year old',
                             'a current picture of the Medicare supplement card is on file'),
    'photo_due_rx': ('the picture of the prescription card is missing or over a year old',
                     'a current picture of the prescription card is on file'),
    'photo_due_medicaid': ('the picture of the Medicaid card is missing or over a year old',
                           'a current picture of the Medicaid card is on file'),
    'photo_due_other': ('the picture of the insurance card is missing or over a year old',
                        'a current picture of the insurance card is on file'),
    'id_due': ('no current photo ID is on file', 'a current photo ID is on file'),
}

# Context that is a number: "at least n" and its opposite.
CONTEXT_NUMBER_WORDS = {
    'age': ('the patient is {n} or older', 'the patient is younger than {n}'),
    'parent_count': ('the chart lists {n} or more parents', 'the chart lists fewer than {n} parents'),
}

# Context that is text: one value and its opposite.
CONTEXT_VALUE_WORDS = {
    ('sex', 'female'): ('the chart says female', "the chart doesn't say female"),
    ('sex', 'male'): ('the chart says male', "the chart doesn't say male"),
}

# Attributes the Help window does not describe, and why each is safe to
# leave out. A new attribute must be added here or described.
NOT_SHOWN_FORM = {
    'key', 'version', 'title', 'intro', 'pages', 'done', 'photo',   # shown directly
    'scoring', 'screens', 'minutes', 'includes', 'suggests',         # shown directly
    'medicare_only', 'non_medicare_only', 'min_age', 'max_age',      # shown as "who it's for"
    'minor_only', 'adult_only', 'registration', 'needs_recipient',
    'private', 'expires_days',
    'respondent_key', 'respondent_patient',  # shown with patient_only
    'layout',                 # how the iPad lays questions out
    'min_app_build',          # which iPad build can show it
    'resign_from_version',    # when a signed form must be signed again
    'consent_kind',           # which consent record it files
    'once',                   # signed once; the Mac greys it afterwards
    'visit_pages',            # Check-in carries the insurance and address pages
    'visit_min_app_build',    # which iPad build can show those pages
}
NOT_SHOWN_PAGE = {'title', 'fields', 'intro', 'show_if', 'patient_only'}   # all shown
NOT_SHOWN_FIELD = {
    'key', 'type', 'label', 'help', 'required', 'options', 'show_if', 'prefill', 'flag_if', 'carry',
    'flag_label', 'urgent_if', 'urgent_label', 'flag_if_hidden', 'flag_if_hidden_label',
    'patient_only', 'format', 'format_if', 'min', 'max', 'unit', 'max_choices', 'side',
    'barcode', 'summary', 'document_text', 'time_limit_seconds', 'options_from',
    'options_tail',                       # all shown
    'max_length',    # how long a typed answer may be
    'mask',          # the filed form shows only the number's ending
    'scores',        # shown with the form's scores
    'code',          # the LOINC code a result is filed under
    'lead_in',       # repeats the topic's intro on a one-question screen
    'print_text',    # whether the paper copy prints the full text
    'read_rx',       # the iPad's hint for a pharmacy card
    'filed_note',    # printed beside the answer on the filed form
    'short_list',    # how many of a long list the iPad shows before "Show More Choices"
}
RULE_KEYS = {'key', 'equals', 'not_equals', 'any_of', 'at_least', 'answered', 'score', 'all', 'any', 'not'}
ANSWER_RULE_KEYS = {'equals', 'any_of', 'at_least'}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _quote(text):
    return '“%s”' % text


def _short(label, limit=80):
    text = ' '.join(str(label or '').split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(' ', 1)[0].rstrip(',;:')
    return cut + '…'


def _value(value):
    if value is True:
        return 'Yes'
    if value is False:
        return 'No'
    if isinstance(value, (int, float)):
        return str(value)
    return _quote(value)


def _values(values, joiner='or'):
    words = [_value(v) for v in values]
    if len(words) <= 1:
        return ''.join(words)
    return '%s %s %s' % (', '.join(words[:-1]), joiner, words[-1])


def _join(parts, joiner):
    parts = [p for p in parts if p]
    if len(parts) <= 1:
        return ''.join(parts)
    return (' %s ' % joiner).join(parts)


def _texts(definition):
    """Every string a person reads in a form, for finding placeholders."""
    out = [definition.get('title'), definition.get('intro'), definition.get('done')]
    if definition.get('photo'):
        out.append(definition['photo'].get('prompt'))
    for page in definition['pages']:
        out += [page.get('title'), page.get('intro')]
        for field in page['fields']:
            out += [field.get(n) for n in ('label', 'help', 'summary', 'document_text', 'lead_in')]
            out += list(field.get('options') or []) + list(field.get('options_tail') or [])
    return [t for t in out if isinstance(t, str)]


def placeholders(definition):
    return {name for text in _texts(definition) for name in _PLACEHOLDER.findall(text)}


def help_facts(definition, practice=None):
    """The facts `personalize` fills a form with for the Help window: the
    practice's details where set, a stand-in for everything else, and a
    bracketed name for a placeholder nobody gave words to (the test fails on
    that; production still never shows a blank)."""
    facts = {}
    for name in placeholders(definition):
        facts[name] = '[%s]' % name.replace('_', ' ')
    facts.update(PATIENT_STAND_INS)
    facts.update(PRACTICE_STAND_INS)
    facts.update({k: v for k, v in (practice or {}).items() if k in PRACTICE_STAND_INS and v})
    facts.update(OPTION_STAND_INS)
    return facts


# ---------------------------------------------------------------------------
# Rules in words
# ---------------------------------------------------------------------------

class _Words:
    """Rule words for one form: knows its question labels and score names."""

    def __init__(self, definition):
        self.labels = {f['key']: _quote(_short(f['label'])) for f in forms.fields(definition)}
        self.kinds = {f['key']: f['type'] for f in forms.fields(definition)}
        self.scores = {b['key']: b.get('name') or b['key'] for b in definition.get('scoring', [])}

    def _label(self, key):
        return self.labels.get(key) or _quote(key)

    # -- context ------------------------------------------------------
    def _context(self, rule, negate):
        name = rule['key'][4:]
        if 'at_least' in rule and name in CONTEXT_NUMBER_WORDS:
            words = CONTEXT_NUMBER_WORDS[name][1 if negate else 0]
            return words.format(n=rule['at_least'])
        value = rule.get('equals', rule.get('not_equals'))
        if 'not_equals' in rule:
            negate = not negate
        if isinstance(value, str) and (name, value) in CONTEXT_VALUE_WORDS:
            return CONTEXT_VALUE_WORDS[(name, value)][1 if negate else 0]
        if name in CONTEXT_WORDS and value in (True, False):
            holds = (value is True) != negate
            return CONTEXT_WORDS[name][0 if holds else 1]
        return '%s %s %s' % (name.replace('_', ' '), 'isn’t' if negate else 'is', _value(value))

    # -- age ranges ---------------------------------------------------
    @staticmethod
    def _age_bounds(parts):
        """(low, high, other parts) when `parts` hold "age at least a" and
        "not age at least b"."""
        low = high = None
        rest = []
        for part in parts:
            if part.get('key') == 'ctx.age' and 'at_least' in part and low is None:
                low = part['at_least']
            elif 'not' in part and part['not'].get('key') == 'ctx.age' and 'at_least' in part['not'] \
                    and high is None:
                high = part['not']['at_least']
            else:
                rest.append(part)
        return low, high, rest

    # -- the rules ----------------------------------------------------
    def rule(self, rule):
        """The rule as a phrase ("the patient is under 18 and ...")."""
        return self._phrase(rule, False)[0]

    def negated(self, rule):
        """What it means for the rule NOT to hold."""
        return self._phrase(rule, True)[0]

    def _group(self, parts, negate, joiner):
        """Parts joined with `joiner` ("and"/"or"); a part that is itself a
        group of the other kind is bracketed, so "A and (B or C)" can't be
        read as "(A and B) or C"."""
        words = []
        for part in parts:
            text, kind = self._phrase(part, negate)
            if kind and kind != joiner:
                text = '(%s)' % text
            words.append(text)
        words = [w for w in words if w]
        return _join(words, joiner), (joiner if len(words) > 1 else None)

    def _phrase(self, rule, negate):
        """(phrase, 'and' | 'or' | None): the rule in words, negated when
        `negate`, and how its top level is joined."""
        if not rule:
            return '', None
        if 'not' in rule:
            return self._phrase(rule['not'], not negate)
        if 'all' in rule or 'any' in rule:
            is_all = 'all' in rule
            parts = self._flatten(rule['all' if is_all else 'any'], 'all' if is_all else 'any')
            # Negating "all" gives "any of the negations", and the reverse.
            joiner = 'and' if is_all != negate else 'or'
            if is_all and not negate:
                low, high, rest = self._age_bounds(parts)
                if low is not None and high is not None:
                    age = 'the patient is %d to %d' % (low, high - 1)
                    text, _ = self._group(rest, negate, joiner)
                    return _join([age, text], 'and'), ('and' if rest else None)
            return self._group(parts, negate, joiner)
        if 'score' in rule:
            name = self.scores.get(rule['score'], rule['score'])
            at = rule.get('at_least', 0)
            if negate:
                return 'the %s total is under %d or not complete' % (name, at), None
            return 'the %s total is %d or more' % (name, at), None
        key = rule['key']
        if key.startswith('ctx.'):
            return self._context(rule, negate), None
        label = self._label(key)
        if 'equals' in rule:
            verb = 'isn\u2019t answered' if negate else 'is answered'
            return '%s %s %s' % (label, verb, _value(rule['equals'])), None
        if 'not_equals' in rule:
            if negate:
                return '%s is left blank or answered %s' % (label, _value(rule['not_equals'])), None
            return '%s is answered with anything but %s' % (label, _value(rule['not_equals'])), None
        if 'any_of' in rule:
            many = self.kinds.get(key) == 'multichoice'
            if negate:
                verb = 'doesn\u2019t include' if many else 'isn\u2019t answered'
            else:
                verb = 'includes' if many else 'is answered'
            return '%s %s %s' % (label, verb, _values(rule['any_of'])), None
        if 'at_least' in rule:
            if negate:
                return '%s is under %s or left blank' % (label, rule['at_least']), None
            return '%s is %s or more' % (label, rule['at_least']), None
        if 'answered' in rule:
            answered = bool(rule['answered']) != negate
            return '%s is %s' % (label, 'answered' if answered else 'left blank'), None
        return '', None

    @staticmethod
    def _flatten(parts, kind):
        out = []
        for part in parts:
            if kind in part:
                out += _Words._flatten(part[kind], kind)
            else:
                out.append(part)
        return out

    def answer(self, rule):
        """A flag rule, which names no question: "when the answer is ..."."""
        if 'equals' in rule:
            return 'the answer is %s' % _value(rule['equals'])
        if 'any_of' in rule:
            return 'the answer is %s' % _values(rule['any_of'])
        if 'at_least' in rule:
            return 'the answer is %s or more' % rule['at_least']
        return ''


def _parts(rule):
    """A rule as the list of things that must all hold."""
    if not rule:
        return []
    if 'all' in rule:
        return _Words._flatten(rule['all'], 'all')
    return [rule]


def _without(rule, already):
    """`rule` less what `already` (the topic's rule) says: a question on the
    diabetic eye page needn't repeat "the chart has diabetes"."""
    shared = _parts(already)
    left = [p for p in _parts(rule) if p not in shared]
    if not left:
        return None
    return left[0] if len(left) == 1 else {'all': left}


# ---------------------------------------------------------------------------
# A form in words
# ---------------------------------------------------------------------------

def _answer(field, words):
    kind = field['type']
    text = ANSWER_WORDS.get(kind, kind)
    if kind in ('choice', 'multichoice'):
        text = '%s: %s' % (text, ' · '.join(str(o) for o in field.get('options') or []))
        if field.get('max_choices'):
            text += ' (up to %d)' % field['max_choices']
    elif kind == 'consent':
        text = '%s: %s' % (text, ' · '.join(field.get('options') or forms.CONSENT_OPTIONS))
    elif kind == 'number':
        low, high = field.get('min'), field.get('max')
        if low is not None and high is not None:
            text += ' from %s to %s' % (low, high)
        if field.get('unit'):
            text += ' (%s)' % field['unit']
    elif kind == 'drawing' and field.get('time_limit_seconds'):
        seconds = field['time_limit_seconds']
        text += ' (%s)' % ('%d minutes' % (seconds // 60) if seconds % 60 == 0 else '%d seconds' % seconds)
    elif kind == 'card_photo':
        side = field.get('side')
        if side:
            text = 'A photo of the %s of the card, with either camera' % side
        if field.get('barcode'):
            text += '; the barcode is read for the name, date of birth and address (never the license number)'
    if field.get('format') in FORMAT_WORDS:
        check = FORMAT_WORDS[field['format']]
        if field.get('format_if'):
            check += ' when %s' % words.rule(field['format_if'])
        text += ', %s' % check
    return text


def _patient_only_words(definition):
    patient = definition.get('respondent_patient')
    if patient:
        return 'the patient is answering for themselves (%s)' % _quote(patient)
    return 'the patient is answering for themselves'


def _question(field, number, page_rule, definition, words):
    rule = _without(field.get('show_if'), page_rule)
    conditions = [words.rule(rule)] if rule else []
    if field.get('patient_only'):
        conditions.append(_patient_only_words(definition))
    notes = []
    if field.get('prefill') in PREFILL_WORDS:
        notes.append(PREFILL_WORDS[field['prefill']])
    if field.get('carry'):
        notes.append(CARRY_WORDS)
    flags = []
    if field.get('flag_if'):
        flags.append('Flags %s for the care team when %s.' % (
            _quote(field.get('flag_label') or 'Follow up'), words.answer(field['flag_if'])))
    if field.get('flag_if_hidden'):
        flags.append('Flags %s when this question is skipped because %s.' % (
            _quote(field.get('flag_if_hidden_label') or 'Follow up'), words.rule(field['flag_if_hidden'])))
    urgent = None
    if field.get('urgent_if'):
        urgent = 'Urgent: %s when %s. Someone must act before the patient leaves.' % (
            _quote(field.get('urgent_label') or field['label']), words.answer(field['urgent_if']))
    return {
        'key': field['key'],
        'number': number,
        'label': field['label'],
        'help': field.get('help') or field.get('summary') or '',
        'answer': _answer(field, words),
        'required': bool(field.get('required')),
        'condition': _join(conditions, 'and'),
        'flags': flags,
        'urgent': urgent,
        'notes': notes,
        'full_text': field.get('document_text') or '',
    }


def _ranges(numbers):
    numbers = sorted(numbers)
    out = []
    for n in numbers:
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ', '.join('%d' % a if a == b else '%d–%d' % (a, b) for a, b in out)


def _scores(definition, numbers):
    out = []
    for block in definition.get('scoring', []):
        items = [numbers[k] for k in block['items'] if k in numbers]
        parts = ['Adds up question%s %s' % ('' if len(items) == 1 else 's', _ranges(items))]
        if block.get('hidden_counts_zero'):
            parts.append('a question that isn’t asked counts 0')
        if block.get('bands'):
            parts.append(', '.join('%d–%d %s' % (low, high, label) for low, high, label in block['bands']))
        if block.get('flag_at') is not None:
            flag = 'flagged at %d or more' % block['flag_at']
            for sex, at in sorted((block.get('flag_at_by_sex') or {}).items()):
                flag += ' (%d or more when the chart says %s)' % (at, sex)
            parts.append(flag)
        out.append({'name': block.get('name') or block['key'], 'detail': '; '.join(parts) + '.'})
    totals = {b['key']: b.get('name') or b['key'] for b in definition.get('scoring', [])}
    for screen in definition.get('screens', []):
        tests = [(totals[key], at) for key, at in screen['from'] if key in totals]
        if not tests:
            continue
        name, at = tests[0]
        text = 'Recorded as positive when the %s total is %d or more' % (name, at)
        for (before, _), (name, at) in zip(tests, tests[1:]):
            text += '; with no %s total, when the %s total is %d or more' % (before, name, at)
        out.append({'name': screen.get('name') or screen['key'], 'detail': text + '.'})
    return out


def _who(definition):
    words = []
    if definition.get('medicare_only'):
        words.append('Patients on Medicare')
    if definition.get('non_medicare_only'):
        words.append('Patients %swho aren’t on Medicare' % (
            '%d and over ' % definition['min_age'] if definition.get('min_age') else ''))
    elif definition.get('min_age') and definition.get('max_age'):
        words.append('Patients %d to %d' % (definition['min_age'], definition['max_age']))
    elif definition.get('min_age'):
        words.append('Patients %d and over' % definition['min_age'])
    elif definition.get('max_age'):
        words.append('Patients %d and under' % definition['max_age'])
    if definition.get('minor_only'):
        words.append('Patients under 18')
    if definition.get('adult_only'):
        words.append('Patients 18 and over')
    return '; '.join(words)


def _details(definition):
    """Facts about a form beyond who it's for, one line each."""
    out = []
    titles = {k: forms.FORMS[k]['title'] for k in forms.FORMS}
    if definition.get('registration'):
        out.append('A registration form.')
    if definition.get('private'):
        out.append('Private: the answers go to the doctor, not to a parent.')
    if definition.get('needs_recipient'):
        out.append('Staff say where the records go before sending it.')
    if definition.get('expires_days'):
        out.append('Good for %d days, then asked again.' % definition['expires_days'])
    if definition.get('includes'):
        out.append('Already asks the questions of %s, so those aren’t sent with it.'
                   % _join([_quote(titles.get(k, k)) for k in definition['includes']], 'and'))
    if definition.get('suggests'):
        out.append('Staff are offered %s with it.'
                   % _join([_quote(titles.get(k, k)) for k in definition['suggests']], 'and'))
    if definition.get('respondent_key'):
        out.append('Someone else may answer for the patient; a few questions are then left out.')
    return out


def _photo(definition):
    photo = definition.get('photo')
    if not photo:
        return None
    where = ('after the %s topic' % _quote(photo['after_topic'])) if photo.get('after_topic') else 'first'
    return {
        'required': bool(photo.get('required')),
        'prompt': photo.get('prompt') or '',
        'detail': 'A photo for the chart, taken hands-free with the iPad’s camera, %s; %s.' % (
            where, 'required' if photo.get('required') else 'the patient may skip it'),
    }


def describe(definition, practice=None, offered=True):
    """One form, in words. `practice` is `registration.practice_facts()`."""
    filled = forms.personalize(definition, help_facts(definition, practice))
    words = _Words(filled)
    numbers = {}
    sections = []
    count = 0
    for page in filled['pages']:
        page_rule = page.get('show_if')
        conditions = [words.rule(page_rule)] if page_rule else []
        if page.get('patient_only'):
            conditions.append(_patient_only_words(filled))
        questions = []
        for field in page['fields']:
            count += 1
            numbers[field['key']] = count
            questions.append(_question(field, count, page_rule, filled, words))
        sections.append({'title': page.get('title') or '', 'intro': page.get('intro') or '',
                         'condition': _join(conditions, 'and'), 'questions': questions})
    return {
        'key': filled['key'],
        'title': filled['title'],
        'version': filled['version'],
        'offered': bool(offered),
        'minutes': filled.get('minutes'),
        'who': _who(filled),
        'details': _details(filled),
        'intro': filled.get('intro') or '',
        'done': filled.get('done') or '',
        'photo': _photo(filled),
        'question_count': count,
        'scores': _scores(filled, numbers),
        'sections': sections,
    }


def describe_all(practice=None, offered=None):
    """Every form, in the order the Mac lists them. `offered(key)` says
    whether a form can be sent now (switched-off forms are listed too)."""
    return [describe(forms.FORMS[k], practice, offered(k) if offered else True)
            for k in forms.FORM_ORDER if k in forms.FORMS]


# ---------------------------------------------------------------------------
# What a form uses that has no words (for the test)
# ---------------------------------------------------------------------------

def _rules_of(definition):
    for page in definition['pages']:
        if page.get('show_if'):
            yield page['show_if']
        for field in page['fields']:
            for name in ('show_if', 'format_if', 'flag_if_hidden'):
                if field.get(name):
                    yield field[name]


def _walk(rule):
    yield rule
    for part in rule.get('all', []) + rule.get('any', []):
        yield from _walk(part)
    if 'not' in rule:
        yield from _walk(rule['not'])


def undescribed(definition):
    """What `definition` uses that this module has no words for, as strings
    naming each thing (empty = fine)."""
    problems = []
    name = definition.get('key')
    for attr in sorted(set(definition) - NOT_SHOWN_FORM):
        problems.append('%s: form attribute %r' % (name, attr))
    for page in definition['pages']:
        for attr in sorted(set(page) - NOT_SHOWN_PAGE):
            problems.append('%s: page attribute %r' % (name, attr))
        for field in page['fields']:
            where = '%s.%s' % (name, field['key'])
            for attr in sorted(set(field) - NOT_SHOWN_FIELD):
                problems.append('%s: field attribute %r' % (where, attr))
            if field['type'] not in ANSWER_WORDS:
                problems.append('%s: field type %r' % (where, field['type']))
            if field.get('prefill') and field['prefill'] not in PREFILL_WORDS:
                problems.append('%s: prefill %r' % (where, field['prefill']))
            if field.get('format') and field['format'] not in FORMAT_WORDS:
                problems.append('%s: format %r' % (where, field['format']))
            if field.get('options_from') and field['options_from'] not in OPTION_STAND_INS:
                problems.append('%s: options_from %r' % (where, field['options_from']))
            for flag in ('flag_if', 'urgent_if'):
                if field.get(flag) and set(field[flag]) - ANSWER_RULE_KEYS:
                    problems.append('%s: %s %r' % (where, flag, field[flag]))
    for top in _rules_of(definition):
        for rule in _walk(top):
            if set(rule) - RULE_KEYS:
                problems.append('%s: rule %r' % (name, rule))
            key = rule.get('key') or ''
            if not key.startswith('ctx.'):
                continue
            ctx = key[4:]
            if 'at_least' in rule:
                if ctx not in CONTEXT_NUMBER_WORDS:
                    problems.append('%s: context number %r' % (name, ctx))
                continue
            value = rule.get('equals', rule.get('not_equals'))
            if isinstance(value, str):
                if (ctx, value) not in CONTEXT_VALUE_WORDS:
                    problems.append('%s: context value %r = %r' % (name, ctx, value))
            elif ctx not in CONTEXT_WORDS:
                problems.append('%s: context %r' % (name, ctx))
    known = set(PATIENT_STAND_INS) | set(PRACTICE_STAND_INS)
    for placeholder in sorted(placeholders(definition) - known):
        problems.append('%s: placeholder {%s}' % (name, placeholder))
    return problems
