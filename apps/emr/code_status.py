"""Code status: what the newest entry says and who may write one
(2026-12-15, SBR1 PLAN_CODE_STATUS_2026-12.md).

Code status is free text in My Story ("Advanced Directive > Code Status",
one component every chart shares). Each save is a dated entry; the newest is
the status. Rules, each the owner's:

  * Nothing here infers or changes a status. `plain` reads a short fixed list
    of exact wordings and answers None for everything else.
  * A physician, NP or PA may change it. A nurse may record "discussed, no
    change". Nobody else writes either one.
  * A patient's answer on the iPad never writes a status. One that asks to
    talk about it, newer than the newest entry, waits for a physician, NP or
    PA: the nurse can't confirm over it.
"""
import datetime
import json
import re

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

CONCEPT_ID = '310301000'
MAY_CHANGE = ('physician', 'mid-level')
MAY_CONFIRM = MAY_CHANGE + ('nurse',)
YEAR = 365

FULL, PARTIAL, DNR = 'full', 'partial', 'dnr'
KINDS = (FULL, PARTIAL, DNR)
# What "partial code, cardiac only" means here (owner, 2026-12-15).
CARDIAC_ONLY = 'CPR and shocks yes, no breathing tube'
NAMES = {FULL: 'Full code', PARTIAL: 'Partial code', DNR: 'DNR'}

# What the patient reads on the iPad, per kind.
PATIENT_WORDS = {
    FULL: 'try everything if your heart stops, including CPR, shocks and a breathing tube',
    PARTIAL: CARDIAC_ONLY,
    DNR: 'do not try CPR if your heart stops',
}

# The exact wordings that may be put in plain words, after lower-casing and
# tidying spaces. "Partial code" alone is not one: it doesn't say what is
# limited.
_EXACT = {'full code': FULL, 'full': FULL, 'dnr': DNR}
for _head in ('partial code', 'partial'):
    for _sep in (': ', ', ', ' ', '; ', ' - '):
        _EXACT[_head + _sep + 'cardiac only'] = PARTIAL
_EXACT['partial code: ' + CARDIAC_ONLY.lower()] = PARTIAL
_BY_LENGTH = sorted(_EXACT, key=len, reverse=True)
# What may follow one of them: a relation and nothing else. A name, a date or
# any other word means the text is not put in plain words.
_RELATIONS = frozenset(
    'wife husband spouse son daughter mother father mom dad sister brother sis bro friend partner '
    'niece nephew cousin granddaughter grandson and'.split())
_WRITTEN_TAIL = re.compile(r'^\. (contact|present): ')


def enabled():
    return bool(getattr(settings, 'CODE_STATUS_ENABLED', True))


def asks_on_ipad():
    return enabled() and bool(getattr(settings, 'CHECK_IN_CODE_STATUS_ENABLED', True))


def is_component(component):
    return component is not None and component.concept_id == CONCEPT_ID


def plain(text):
    """The kind a text says in one of the exact wordings, or None."""
    text = re.sub(r'[\s.,;]+$', '', ' '.join(str(text or '').lower().split()))
    for head in _BY_LENGTH:
        if not text.startswith(head):
            continue
        tail = text[len(head):]
        if not tail or _WRITTEN_TAIL.match(tail):
            return _EXACT[head]
        if tail[0] not in ' ,.;:-(':
            continue
        words = re.findall(r'[^\s,.;:()&/\-]+', tail)
        return _EXACT[head] if all(w in _RELATIONS for w in words) else None
    return None


def caption(text):
    """The practice's meaning, shown under old "cardiac only" wording and
    never saved."""
    low = ' '.join(str(text or '').lower().split())
    if 'cardiac only' in low and 'partial' in low and 'dnr' not in low and 'full' not in low:
        return 'In this practice: %s' % CARDIAC_ONLY
    return None


def compose(kind, limits='', contact='', present=''):
    """The text a change saves."""
    text = NAMES[kind]
    if kind == PARTIAL:
        text += ': %s' % limits
    for label, value in (('Contact', contact), ('Present', present)):
        if value:
            text += '. %s: %s' % (label, value)
    return text


