"""Screening history from the check-in iPad (2026-11-30).

When a Yearly physical (`physical`) or Medicare wellness (`awv`) form is
submitted, what the patient said about past screening tests becomes
patient-reported `ScreeningEvent`s (SBR1 PLAN_YEARLY_PHYSICAL_SCREENING_2026-11.md,
"Where 'done' comes from"). The patient's answer stops the reminder (owner
decision 7) but shows as patient-reported until a report is linked.

**The question keys are the contract with the forms**, and the forms belong
to another piece of work (segment A), so they are named once, here. A form
that lacks them records nothing; a renamed key changes one constant.

Choice wording is read by its words, never matched whole, so the forms can
word their options freely:

  * a time range counts as its older end, so a reminder is never late:
    "in the past year" -> 1 year before the form, "1–3 years ago" -> 3,
    "more than 10 years ago" -> 10, "in the past 3 years" -> 3;
    "never" and "not sure" record nothing;
  * the colon test: "CT", "colonography" or "virtual" -> CT colonography;
    "colonoscopy"; "FIT" alone -> FIT; "Cologuard" or "stool DNA" alone ->
    stool DNA; a stool test of either kind ("a stool test such as FIT or
    Cologuard") -> a stool test of unstated type, which counts as a FIT (1
    year); "not sure" -> not stated.

A Pap-or-HPV answer is a cervical test of unstated type (3 years). A
reported hysterectomy is a note for the physician, never "not appropriate"
itself: only a physician or mid-level marks that (decision 8).

Each answer is one event per form and screening (`client_uuid` derived from
the session), so recording a form twice, by the submit and later by
`screening_from_check_ins`, writes it once. Nothing is skipped because an
older or newer test is already on file: the due date is the latest any test
covers, so an extra patient answer can only add cover it really gives.

The diabetic eye exam (2026-12-03): "When was your last eye exam with drops
in your eyes, or photos of the back of your eyes?" is a patient-reported eye
exam, read like the other time ranges; "Who is your eye doctor?" is where it
was done.

Where a test was done (2026-12-03, `<key>_where` and `<key>_where_other` on
the Yearly physical) is kept on the event as the patient said it
(`reported_place`): the place chosen, the typed name for "Somewhere else",
nothing for "Not sure". `emr.records_requests.lookup` asks there first.

The smoking answers are not events: `smoking_history()` reads them from the
newest forms whenever lung or aortic aneurysm screening is worked out.
"""
import json
import logging
import re
import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone

from emr import screening as rules

LOGGER = logging.getLogger('smallbrain.screening')

#: The forms whose answers carry screening history.
FORMS = ('physical', 'awv')
FORM_TITLES = {'physical': 'Yearly physical', 'awv': 'Medicare wellness'}

# The question keys (segment A writes the questions).
COLON_SCREENED = 'colon_screened'   # yesno
COLON_TEST = 'colon_test'           # choice
COLON_WHEN = 'colon_when'           # choice: a time range
MAMMOGRAM_LAST = 'mammogram_last'   # choice: a time range, or never / not sure
CERVIX_LAST = 'cervix_last'         # choice: a time range, or never / not sure
HYSTERECTOMY = 'hysterectomy'       # yesno: had a hysterectomy that removed the cervix
LUNG_CT = 'lung_ct_past_year'       # yesno: a low-dose CT in the past year
TOBACCO = 'tobacco'                 # choice (the AWV's existing question)
PACK_YEARS = 'pack_years'           # number
QUIT_YEAR = 'quit_year'             # number: the year they quit
EYE_LAST = 'eye_last'               # choice: a time range, or never / not sure
EYE_DOCTOR = 'eye_doctor'           # text: the eye doctor or office
# "Where was it done?": a choice, and the typed name for "Somewhere else".
# Colon has two: one after a colonoscopy or CT colonography, one after a stool
# test (which adds "Cologuard, by mail"); a form shows at most one.
WHERE = {
    rules.COLON: ('colon_where', 'stool_where'),
    rules.BREAST: ('mammogram_where',),
    rules.CERVIX: ('cervix_where',),
    rules.LUNG: ('lung_where',),
}