def component_for(patient_id):
    """The component a new entry goes under: where the newest entry is, else
    the one every chart shares."""
    from emr.models import MyStoryTextComponent
    newest = current(patient_id)
    if newest is not None:
        return newest.component
    return (MyStoryTextComponent.objects.filter(concept_id=CONCEPT_ID)
            .filter(Q(patient_id=patient_id) | Q(is_all=True)).order_by('id').first())


def current(patient_id):
    """The newest code status entry on the chart, or None."""
    from emr.models import MyStoryTextComponentEntry
    return (MyStoryTextComponentEntry.objects
            .filter(patient_id=patient_id, component__concept_id=CONCEPT_ID)
            .exclude(text__isnull=True).exclude(text='')
            .select_related('author', 'component').order_by('-datetime', '-id').first())


# ---------------------------------------------------------------------------
# The iPad questions
# ---------------------------------------------------------------------------

SAME_YES = 'Yes'
WANTS_CHANGE = 'No, I want to change it'
NOT_SURE = "I'm not sure"
RATHER_TALK = "I'd rather talk about it"
TELL_DOCTOR = "Yes, and I'd like to tell my doctor"
NOT_YET = 'Not yet'
WANTS_TALK = (WANTS_CHANGE, NOT_SURE, RATHER_TALK, TELL_DOCTOR)
QUESTION_KEYS = ('code_status_same', 'code_status_thought')
HELPER = 'Someone helping me'
FILED_NOTE = "patient's answer, not a code status order"
FLAG = 'Wants to talk about code status'


def form_facts(patient_id):
    """(context, facts, note) for a form being sent. `note` is kept with the
    form: which entry the patient was shown, so a later change is noticed."""
    if not asks_on_ipad():
        return {}, {}, None
    entry = current(patient_id)
    kind = plain(entry.text) if entry else None
    context = {'code_status_shown': kind is not None, 'code_status_general': kind is None}
    facts = {'code_status_line': PATIENT_WORDS[kind]} if kind else {}
    return context, facts, {'entry_id': entry.id if entry else None, 'shown': facts.get('code_status_line')}


def _loads(text):
    try:
        found = json.loads(text or '{}')
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def patient_answers(patient_id, entry=None):
    """What the patient answered on the iPad since `entry` (the newest one),
    newest first. A form stopped partway counts: an answer that asks to talk
    must not be lost because the rest went unfinished."""
    from emr.models import CheckInSession
    since = timezone.now() - datetime.timedelta(days=YEAR)
    rows = (CheckInSession.objects.filter(patient_id=patient_id, form_key__in=('awv', 'physical'),
                                          created_at__gte=since)
            .exclude(answers__in=('', '{}')).order_by('-id'))
    out = []
    for row in rows[:20]:
        answers = _loads(row.answers)
        given = next((answers[k] for k in QUESTION_KEYS if answers.get(k)), None)
        if given is None:
            continue
        at = row.submitted_at or row.closed_at or timezone.now()
        if entry is not None and entry.datetime and at <= entry.datetime:
            continue
        shown = _loads(row.kiosk_data).get('code_status') or {}
        helper = answers.get('code_status_who') == HELPER or (
            row.form_key == 'awv' and answers.get('respondent') not in (None, 'Me, the patient'))
        out.append({
            'session_id': row.id, 'at': at, 'answer': given, 'wants_talk': given in WANTS_TALK,
            'finished': row.submitted_at is not None, 'helper': helper, 'shown': shown.get('shown'),
            'shown_is_current': shown.get('entry_id') == (entry.id if entry else None),
        })
    return out


def waits_for_clinician(answers):
    return any(a['wants_talk'] for a in answers)


def discussed_today(entry, now=None):
    return bool(entry and entry.datetime and
                timezone.localdate(entry.datetime) == timezone.localdate(now or timezone.now()))