KEYS = (COLON_SCREENED, COLON_TEST, COLON_WHEN, MAMMOGRAM_LAST, CERVIX_LAST, HYSTERECTOMY, LUNG_CT,
        TOBACCO, PACK_YEARS, QUIT_YEAR, EYE_LAST, EYE_DOCTOR) + tuple(k for keys in WHERE.values() for k in keys)

NEVER = 'never'
UNSURE = 'unsure'

_YEARS = r'(?:years?|yrs?)'


def time_ago(text):
    """Whole years before the form that a time-range answer stands for (its
    older end), NEVER, UNSURE, or None when the words can't be read."""
    if not isinstance(text, str):
        return None
    t = text.lower().replace('–', '-').replace('—', '-')
    if 'never' in t:
        return NEVER
    if 'not sure' in t or 'unsure' in t or "don't know" in t or 'do not know' in t:
        return UNSURE
    for pattern in (r'(?:more than|over|longer than)\s+(\d+)\s*' + _YEARS,
                    r'\d+\s*(?:-|to)\s*(\d+)\s*' + _YEARS,
                    r'(?:past|last|within)\s+(\d+)\s*' + _YEARS,
                    r'(\d+)\s*' + _YEARS + r'\s*ago'):
        match = re.search(pattern, t)
        if match:
            return int(match.group(1))
    if re.search(r'(?:past|last|this|within a)\s+(?:year|12 months)|less than a year|under a year', t):
        return 1
    return None


def colon_test_type(text):
    """The test type a colon-test answer names ('' when not stated)."""
    if not isinstance(text, str):
        return ''
    t = text.lower()
    if 'not sure' in t or 'unsure' in t:
        return ''
    # A "virtual colonoscopy" is a CT colonography: read CT before colonoscopy.
    if 'colonograph' in t or 'virtual' in t or re.search(r'\bct\b', t):
        return 'ct_colonography'
    if 'sigmoidoscopy' in t:
        return 'flexible_sigmoidoscopy'
    if 'colonoscopy' in t:
        return 'colonoscopy'
    fit = bool(re.search(r'\bfit\b|immunochemical', t))
    dna = 'cologuard' in t or 'dna' in t
    if fit and not dna:
        return 'fit'
    if dna and not fit:
        return 'stool_dna'
    if fit or dna or 'stool' in t:
        return 'stool_test'
    return ''


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if low <= value <= high else None


def smoking_from_answers(answers):
    """-> rules.Smoking from one form's answers (None where not answered)."""
    status = None
    tobacco = answers.get(TOBACCO)
    if isinstance(tobacco, str):
        t = tobacco.lower()
        if 'never' in t:
            status = 'never'
        elif 'quit' in t or 'used to' in t or 'former' in t:
            status = 'former'
        elif t.startswith('yes') or 'every day' in t or 'some days' in t:
            status = 'current'
    pack_years = _number(answers.get(PACK_YEARS), 0, 300)
    quit_year = _number(answers.get(QUIT_YEAR), 1900, 2100)
    return rules.Smoking(status, float(pack_years) if pack_years is not None else None,
                         int(quit_year) if quit_year is not None else None)


def _typed(value, limit=120):
    return ' '.join(value.split())[:limit] if isinstance(value, str) else ''


def place_from_answers(answers, screening):
    """Where the patient said this screening's test was done, as they said
    it, or ''. Pure."""
    if screening == rules.DIABETIC_EYE:
        return _typed(answers.get(EYE_DOCTOR))
    key = next((k for k in WHERE.get(screening, ()) if _typed(answers.get(k))), None)
    choice = _typed(answers.get(key)) if key else ''
    words = choice.lower()
    if not choice or 'not sure' in words or 'unsure' in words:
        return ''
    if 'somewhere else' in words or words.startswith('other'):
        return _typed(answers.get(key + '_other'))
    return choice


def history_from_answers(answers, answered_on, form_title='check-in'):
    """-> (events, notes, unread). Events: [{screening, test_type,
    performed_on, reported_range, place, key}]; notes: [{screening, text,
    key}]; unread: answer keys whose words could not be read. Pure."""
    events, notes, unread = [], [], []

    def dated(screening, test_type, key, text):
        years = time_ago(text)
        if isinstance(years, int):
            events.append({'screening': screening, 'test_type': test_type, 'key': key,
                           'performed_on': rules.add_years(answered_on, -years),
                           'reported_range': text.strip()[:60],
                           'place': place_from_answers(answers, screening)})
        elif years is None and text:
            unread.append(key)

    if answers.get(COLON_SCREENED) is True and answers.get(COLON_WHEN):
        dated(rules.COLON, colon_test_type(answers.get(COLON_TEST)), COLON_WHEN, answers.get(COLON_WHEN))
    if answers.get(MAMMOGRAM_LAST):
        dated(rules.BREAST, 'mammogram', MAMMOGRAM_LAST, answers.get(MAMMOGRAM_LAST))
    if answers.get(CERVIX_LAST):
        dated(rules.CERVIX, '', CERVIX_LAST, answers.get(CERVIX_LAST))
    if answers.get(LUNG_CT) is True:
        events.append({'screening': rules.LUNG, 'test_type': 'ldct', 'key': LUNG_CT,
                       'performed_on': rules.add_years(answered_on, -1), 'reported_range': 'in the past year',
                       'place': place_from_answers(answers, rules.LUNG)})
    if answers.get(EYE_LAST):
        dated(rules.DIABETIC_EYE, 'eye_exam', EYE_LAST, answers.get(EYE_LAST))
    if answers.get(HYSTERECTOMY) is True:
        notes.append({'screening': rules.CERVIX, 'key': HYSTERECTOMY,
                      'text': 'The patient reports a hysterectomy that removed the cervix (%s form, %s). '
                              'A physician or mid-level marks cervical screening not appropriate once '
                              'it is confirmed.' % (form_title, rules.fmt(answered_on))})
    return events, notes, unread


def asks_about_eyes(patient_id):
    """Whether a form sent now asks the eye questions (`ctx.diabetes`): the
    eye exam is in use and the chart has an active diabetes problem."""
    from emr.screening_diabetes import diabetes_problems

    if not rules.is_in_use(rules.DIABETIC_EYE):
        return False
    return bool(diabetes_problems([patient_id]).get(int(patient_id)))


def asks_where():
    """Whether a form sent now asks where each reported test was done
    (`ctx.ask_where`)."""
    from django.conf import settings

    return bool(getattr(settings, 'CHECK_IN_ASK_WHERE', False)) and rules.enabled()


def _key(kind, session_id, part):
    return uuid.uuid5(uuid.NAMESPACE_URL, 'smallbrain-screening-check-in/%s/%d/%s' % (kind, session_id, part))


def record(session, answers=None, submitted_at=None, *, force=False, dry_run=False):
    """Write the screening history one submitted form gave. -> counts.

    Does nothing while the module is off (`SCREENING_ENABLED`) unless
    `force` (the catch-up command), and nothing for other forms. Callers on
    a request path run it inside a savepoint and swallow its errors: a
    screening event must never cost the patient their submitted form.
    """
    from emr.models import ScreeningEvent, ScreeningNote

    counts = {'events': 0, 'notes': 0, 'already': 0, 'unread': []}
    if session.form_key not in FORMS or (not force and not rules.enabled()):
        return counts
    if answers is None:
        try:
            answers = json.loads(session.answers or '{}')
        except ValueError:
            answers = {}
    if not isinstance(answers, dict):
        return counts
    submitted_at = submitted_at or session.submitted_at or timezone.now()
    answered_on = timezone.localtime(submitted_at).date() if timezone.is_aware(submitted_at) \
        else submitted_at.date()
    events, notes, counts['unread'] = history_from_answers(
        answers, answered_on, FORM_TITLES.get(session.form_key, 'check-in'))

    for spec in events:
        key = _key('event', session.id, spec['screening'])
        if ScreeningEvent.objects.filter(client_uuid=key).exists():
            counts['already'] += 1
            continue
        counts['events'] += 1
        if dry_run:
            continue
        try:
            with transaction.atomic():
                ScreeningEvent.objects.create(
                    patient_id=session.patient_id, screening=spec['screening'], test_type=spec['test_type'],
                    performed_on=spec['performed_on'], reported_range=spec['reported_range'],
                    reported_place=spec.get('place', ''), result=rules.NOT_STATED, source='patient', check_in_session=session,
                    entered_at=submitted_at, client_uuid=key)
        except IntegrityError:
            counts['events'] -= 1
            counts['already'] += 1
    for spec in notes:
        key = _key('note', session.id, '%s/%s' % (spec['screening'], spec['key']))
        if ScreeningNote.objects.filter(client_uuid=key).exists():
            counts['already'] += 1
            continue
        counts['notes'] += 1
        if dry_run:
            continue
        try:
            with transaction.atomic():
                ScreeningNote.objects.create(
                    patient_id=session.patient_id, screening=spec['screening'], text=spec['text'],
                    source='patient', created_at=submitted_at, client_uuid=key)
        except IntegrityError:
            counts['notes'] -= 1
            counts['already'] += 1
    if counts['unread']:
        LOGGER.warning(json.dumps({'event': 'screening_answers_unread', 'session_id': session.id,
                                   'form': session.form_key, 'keys': counts['unread'],
                                   'serviceContext': {'service': 'smallbrain-api'}}))
    return counts


def smoking_history(patient_id, limit=10):
    """-> rules.Smoking for the patient: the record a staff member set
    (`emr.smoking`) or the newest submitted forms, whichever said it last.
    From the forms, each part comes from the newest form that answered it."""
    from emr.models import CheckInSession, SmokingHistory

    rows = (CheckInSession.objects
            .filter(patient_id=patient_id, form_key__in=FORMS, status__in=('submitted', 'reviewed'),
                    submitted_at__isnull=False)
            .order_by('-submitted_at').values_list('answers', 'submitted_at', 'form_key')[:limit])
    record = SmokingHistory.objects.filter(patient_id=patient_id).select_related('set_by').first()
    return _smoking_from_rows(rows, record)


def smoking_histories(patient_ids, limit=10):
    """-> {patient_id: rules.Smoking} for many patients in two queries (the
    nightly screening job), each read exactly as `smoking_history` reads one.
    A patient with neither a form nor a record gets no key."""
    from emr.models import CheckInSession, SmokingHistory

    ids = list(patient_ids)
    by_patient = {}
    rows = (CheckInSession.objects
            .filter(patient_id__in=ids, form_key__in=FORMS,
                    status__in=('submitted', 'reviewed'), submitted_at__isnull=False)
            .order_by('patient_id', '-submitted_at')
            .values_list('patient_id', 'answers', 'submitted_at', 'form_key'))
    for patient_id, text, submitted_at, form_key in rows:
        kept = by_patient.setdefault(patient_id, [])
        if len(kept) < limit:
            kept.append((text, submitted_at, form_key))
    records = {r.patient_id: r for r in
               SmokingHistory.objects.filter(patient_id__in=ids).select_related('set_by')}
    return {patient_id: _smoking_from_rows(by_patient.get(patient_id, ()), records.get(patient_id))
            for patient_id in set(by_patient) | set(records)}


def _smoking_from_rows(rows, record=None):
    """The newest rows first: each part from the newest form that answered
    it. `record` is the staff record, if any: it stands whole (a never-smoker
    has no pack-years to borrow from an old form) unless a form submitted
    after it says whether the patient smokes; then the forms decide, and the
    record only fills a part no form gave."""
    from emr import smoking as staff_record

    status = pack_years = quit_year = None
    source = ''
    for text, submitted_at, form_key in rows:
        if record is not None and status is None and not record.set_at < submitted_at:
            return staff_record.as_smoking(record)
        try:
            answers = json.loads(text or '{}')
        except ValueError:
            continue
        if not isinstance(answers, dict):
            continue
        found = smoking_from_answers(answers)
        if status is None and found.status:
            status = found.status
            source = '%s form, %s' % (FORM_TITLES.get(form_key, form_key),
                                      rules.fmt(timezone.localtime(submitted_at).date()))
        if pack_years is None and found.pack_years is not None:
            pack_years = found.pack_years
        if quit_year is None and found.quit_year is not None:
            quit_year = found.quit_year
        if status is not None and pack_years is not None and quit_year is not None:
            break
    if record is not None:
        if status is None:
            return staff_record.as_smoking(record)
        if status == record.status:
            pack_years = record.pack_years if pack_years is None else pack_years
            quit_year = record.quit_year if quit_year is None else quit_year
    return rules.Smoking(status, pack_years, quit_year, source)
