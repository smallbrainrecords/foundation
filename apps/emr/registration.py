"""Registration on the check-in iPad: the rules (2026-12-03; SBR1
PLAN_REGISTRATION_FORMS_2026-12.md).

What this module decides, each rule load-bearing:

  * **Which registration forms are due** for a patient (`status`): the
    insurance and address check every visit; the registration bundle when
    none is on file, when a minor turned 18 (a bundle signed by a parent no
    longer counts), or when the wording changed in a way that needs a new
    signature (`resign_from_version`); the sharing list and the records
    request yearly; a minor's parents yearly; the adults list after 180 days.
  * **What the iPad is told when a form is sent** (`send_extras`): the facts
    filled into the text (the practice's numbers come from the
    `PRACTICE_INFO` setting, never from this public repository), the
    context the form's rules read, and the values offered for the patient
    to confirm.
  * **What a submitted form writes** (`record`), inside the submit's
    transaction: address and insurance as "patient-confirmed", consents with
    a hash of the exact text shown, the people and adults lists (replacing
    the previous list, which stays as history), parents, the patient
    advocate, contact preferences, photo ID, and the card and ID documents.
  * **Which value the patient sees next time** (`apply_openemr_snapshot`):
    OpenEMR's value until the patient confirms one; then Small Brain's,
    unless OpenEMR changed since the last import (staff updated it), in
    which case OpenEMR's. When both changed, nothing is overwritten and a
    conflict is kept for staff (an `OpenEMRSyncItem` with status
    'conflict'). A value the patient or staff confirmed before OpenEMR was
    ever read for it is kept, and OpenEMR's value becomes the baseline: the
    confirmation is the newer evidence (until go-live OpenEMR holds the
    Practice Fusion copy of 2026-11-18).
  * **A removed or replaced OpenEMR link takes its imports with it**
    (`forget_openemr`, 2026-12-04): what was brought in and never confirmed
    is deleted, the baselines are cleared and open conflicts are dropped, so
    a wrong link can never show one patient another person's address or
    insurance on the iPad.

Nothing here is deleted: a replaced, revoked or expired row stays, marked.
The one exception is `forget_openemr`'s unconfirmed imports, which may not
be this patient's at all.
"""
import datetime
import hashlib
import io
import json
import logging
import os
import re
import uuid

from django.conf import settings
from django.core.files.base import ContentFile
from django.db.models import Q
from django.utils import timezone

from emr import pharmacies
from emr import simple_pdf
from emr.models import (CheckInSession, ConsentRecord, ContactPreference, Document, FaxRecipient, Label, MinorCareAdult,
                        OpenEMRPatientLink, OpenEMRSyncItem, PatientAddress, PatientAdvocate, PatientCoverage,
                        PatientParent, PatientPharmacy, PhotoIdRecord, RecordRelease, SharingContact)

LOGGER = logging.getLogger('smallbrain.registration')

LABEL_NAME = 'Registration'
LABEL_CSS = 'todo-label-outline'
SHARING_DAYS = 365
ADULTS_DAYS = 180          # MCL 700.5103
PARENTS_CONFIRM_DAYS = 365
CARD_PHOTO_DAYS = 365
# Registration is asked again every 300 days (owner 2026-12-05), and the
# emergency contacts, patient advocate and "people we may talk with" forms
# come due with it.
REGISTRATION_DAYS = 300
REGISTRATION_KEYS = ('coverage', 'registration', 'emergency_contacts', 'advocate', 'minor_family', 'sharing',
                     'records_from_others', 'release', 'teen_private')
# The cards a patient can carry (PatientCoverage.kind) and the order they
# are billed in. With an Advantage plan the red, white and blue card is kept
# for reference and never billed.
CARD_KINDS = ('medicare', 'advantage', 'rx', 'supplement', 'medicaid', 'other')
KIND_NAMES = {'medicare': 'Medicare', 'advantage': 'Medicare Advantage', 'rx': 'Prescription card',
              'supplement': 'Medicare supplement', 'medicaid': 'Medicaid', 'other': 'Insurance', '': 'Insurance'}
BILLED_RANKS = ('primary', 'secondary', 'third', 'fourth')
MAX_EMERGENCY = 2

PRACTICE_DEFAULTS = {
    'practice_name': 'our practice',
    'physician_name': '',
    'office_hours': '',
    'office_phone': '',
    'after_hours_line': '',
    'privacy_officer': 'our Privacy Officer',
    'privacy_phone': '',
    'practice_address': '',
    'practice_fax': '',
    'npp_effective_date': '',
}

ADDRESS_FIELDS = ('line1', 'line2', 'city', 'state', 'zip_code')
COVERAGE_FIELDS = ('payer', 'plan', 'member_id', 'group_number', 'subscriber_name', 'subscriber_relationship')
HEARS = {'everything': 'Everything', 'appointments_billing': 'Only appointments and billing'}
ADVOCATE = {'yes': 'Yes', 'no': 'No', 'unknown': "I'm not sure"}


def enabled():
    """REGISTRATION_FORMS_ENABLED (default off): the forms are offered and
    the registration routes answer. Off, nothing changes for any Mac or
    iPad."""
    return bool(getattr(settings, 'REGISTRATION_FORMS_ENABLED', False))


def sync_enabled():
    """OPENEMR_SYNC_ENABLED (default off, until OpenEMR is live)."""
    return bool(getattr(settings, 'OPENEMR_SYNC_ENABLED', False))


def auto_import_enabled():
    """OPENEMR_AUTO_IMPORT_ENABLED (default on, 2026-12-04): a Mac signed in
    to OpenEMR brings a linked chart's address and insurance in on its own
    when the insurance-and-address form is ticked on the check-in sheet.
    `status` reports it as `openemr_auto_import`, so switching it off quiets
    every Mac with no app update. A server without this rule never reports
    it, and the Mac then brings nothing in on its own: before this rule an
    import replaced a value the patient had confirmed when OpenEMR had never
    been read for them."""
    return bool(getattr(settings, 'OPENEMR_AUTO_IMPORT_ENABLED', True))


def _log(event, **fields):
    LOGGER.info(json.dumps(dict(severity='INFO', message=event, event=event,
                                serviceContext={'service': 'smallbrain-api'}, **fields), default=str))


def practice_facts():
    raw = getattr(settings, 'PRACTICE_INFO', None) or os.environ.get('PRACTICE_INFO') or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            LOGGER.warning('PRACTICE_INFO is not JSON; using defaults')
            raw = {}
    facts = dict(PRACTICE_DEFAULTS)
    if isinstance(raw, dict):
        facts.update({k: str(v) for k, v in raw.items() if k in PRACTICE_DEFAULTS and v not in (None, '')})
    return facts


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def civil_dob(profile):
    if profile is None or profile.date_of_birth is None:
        return None
    return profile.date_of_birth.astimezone(datetime.timezone.utc).date()


def age_on(dob, day):
    if dob is None:
        return None
    return day.year - dob.year - ((day.month, day.day) < (dob.month, dob.day))


def eighteenth_birthday(dob):
    if dob is None:
        return None
    try:
        return dob.replace(year=dob.year + 18)
    except ValueError:                      # 29 February
        return datetime.date(dob.year + 18, 3, 1)


def _profile(user):
    try:
        return user.profile
    except Exception:
        return None


def _display(user):
    if user is None:
        return ''
    return user.get_full_name() or user.username


def _day(value):
    """m/d/yyyy, no leading zeros."""
    return '%d/%d/%d' % (value.month, value.day, value.year)


def _norm(value):
    return ' '.join(str(value or '').split()).lower()


def fingerprint(values, names):
    """A hash of the fields that matter, spaces and case ignored, so the same
    value typed twice compares equal."""
    joined = '\x1f'.join(_norm(values.get(n) if isinstance(values, dict) else getattr(values, n, ''))
                         for n in names)
    return hashlib.sha256(joined.encode('utf-8')).hexdigest()


def _values(row, names):
    return {n: getattr(row, n) or '' for n in names}


def coverage_line(coverage):
    if coverage is None:
        return ''
    name = coverage.plan or coverage.payer or KIND_NAMES.get(coverage.kind) or 'Insurance on file'
    digits = ''.join(ch for ch in coverage.member_id if ch.isalnum())
    return '%s · ID ending in %s' % (name, digits[-4:]) if digits else name


def card_title(kind):
    name = KIND_NAMES.get(kind, 'Insurance')
    return name if name.endswith('card') else name + ' card'


def active_coverages(patient):
    """The cards the patient has now, in billing order, then the reference
    Medicare card and the prescription card."""
    order = {rank: n for n, rank in enumerate(BILLED_RANKS + ('reference', 'rx'))}
    rows = list(PatientCoverage.objects.filter(patient=patient, active=True))
    return sorted(rows, key=lambda r: (order.get(r.rank, 99), r.id))


def coverage_lines(rows):
    return 'We have: ' + '; '.join(coverage_line(r) for r in rows) if rows else ''


def rerank(patient):
    """Work out every card's `rank` from the kinds the patient has
    (PatientCoverage's docstring). (patient, rank) is unique, so rows that
    move are parked on a throwaway rank first."""
    rows = list(PatientCoverage.objects.filter(patient=patient).order_by('id'))
    active = {}
    for row in rows:
        if row.active and row.kind:
            active.setdefault(row.kind, row)
    billed = ['advantage'] if 'advantage' in active else (['medicare'] if 'medicare' in active else [])
    billed += [k for k in ('other', 'supplement', 'medicaid') if k in active]
    want = {active[kind].id: rank for kind, rank in zip(billed, BILLED_RANKS)}
    if 'advantage' in active and 'medicare' in active:
        want[active['medicare'].id] = 'reference'
    if 'rx' in active:
        want[active['rx'].id] = 'rx'
    taken = set(want.values())
    rest = [r for r in rows if r.id not in want]
    for row in rest:                       # a row whose own rank is free keeps it
        special = row.rank in ('reference', 'rx') or (row.kind and row.rank in BILLED_RANKS)
        if row.rank not in taken and not special and not row.rank.startswith('~'):
            want[row.id] = row.rank
            taken.add(row.rank)
    for row in rest:
        if row.id in want:
            continue
        n = 1
        while 'x:%d' % n in taken:
            n += 1
        want[row.id] = 'x:%d' % n
        taken.add(want[row.id])
    moving = [r for r in rows if r.rank != want[r.id]]
    for row in moving:
        PatientCoverage.objects.filter(pk=row.pk).update(rank='~%d' % row.id)
    for row in moving:
        PatientCoverage.objects.filter(pk=row.pk).update(rank=want[row.id])
        row.rank = want[row.id]
    return bool(moving)


def emergency_contacts(contact):
    """([{name, relationship, phone}], confirmed_at iso or None). A chart
    from before the list existed has the one contact Registration asked for."""
    if contact is None:
        return [], None
    data = _dict(contact.emergency_list)
    if isinstance(data.get('contacts'), list):
        people = [{'name': str(c.get('name') or ''), 'relationship': str(c.get('relationship') or ''),
                   'phone': str(c.get('phone') or '')}
                  for c in data['contacts'] if isinstance(c, dict) and c.get('name')]
        return people[:MAX_EMERGENCY], data.get('confirmed_at')
    if contact.emergency_name:
        return [{'name': contact.emergency_name, 'relationship': contact.emergency_relationship,
                 'phone': contact.emergency_phone}], _iso(contact.confirmed_at)
    return [], None


def write_emergency(patient, people, now, source):
    contact, _ = ContactPreference.objects.get_or_create(patient=patient)
    before, _ = emergency_contacts(contact)
    people = people[:MAX_EMERGENCY]
    first = people[0] if people else {}
    contact.emergency_name = first.get('name', '')[:200]
    contact.emergency_relationship = first.get('relationship', '')[:40]
    contact.emergency_phone = first.get('phone', '')[:20]
    contact.emergency_list = json.dumps({'contacts': people, 'confirmed_at': now.isoformat(), 'source': source})
    contact.save()
    return before != people


def successor_of(advocate):
    data = _dict(advocate.successor) if advocate is not None else {}
    if not data.get('name'):
        return None
    return {'name': str(data.get('name')), 'relationship': str(data.get('relationship') or ''),
            'phone': str(data.get('phone') or '')}


# ---------------------------------------------------------------------------
# People already on file (owner 2026-12-17): offered as buttons wherever a
# form asks for a person, so nobody types the same name and number on every
# form. See `registration_forms._pick_field`.
# ---------------------------------------------------------------------------

MAX_KNOWN_PEOPLE = 8
# The questions a tapped person answers, and the record that says who
# holds that role now (so the button opens already chosen, as the name
# used to open already typed).
PERSON_PICK_KEYS = (['emergency%d_pick' % n for n in range(1, MAX_EMERGENCY + 1)] +
                    ['advocate_pick', 'successor_pick', 'guarantor_pick'] +
                    ['person%d_pick' % n for n in range(1, 5)] +
                    [kind + '_subscriber_pick' for kind in CARD_KINDS])


def _person_key(name):
    return ' '.join(str(name or '').split()).casefold()


def known_people(patient, now):
    """[{name, relationship, phone}], one per name, for every person the
    chart names in any role. Where two records name the same person, the
    newer one's relationship and phone are used and the older one only
    fills what the newer lacks."""
    from emr import check_in_forms as forms
    from emr import registration_forms as reg
    # A word the forms no longer offer ("Child", before 2026-12-05) is not
    # put on a button.
    words = set(reg.RELATIONSHIPS + reg.SUBSCRIBER_RELATIONSHIPS + reg.PARENT_RELATIONSHIPS
                + reg.ADULT_RELATIONSHIPS + ['Parent'])
    found = []      # (when, order, person)

    def add(when, name, relationship='', phone=''):
        name = ' '.join(str(name or '').split())
        relationship = str(relationship or '').strip()
        if relationship not in words:
            relationship = ''
        if name and not forms.filler_answer(name):
            found.append((when, len(found), {'name': name[:200], 'relationship': relationship,
                                             'phone': str(phone or '').strip()}))

    def moment(value):
        if isinstance(value, str):
            try:
                value = datetime.datetime.fromisoformat(value)
            except ValueError:
                return None
        return value

    contact = ContactPreference.objects.filter(patient=patient).first()
    emergency, confirmed = emergency_contacts(contact)
    for person in emergency:
        add(moment(confirmed), person['name'], person['relationship'], person['phone'])
    advocate = PatientAdvocate.objects.filter(patient=patient).first()
    if advocate is not None and advocate.has_advocate == 'yes':
        add(advocate.confirmed_at, advocate.name, advocate.relationship, advocate.phone)
        successor = successor_of(advocate)
        if successor:
            add(advocate.confirmed_at, successor['name'], successor['relationship'], successor['phone'])
    for row in _active(SharingContact.objects.filter(patient=patient), now).select_related('consent').order_by('id'):
        add(row.consent.signed_at if row.consent_id else None, row.name, row.relationship, row.phone)
    if contact is not None:
        add(contact.confirmed_at, contact.guarantor_name, contact.guarantor_relationship, contact.guarantor_phone)
    for row in PatientParent.objects.filter(patient=patient, ended_at__isnull=True).order_by('position', 'id'):
        add(row.confirmed_at, row.name, row.relationship, row.phone)
    for row in _active(MinorCareAdult.objects.filter(patient=patient), now).select_related('consent').order_by('id'):
        add(row.consent.signed_at if row.consent_id else None, row.name, row.relationship, row.phone)
    for row in active_coverages(patient):
        add(row.updated_at, row.subscriber_name, row.subscriber_relationship)

    own = _person_key('%s %s' % (patient.first_name or '', patient.last_name or ''))
    merged, order = {}, []
    newest_first = sorted(found, key=lambda item: (-item[0].timestamp() if item[0] else float('inf'), item[1]))
    for _, _, person in newest_first:
        key = _person_key(person['name'])
        if key == own:
            continue
        if key not in merged:
            merged[key] = dict(person)
            continue
        for field in ('relationship', 'phone'):
            if not merged[key][field]:
                merged[key][field] = person[field]
    # Listed in the order the chart names them (emergency contacts first),
    # so the list doesn't shuffle when one record is confirmed again.
    for _, _, person in found:
        key = _person_key(person['name'])
        if key in merged and key not in order:
            order.append(key)
    return [merged[key] for key in order[:MAX_KNOWN_PEOPLE]]


def person_option(person):
    """The words on a person's button."""
    return ' · '.join(x for x in (person['name'], person['relationship'], person['phone']) if x)


def people_extras(patient, now):
    """(facts, context, prefill) for the people buttons: the buttons, the
    person behind each one (kept with the session, never sent to the iPad),
    and the button already chosen for each role someone holds now."""
    people = known_people(patient, now)
    choices = {person_option(p): p for p in people}
    by_name = {_person_key(p['name']): option for option, p in choices.items()}
    prefill = {}

    def holds(key, name):
        option = by_name.get(_person_key(name))
        if option:
            prefill[key] = option

    contact = ContactPreference.objects.filter(patient=patient).first()
    for n, person in enumerate(emergency_contacts(contact)[0], start=1):
        holds('emergency%d_pick' % n, person['name'])
    if contact is not None:
        holds('guarantor_pick', contact.guarantor_name)
    advocate = PatientAdvocate.objects.filter(patient=patient).first()
    if advocate is not None and advocate.has_advocate == 'yes':
        holds('advocate_pick', advocate.name)
        successor = successor_of(advocate)
        if successor:
            holds('successor_pick', successor['name'])
    sharing = list(_active(SharingContact.objects.filter(patient=patient), now).order_by('id'))[:4]
    for n, row in enumerate(sharing, start=1):
        holds('person%d_pick' % n, row.name)
    return ({'known_people': list(choices), 'people_choices': choices}, {'has_people': bool(choices)}, prefill)


def person_answer(answers, facts, prefix, notes=None, role=''):
    """{name, relationship, phone} for the person a form names in the slot
    `prefix`, tapped or typed, else None. A tapped person is found again in
    the list that was sent with the form."""
    from emr.registration_forms import NO_ONE, SOMEONE_ELSE
    choices = (facts or {}).get('people_choices') or {}
    pick = answers.get(prefix + '_pick')
    if pick and pick not in (SOMEONE_ELSE, NO_ONE):
        person = choices.get(pick)
        if not isinstance(person, dict) or not person.get('name'):
            if notes is not None:
                notes.append('The %s chosen on the iPad could not be found again: ask who at the desk'
                             % (role or 'person'))
            return None
        return {'name': str(person['name']), 'relationship': str(person.get('relationship') or ''),
                'phone': str(person.get('phone') or '')}
    name = ' '.join(str(answers.get(prefix + '_name') or '').split())
    if not name:
        return None
    person = {'name': name, 'relationship': answers.get(prefix + '_relationship', '') or '',
              'phone': answers.get(prefix + '_phone', '') or ''}
    # The same person typed again with another number: this role takes what
    # was typed, and staff are told the chart now holds two numbers.
    for other in choices.values():
        if (isinstance(other, dict) and _person_key(other.get('name')) == _person_key(name)
                and person['phone'] and other.get('phone') and other['phone'] != person['phone']):
            if notes is not None:
                notes.append('%s is on file with two phone numbers: check which is right' % name)
            break
    return person


def _relationship(value):
    """A relationship worth offering back: the words changed on 2026-12-05
    ("Child" became Son or Daughter), and an old word is asked again."""
    from emr.registration_forms import RELATIONSHIPS
    return value if value in RELATIONSHIPS else ''


def address_line(address):
    if address is None:
        return ''
    parts = [address.line1, address.line2, address.city]
    text = ', '.join(p for p in parts if p)
    tail = ' '.join(p for p in (address.state, address.zip_code) if p)
    return '%s, %s' % (text, tail) if tail else text


def _valid(row, now):
    return row.revoked_at is None and (row.expires_at is None or row.expires_at > now)


def _active(qs, now):
    return qs.filter(revoked_at__isnull=True).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))


def latest_consent(patient, kind, now=None):
    now = now or timezone.now()
    return (_active(ConsentRecord.objects.filter(patient=patient, kind=kind), now)
            .order_by('-signed_at', '-id').first())


def registration_label():
    """The shared "Registration" label (drawn as a border only on the Mac),
    created on first use. One canonical row, never one per document."""
    label = Label.objects.filter(name__iexact=LABEL_NAME, is_all=True).order_by('id').first()
    if label is None:
        label = Label.objects.create(name=LABEL_NAME, css_class=LABEL_CSS, is_all=True)
    return label


def label_document(document):
    if document is not None:
        document.labels.add(registration_label())


# ---------------------------------------------------------------------------
# What is due
# ---------------------------------------------------------------------------

def status(patient, now=None):
    """Everything registration knows about a chart, for the Mac: the due
    forms (with reasons and whether the Check-In sheet ticks them), the
    address, insurance, parents, advocate, contact preferences, consents,
    people and adults lists, releases, photo ID, and OpenEMR differences and
    conflicts."""
    from emr import check_in_forms as forms
    now = now or timezone.now()
    today = timezone.localdate(now)
    profile = _profile(patient)
    dob = civil_dob(profile)
    age = age_on(dob, today)
    minor = age is not None and age < 18

    # Insurance and address are asked by Check-in itself at every visit
    # (owner 2026-12-05); the Insurance and address form is sent by hand.
    due = []
    reg = latest_consent(patient, 'registration', now)
    eighteen = eighteenth_birthday(dob)
    turned_18 = bool(reg and not minor and eighteen and
                     timezone.localtime(reg.signed_at).date() < eighteen)
    resign = forms.FORMS['registration'].get('resign_from_version', 1)
    cutoff = now - datetime.timedelta(days=REGISTRATION_DAYS)
    stale = bool(reg) and reg.signed_at <= cutoff
    registration_ok = bool(reg) and not turned_18 and reg.form_version >= resign and not stale
    if not registration_ok:
        if turned_18:
            reason = 'Turned 18 on %s: adult forms are due' % _day(eighteen)
        elif reg is None:
            reason = 'New: no registration on file'
        elif stale:
            reason = 'Last signed %s: asked again every %d days' % (
                _day(timezone.localtime(reg.signed_at).date()), REGISTRATION_DAYS)
        else:
            reason = 'The wording changed: a new signature is needed'
        due.append({'form': 'registration', 'reason': reason, 'tick': True})

    def _last(form_key):
        return (CheckInSession.objects.filter(patient=patient, form_key=form_key,
                                              status__in=('submitted', 'reviewed'))
                .order_by('-submitted_at').first())

    def _with_registration(form_key, never):
        """Due with Registration; otherwise only when it was never filled in."""
        last = _last(form_key)
        if not registration_ok:
            if last is None or last.submitted_at is None or last.submitted_at <= cutoff or turned_18 \
                    or reg is None or last.submitted_at < reg.signed_at:
                due.append({'form': form_key, 'reason': 'Asked with registration', 'tick': True})
        elif last is None and never:
            due.append({'form': form_key, 'reason': never, 'tick': True})

    contact_row = ContactPreference.objects.filter(patient=patient).first()
    advocate_row = PatientAdvocate.objects.filter(patient=patient).first()
    _with_registration('emergency_contacts', None if emergency_contacts(contact_row)[0] else 'None on file')
    if not minor:
        _with_registration('advocate', None if advocate_row is not None else 'Never asked')

    sharing = latest_consent(patient, 'sharing_people', now)
    last_list = ConsentRecord.objects.filter(patient=patient, kind='sharing_people').order_by('-signed_at').first()
    asked = _last('sharing')
    if not registration_ok:
        if asked is None or asked.submitted_at is None or asked.submitted_at <= cutoff or turned_18 \
                or reg is None or asked.submitted_at < reg.signed_at:
            due.append({'form': 'sharing', 'reason': 'Asked with registration', 'tick': True})
    elif sharing is None and last_list is not None and last_list.revoked_at is None and last_list.expires_at \
            and last_list.expires_at <= now:
        due.append({'form': 'sharing', 'tick': True, 'reason': 'The list expired on %s' % _day(
            timezone.localtime(last_list.expires_at).date())})
    elif sharing is None and asked is None:
        due.append({'form': 'sharing', 'reason': 'No list on file', 'tick': True})

    # "Get my records from my other doctors" is filled in once (owner
    # 2026-12-05) and sent again only when staff choose to.
    records_ever = ConsentRecord.objects.filter(patient=patient, kind='records_from_others').order_by(
        '-signed_at').first()
    if records_ever is None and _last('records_from_others') is None:
        due.append({'form': 'records_from_others', 'tick': True,
                    'reason': 'Not on file' if registration_ok else 'Asked with registration'})
    if minor:
        parents = latest_consent(patient, 'minor_parents', now)
        if parents is None or parents.signed_at < now - datetime.timedelta(days=PARENTS_CONFIRM_DAYS):
            due.append({'form': 'minor_family',
                        'reason': 'Parents not on file' if parents is None else 'Confirm the parents (yearly)',
                        'tick': True})
        else:
            last_adults = ConsentRecord.objects.filter(patient=patient, kind='minor_adults') \
                .order_by('-signed_at').first()
            if last_adults and last_adults.revoked_at is None and last_adults.expires_at and \
                    last_adults.expires_at <= now:
                due.append({'form': 'minor_family', 'tick': True,
                            'reason': 'Adults list expired on %s' % _day(
                                timezone.localtime(last_adults.expires_at).date())})
    if age is not None and 14 <= age <= 17:
        due.append({'form': 'teen_private', 'reason': 'Ages 14–17: a private page for the teen', 'tick': False})

    addresses = list(PatientAddress.objects.filter(patient=patient).exclude(line1='').order_by('kind'))
    home_zip = next((a.zip_code for a in addresses if a.kind == 'home'), '')
    current = active_coverages(patient)
    coverages = current + list(PatientCoverage.objects.filter(patient=patient, active=False).order_by('-updated_at'))
    advocate, contact = advocate_row, contact_row
    people, people_at = emergency_contacts(contact)

    # One line per form for the Mac's "Forms and consents" and its Check-In
    # sheet: when it was last done, when it is next due, and `guard` when it
    # is greyed until then (Registration) or after one use (the records form).
    due_keys = {item['form'] for item in due}
    form_rows = []
    for key in ('registration', 'emergency_contacts', 'advocate', 'sharing', 'records_from_others'):
        if key == 'advocate' and minor:
            continue
        last = _last(key)
        last_at = last.submitted_at if last else None
        next_due = None
        if key == 'registration':
            last_at = reg.signed_at if reg else last_at
            next_due = reg.signed_at + datetime.timedelta(days=REGISTRATION_DAYS) if reg else None
        elif key == 'records_from_others' and records_ever is not None:
            last_at = records_ever.signed_at
        elif key == 'sharing' and reg is not None:
            next_due = reg.signed_at + datetime.timedelta(days=REGISTRATION_DAYS)
        form_rows.append({'form': key, 'title': forms.FORMS[key]['title'], 'last_at': _iso(last_at),
                          'next_due': _iso(next_due), 'due': key in due_keys,
                          'guard': key in ('registration', 'records_from_others'),
                          'once': key == 'records_from_others',
                          'document_id': last.document_id if last else None})
    photo_id = PhotoIdRecord.objects.filter(patient=patient).order_by('-photographed_at').first()
    consents = {}
    for row in ConsentRecord.objects.filter(patient=patient).select_related('recorded_by', 'revoked_by') \
            .order_by('-signed_at', '-id'):
        consents.setdefault(row.kind, row)
    return {
        'enabled': True,
        'minor': minor,
        'age': age,
        'turned_18': turned_18,
        'turned_18_on': eighteen.isoformat() if turned_18 else None,
        'due': due,
        'addresses': [_address_json(a) for a in addresses],
        'coverages': [_coverage_json(c) for c in coverages],
        'parents': [_parent_json(p) for p in PatientParent.objects.filter(patient=patient, ended_at__isnull=True)
                    .order_by('position', 'id')],
        'parents_history': PatientParent.objects.filter(patient=patient, ended_at__isnull=False).count(),
        'advocate': _advocate_json(advocate),
        'contact': _contact_json(contact),
        'emergency_contacts': {'contacts': people, 'confirmed_at': people_at},
        'forms': form_rows,
        'registration_days': REGISTRATION_DAYS,
        'consents': [_consent_json(c, now) for c in consents.values()],
        'sharing': [_contact_person_json(c) for c in _active(SharingContact.objects.filter(patient=patient), now)
                    .order_by('id')],
        'minor_adults': [_adult_json(a) for a in _active(MinorCareAdult.objects.filter(patient=patient), now)
                         .order_by('id')],
        'releases': [_release_json(r) for r in _active(RecordRelease.objects.filter(patient=patient), now)
                     .order_by('-id')],
        'photo_id': _photo_id_json(photo_id, today),
        'conflicts': [_conflict_json(x) for x in OpenEMRSyncItem.objects.filter(patient=patient, status='conflict')
                      .order_by('id')],
        # The Mac may bring a linked chart's OpenEMR address and insurance in
        # on its own (`auto_import_enabled`). Absent on older servers.
        'openemr_auto_import': auto_import_enabled(),
        # The pharmacy on file (2026-12-08), and what staff pick from on My
        # Data: the area list's stores nearest the home address, and the
        # mail-order pharmacies (the insurance's own first).
        'pharmacies': {kind: _pharmacy_json(active_pharmacy(patient, kind)) for kind in PHARMACY_KINDS},
        'pharmacy_choices': {
            'nearby': [_store_json(r, home_zip) for r in pharmacies.nearby(home_zip, STAFF_PHARMACY_CHOICES)],
            'mail': pharmacies.mail_options(_plan_texts(current)),
        },
    }


def _iso(value):
    return value.isoformat() if value else None


def differs_from_openemr(row, names):
    return bool(row.openemr_fingerprint) and fingerprint(_values(row, names), names) != row.openemr_fingerprint


def _address_json(a):
    return {'id': a.id, 'kind': a.kind, 'line1': a.line1, 'line2': a.line2, 'city': a.city, 'state': a.state,
            'zip': a.zip_code, 'source': a.source, 'confirmed_at': _iso(a.confirmed_at),
            'differs_from_openemr': differs_from_openemr(a, ADDRESS_FIELDS) and a.source != 'openemr'}


def _coverage_json(c):
    return {'id': c.id, 'rank': c.rank, 'kind': c.kind, 'kind_name': KIND_NAMES.get(c.kind, 'Insurance'),
            'billed': c.active and c.rank in BILLED_RANKS,
            'rx_bin': c.rx_bin, 'rx_pcn': c.rx_pcn, 'rx_group': c.rx_group,
            'active': c.active, 'payer': c.payer, 'plan': c.plan,
            'member_id': c.member_id, 'group_number': c.group_number, 'subscriber_name': c.subscriber_name,
            'subscriber_relationship': c.subscriber_relationship,
            'subscriber_dob': c.subscriber_dob.isoformat() if c.subscriber_dob else None,
            'card_document_id': c.card_document_id, 'card_photographed_at': _iso(c.card_photographed_at),
            'source': c.source, 'confirmed_at': _iso(c.confirmed_at),
            'differs_from_openemr': differs_from_openemr(c, COVERAGE_FIELDS) and c.source != 'openemr'}


def _parent_json(p):
    return {'id': p.id, 'name': p.name, 'relationship': p.relationship, 'legal': p.legal,
            'lives_with': p.lives_with, 'phone': p.phone, 'email': p.email,
            'carries_insurance': p.carries_insurance, 'pays_bills': p.pays_bills, 'court_order': p.court_order,
            'court_order_document_id': p.court_order_document_id,
            'foster_card_document_id': p.foster_card_document_id, 'confirmed_at': _iso(p.confirmed_at)}


def _advocate_json(a):
    if a is None:
        return None
    return {'has_advocate': a.has_advocate, 'name': a.name, 'relationship': a.relationship, 'phone': a.phone,
            'wants_information': a.wants_information, 'document_id': a.document_id,
            'successor': successor_of(a), 'confirmed_at': _iso(a.confirmed_at)}


def _contact_json(c):
    if c is None:
        return None
    return {'detailed_voicemail': c.detailed_voicemail, 'texts': c.texts, 'email_ok': c.email_ok,
            'emergency_name': c.emergency_name, 'emergency_relationship': c.emergency_relationship,
            'emergency_phone': c.emergency_phone, 'guarantor_name': c.guarantor_name,
            'guarantor_relationship': c.guarantor_relationship, 'guarantor_phone': c.guarantor_phone,
            'guarantor_address': c.guarantor_address, 'confirmed_at': _iso(c.confirmed_at)}


def _consent_json(c, now):
    if c.revoked_at:
        state = 'revoked'
    elif c.expires_at and c.expires_at <= now:
        state = 'expired'
    else:
        state = 'active'
    return {'id': c.id, 'kind': c.kind, 'form_version': c.form_version, 'signer_name': c.signer_name,
            'signer_relationship': c.signer_relationship, 'paper': c.paper, 'document_id': c.document_id,
            'signed_at': _iso(c.signed_at), 'expires_at': _iso(c.expires_at), 'revoked_at': _iso(c.revoked_at),
            'revoked_by_name': _display(c.revoked_by), 'revoke_note': c.revoke_note, 'state': state}


def _contact_person_json(c):
    return {'id': c.id, 'name': c.name, 'relationship': c.relationship, 'phone': c.phone, 'hears': c.hears,
            'voicemail': c.voicemail, 'pickup': c.pickup, 'expires_at': _iso(c.expires_at)}


def _adult_json(a):
    return {'id': a.id, 'name': a.name, 'relationship': a.relationship, 'phone': a.phone,
            'may_agree_to': _list(a.may_agree_to), 'expires_at': _iso(a.expires_at)}


def _release_json(r):
    return {'id': r.id, 'recipient_name': r.recipient_name, 'recipient_detail': r.recipient_detail,
            'scope': r.scope, 'parts': _list(r.parts), 'purpose': r.purpose, 'sensitive': _list(r.sensitive),
            'expires_at': _iso(r.expires_at)}


def _photo_id_json(p, today):
    if p is None:
        return None
    return {'id': p.id, 'whose': p.whose, 'whose_name': p.whose_name, 'kind': p.kind,
            'issuing_state': p.issuing_state, 'expires_on': p.expires_on.isoformat() if p.expires_on else None,
            'expired': bool(p.expires_on and p.expires_on < today), 'name_matches': p.name_matches,
            'dob_matches': p.dob_matches, 'document_id': p.document_id,
            'photographed_at': _iso(p.photographed_at)}


def _conflict_json(item):
    payload = _dict(item.payload)
    return {'id': item.id, 'kind': item.kind, 'openemr': payload.get('openemr'),
            'small_brain': payload.get('small_brain'), 'rank': payload.get('rank'),
            'address_kind': payload.get('address_kind'), 'created_at': _iso(item.created_at)}


def _list(text):
    try:
        value = json.loads(text or '[]')
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _dict(text):
    try:
        value = json.loads(text or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# What a send tells the iPad
# ---------------------------------------------------------------------------

def send_extras(patient, profile, keys, now, recipient=None):
    """(facts, context, prefill) for a send that includes registration forms.
    `recipient` is (name, detail, fax_recipient_id) for the records release."""
    today = timezone.localdate(now)
    dob = civil_dob(profile)
    age = age_on(dob, today)
    minor = age is not None and age < 18
    facts = practice_facts()
    facts['first_name'] = patient.first_name or 'your child' if minor else (patient.first_name or '')
    cards = active_coverages(patient)
    # Until every card on file says which card it is, the patient is asked
    # which cards they carry (once), not "any changes?".
    known = bool(cards) and all(c.kind for c in cards)
    home = PatientAddress.objects.filter(patient=patient, kind='home').exclude(line1='').first()
    facts['coverage_line'] = coverage_lines(cards) if known else ''
    # Each card page names the card on file of its kind (2026-12-11), so
    # "Your insurance card" after Medicare and the supplement says which one.
    for row in cards:
        if row.kind:
            facts.setdefault('card_line_' + row.kind, 'We have: ' + coverage_line(row))
    contact = ContactPreference.objects.filter(patient=patient).first()
    emergency, _ = emergency_contacts(contact)
    facts['emergency_line'] = '; '.join(
        ' · '.join(x for x in (p['name'], p['relationship'], p['phone']) if x) for p in emergency)
    facts['address_line'] = address_line(home)
    # The pharmacy page (2026-12-08): the stores nearest the home address,
    # kept with the session so the answer is read back against the same list.
    local, mail = active_pharmacy(patient, 'local'), active_pharmacy(patient, 'mail')
    facts['nearby_pharmacies'], facts['pharmacy_choices'] = pharmacies.choices(home.zip_code if home else '')
    facts['mail_pharmacies'] = pharmacies.mail_options(_plan_texts(cards))
    facts['pharmacy_line'] = pharmacy_line(local)
    facts['mail_pharmacy_line'] = mail.name if mail else ''
    parents = list(PatientParent.objects.filter(patient=patient, ended_at__isnull=True).order_by('position', 'id'))
    for n, parent in enumerate(parents[:4], start=1):
        facts['parent_%d' % n] = parent.name
    adults = list(_active(MinorCareAdult.objects.filter(patient=patient), now).order_by('id'))
    facts['who_brought_options'] = [p.name for p in parents] + [a.name for a in adults]
    facts['one_year_from_today'] = _day(today + datetime.timedelta(days=365))
    if recipient:
        facts['recipient_line'] = ' · '.join(x for x in recipient[:2] if x)

    reg = latest_consent(patient, 'registration', now)
    eighteen = eighteenth_birthday(dob)
    photo_id = PhotoIdRecord.objects.filter(patient=patient).order_by('-photographed_at').first()
    context = {
        'minor': minor,
        'turned_18': bool(not minor and eighteen and reg and timezone.localtime(reg.signed_at).date() < eighteen),
        'registration': True,
        'has_coverage': known,
        'has_emergency': bool(emergency),
        'id_due': photo_id is None or (photo_id.expires_on is not None and photo_id.expires_on < today) or
        photo_id.document_id is None,
        'has_address': home is not None,
        'has_pharmacy': local is not None,
        'has_mail_pharmacy': mail is not None,
        'parent_count': len(parents[:4]) if not minor else 0,
        'has_email': bool(patient.email),
    }

    photo_cutoff = now - datetime.timedelta(days=CARD_PHOTO_DAYS)
    for kind in CARD_KINDS:
        row = next((c for c in cards if c.kind == kind), None)
        context['photo_due_' + kind] = bool(known and row is not None and (
            row.card_document_id is None or row.card_photographed_at is None
            or row.card_photographed_at < photo_cutoff))

    prefill = {}
    for row in cards:
        if row.kind and row.kind != 'medicare':
            prefill.update({row.kind + '_plan': row.plan or row.payer, row.kind + '_group': row.group_number})
    if cards and not known:
        legacy = next((c for c in cards if not c.kind), None)
        if legacy is not None:
            prefill.setdefault('other_plan', legacy.plan or legacy.payer)
            prefill.setdefault('other_group', legacy.group_number)
    for kind, prefix in (('home', ''), ('home2', 'home2_'), ('mailing', 'mail_')):
        row = PatientAddress.objects.filter(patient=patient, kind=kind).first()
        if row:
            prefill.update({prefix + 'line1': row.line1, prefix + 'line2': row.line2, prefix + 'city': row.city,
                            prefix + 'state': row.state, prefix + 'zip': row.zip_code})
    for prefix in ('', 'home2_', 'mail_'):
        prefill.setdefault(prefix + 'state', 'MI')
    # The people a form asks for open as buttons already chosen
    # (`people_extras`), where they used to open as names already typed.
    people_facts, people_context, people_prefill = people_extras(patient, now)
    facts.update(people_facts)
    context.update(people_context)
    prefill.update(people_prefill)
    advocate = PatientAdvocate.objects.filter(patient=patient).first()
    if advocate:
        prefill.update(advocate=ADVOCATE.get(advocate.has_advocate, ''))
    people = list(_active(SharingContact.objects.filter(patient=patient), now).order_by('id'))[:4]
    for n, person in enumerate(people, start=1):
        prefill.update({'person%d_hears' % n: HEARS.get(person.hears, '')})
    for n, parent in enumerate(parents[:4], start=1):
        prefill.update({'parent%d_name' % n: parent.name, 'parent%d_relationship' % n: parent.relationship,
                        'parent%d_phone' % n: parent.phone, 'parent%d_email' % n: parent.email})
    prefill = {k: v for k, v in prefill.items() if v}
    return facts, context, prefill


# Answers the chart's records already give (2026-12-11, SBR1
# PLAN_CHECKIN_IPAD_FLOW_2026-12.md section 2): carried into the forms, typed,
# for the patient to confirm (`check_in._carried`). A record outranks a past
# answer: staff may have changed it since.
RECORD_ANSWER_KEYS = frozenset(
    ['mail_elsewhere', 'home2', 'successor', 'voicemail', 'texts', 'email_ok'] +
    ['person%d_%s' % (n, what) for n in range(1, 5) for what in ('voicemail', 'pickup')] +
    ['add_person%d' % n for n in range(2, 5)])


def _record_day(when):
    return timezone.localdate(when).isoformat() if when else None


def record_answers(patient, now):
    """{key: (value, day)} from the records. A value of None means the record
    says nothing, and a past "Yes" to that question is not carried: the
    address or person it named is no longer on file."""
    from emr.registration_forms import MAX_PEOPLE
    out = {}
    for kind, key in (('mailing', 'mail_elsewhere'), ('home2', 'home2')):
        row = PatientAddress.objects.filter(patient=patient, kind=kind).exclude(line1='').first()
        out[key] = (True, _record_day(row.updated_at)) if row is not None else (None, None)
    advocate = PatientAdvocate.objects.filter(patient=patient).first()
    if advocate is not None:
        out['successor'] = ((True, _record_day(advocate.confirmed_at)) if successor_of(advocate)
                            else (None, None))
    people = list(_active(SharingContact.objects.filter(patient=patient), now)
                  .select_related('consent').order_by('id'))[:MAX_PEOPLE]
    for n, person in enumerate(people, start=1):
        day = _record_day(person.consent.signed_at if person.consent_id else None)
        out['person%d_voicemail' % n] = (person.voicemail, day)
        out['person%d_pickup' % n] = (person.pickup, day)
        if n > 1:
            out['add_person%d' % n] = (True, day)
    if people and len(people) < MAX_PEOPLE:
        out['add_person%d' % (len(people) + 1)] = (False, out['person1_voicemail'][1])
    contact = ContactPreference.objects.filter(patient=patient).first()
    if contact is not None and contact.source == 'staff' and contact.confirmed_at:
        day = _record_day(contact.confirmed_at)
        out['voicemail'] = ('Yes' if contact.detailed_voicemail else 'Only ask me to call back', day)
        out['texts'] = (contact.texts, day)
        out['email_ok'] = (contact.email_ok, day)
    return out


# ---------------------------------------------------------------------------
# What a submitted form writes
# ---------------------------------------------------------------------------

def text_hash(definition, answers):
    """SHA-256 of the exact text the patient was shown for the documents
    they answered (as personalized for them), with the form and version."""
    from emr import check_in_forms as forms
    parts = ['%s v%s' % (definition['key'], definition['version'])]
    for field in forms.fields(definition):
        if field['type'] == 'consent' and field['key'] in answers:
            parts += [field.get('summary', ''), field.get('document_text', '')]
    return hashlib.sha256('\n\x1e\n'.join(parts).encode('utf-8')).hexdigest()


def _signer(answers, patient):
    relationship = answers.get('signer_adult') or answers.get('signer_minor') or ''
    if relationship == 'Me, the patient':
        return _display(patient), 'Patient'
    return answers.get('signer_name') or '', relationship


def _consent(session, definition, answers, now, kind, expires_days=None, expires_at=None):
    name, relationship = _signer(answers, session.patient)
    if expires_at is None and expires_days:
        expires_at = now + datetime.timedelta(days=expires_days)
    return ConsentRecord.objects.create(
        patient=session.patient, kind=kind, form_key=definition['key'], form_version=definition['version'],
        text_sha256=text_hash(definition, answers), signer_name=name[:200], signer_relationship=relationship[:40],
        session=session, document=session.document, device_name=(session.device.name if session.device_id else '')[:100],
        signed_at=now, expires_at=expires_at, recorded_by=session.sent_by)


def _replace(qs, now, note):
    """End the previous active rows of a list the patient just answered
    again: they stay, marked."""
    return qs.filter(revoked_at__isnull=True).update(revoked_at=now, revoke_note=note[:300])


def record(session, definition, answers, now):
    """Write what a submitted registration form says. Runs inside the
    submit's transaction. Returns notes for staff (shown with the flags)."""
    notes = []
    key = definition['key']
    label_document(session.document)
    handler = {'coverage': _record_coverage, 'registration': _record_registration,
               'emergency_contacts': _record_emergency, 'advocate': _record_advocate,
               'sharing': _record_sharing, 'minor_family': _record_minor_family,
               'release': _record_release, 'records_from_others': _record_records_from_others}.get(key)
    if handler:
        handler(session, definition, answers, now, notes)
    _log('registration_recorded', session_id=session.id, form=key, notes=len(notes))
    return notes


def record_visit(session, definition, answers, now):
    """Check-in's own insurance, photo ID and address pages (owner
    2026-12-05). The check-in document is not a registration paper, so it
    gets no Registration label; the card and ID pictures it files do."""
    notes = []
    _record_coverage(session, definition, answers, now, notes)
    _record_pharmacy(session, answers, now, notes)
    _log('registration_visit_recorded', session_id=session.id, notes=len(notes))
    return notes


# ---------------------------------------------------------------------------
# The patient's pharmacy (2026-12-08)
# ---------------------------------------------------------------------------

PHARMACY_KINDS = ('local', 'mail')
STAFF_PHARMACY_CHOICES = 30
PHARMACY_FIELDS = ('npi', 'name', 'address', 'city', 'zip_code', 'phone', 'active')


def active_pharmacy(patient, kind):
    return PatientPharmacy.objects.filter(patient=patient, kind=kind, active=True).exclude(name='').first()


def pharmacy_line(row):
    """'Walgreens, 33 S Pere Marquette Hwy, Ludington'; a typed one is just
    its name."""
    if row is None:
        return ''
    return ', '.join(x for x in (row.name, row.address, row.city) if x)


def _plan_texts(cards):
    return [text for c in cards for text in (c.plan, c.payer) if text]


def _store_values(store):
    return {'npi': store['npi'], 'name': store['name'], 'address': store['address'], 'city': store['city'],
            'zip_code': store['zip'], 'phone': store['phone'], 'active': True}


def write_pharmacy(patient, kind, values, now, source, user=None, session=None):
    """Put `values` (PHARMACY_FIELDS) on file as the patient's `kind`
    pharmacy, confirmed now. Returns the names of the fields that changed."""
    row = PatientPharmacy.objects.filter(patient=patient, kind=kind).first() or \
        PatientPharmacy(patient=patient, kind=kind)
    full = {name: '' for name in PHARMACY_FIELDS if name != 'active'}
    full.update(values)
    full.setdefault('active', True)
    changed = _set(row, full)
    row.source, row.confirmed_at, row.updated_at, row.updated_by = source, now, now, user
    if session is not None:
        row.session = session
    row.save()
    return changed


def _end_pharmacy(patient, kind, now, source, user=None, session=None):
    """The patient no longer uses one: the row stays, inactive."""
    row = active_pharmacy(patient, kind)
    if row is None:
        return []
    row.active, row.source, row.confirmed_at, row.updated_at, row.updated_by = False, source, now, now, user
    if session is not None:
        row.session = session
    row.save()
    return ['active']


def _confirm_pharmacy(patient, kind, now, session):
    row = active_pharmacy(patient, kind)
    if row is not None:
        row.confirmed_at, row.session = now, session
        row.save(update_fields=['confirmed_at', 'session'])


def _record_pharmacy(session, answers, now, notes):
    """What Check-in's pharmacy page says. A store chosen from the list is
    found again by the option the patient tapped, against the list that was
    sent with the form (`pharmacy_choices`), never by matching names. A typed
    "don't know" is not a pharmacy: nothing is written, and staff are told."""
    from emr import check_in_forms as forms
    patient = session.patient
    facts = _dict(session.kiosk_data).get('facts') or {}
    if answers.get('pharmacy_same') == 'Yes':
        _confirm_pharmacy(patient, 'local', now, session)
    pick = answers.get('pharmacy_pick')
    if pick == pharmacies.NO_LOCAL:
        _end_pharmacy(patient, 'local', now, 'check_in', session=session)
    elif pick == pharmacies.SOMEWHERE_ELSE:
        typed = ' '.join(str(answers.get('pharmacy_other') or '').split())[:200]
        if forms.filler_answer(typed):
            notes.append('Pharmacy not named ("%s"): ask which one at the desk' % typed)
        else:
            write_pharmacy(patient, 'local', {'name': typed}, now, 'check_in', session=session)
            notes.append('Pharmacy typed in, not on the list: "%s"' % typed)
    elif pick:
        store = pharmacies.find((facts.get('pharmacy_choices') or {}).get(pick))
        if store is None:
            notes.append('The pharmacy chosen on the iPad could not be found again: ask which one at the desk')
        else:
            write_pharmacy(patient, 'local', _store_values(store), now, 'check_in', session=session)

    if answers.get('mail_order_same') == 'Yes':
        _confirm_pharmacy(patient, 'mail', now, session)
    if answers.get('mail_order') is False:
        _end_pharmacy(patient, 'mail', now, 'check_in', session=session)
    elif answers.get('mail_order') is True:
        choice = answers.get('mail_order_pick') or ''
        name = ' '.join(str(answers.get('mail_order_other') or '').split()) if choice == pharmacies.ANOTHER_MAIL \
            else choice
        if forms.filler_answer(name):
            notes.append('Mail-order pharmacy not named ("%s"): ask which one at the desk' % name)
        else:
            write_pharmacy(patient, 'mail', {'name': name[:200]}, now, 'check_in', session=session)


def _pharmacy_json(row):
    if row is None:
        return None
    return {'npi': row.npi, 'name': row.name, 'address': row.address, 'city': row.city, 'zip': row.zip_code,
            'phone': row.phone, 'on_list': bool(row.npi and pharmacies.find(row.npi)), 'source': row.source,
            'confirmed_at': _iso(row.confirmed_at), 'updated_at': _iso(row.updated_at),
            'updated_by': _display(row.updated_by) if row.updated_by_id else None}


def _store_json(store, home_zip):
    distance = pharmacies.miles(pharmacies.home_zip(home_zip), store['zip'])
    return {'npi': store['npi'], 'name': store['name'], 'address': store['address'], 'city': store['city'],
            'zip': store['zip'], 'phone': store['phone'],
            'miles': round(distance, 1) if distance is not None else None}


def _storage_image(kiosk, field_key):
    from django.core.files.storage import default_storage
    from PIL import Image
    drawing = (kiosk.get('drawings') or {}).get(field_key)
    if not drawing:
        return None
    try:
        with default_storage.open(drawing['image'], 'rb') as handle:
            jpeg = handle.read()
        width, height = Image.open(io.BytesIO(jpeg)).size
    except Exception:
        LOGGER.exception('registration image unreadable (non-fatal)')
        return None
    return jpeg, width, height


def _file_images(session, title, header, images, now, uuid_key):
    """One chart document (Registration label) holding `images` [(caption,
    (jpeg, w, h))], one per page section. Returns it, or None when no image
    could be read."""
    pages = [(caption, image) for caption, image in images if image]
    if not pages:
        return None
    local = timezone.localtime(now)
    doc = simple_pdf.Document()
    doc.text(title, size=18, bold=True, gap_after=6)
    for line in header:
        doc.text(line, size=10, gap_after=2)
    doc.space(10)
    for caption, (jpeg, width, height) in pages:
        doc.text(caption, size=12, bold=True, gap_after=4)
        doc.image(jpeg, width, height, box=420)
        doc.space(8)
    name = '%s %s' % (title, local.strftime('%-m/%-d/%Y'))
    document = Document(
        document_name=name, author=session.sent_by or session.patient, patient=session.patient,
        client_uuid=uuid.uuid5(uuid.NAMESPACE_URL, 'smallbrain-registration/%d/%s' % (session.id, uuid_key)),
        original_file_name='%s.pdf' % name.replace('/', '-'),
        extracted_text='\n'.join([title] + header + [c for c, _ in pages]), extracted_text_at=now)
    pdf = doc.render()
    document.file_size = len(pdf)
    document.document.save('registration.pdf', ContentFile(pdf), save=False)
    document.save()
    label_document(document)
    from problems_app.operations import add_problem_activity
    add_problem_activity(None, session.sent_by or session.patient,
                         'Added document: %s (photographed on the check-in iPad)' % name)
    return document


def _set(row, values):
    changed = []
    for name, value in values.items():
        value = value if value is not None else ''
        if getattr(row, name) != value:
            setattr(row, name, value)
            changed.append(name)
    return changed


def write_cards(patient, carried, values, now, source, user=None):
    """The cards a patient carries, as just told (the iPad's "Which cards do
    you have?", or staff). `carried` is the set of kinds; `values[kind]` the
    fields to write on that card. A kind not carried, and a card from before
    kinds were recorded, is marked as no longer held. Returns the rows by
    kind."""
    rows = list(PatientCoverage.objects.filter(patient=patient))
    by_kind = {r.kind: r for r in rows if r.kind}
    for row in rows:
        if row.active and (not row.kind or row.kind not in carried):
            row.active, row.source, row.confirmed_at, row.updated_at, row.updated_by = False, source, now, now, user
            row.save()
    parked = 0
    changes = []
    for kind in CARD_KINDS:
        if kind not in carried:
            continue
        row = by_kind.get(kind)
        if row is None:
            parked += 1
            row = PatientCoverage(patient=patient, kind=kind, rank='~n%d' % parked)
        fields = dict(values.get(kind) or {})
        dob = fields.pop('subscriber_dob', None)
        changed = _set(row, dict(fields, active=True))
        if 'subscriber_name' in fields and row.subscriber_dob != dob:
            row.subscriber_dob = dob
            changed.append('subscriber_dob')
        row.source, row.confirmed_at, row.updated_at, row.updated_by = source, now, now, user
        row.save()
        by_kind[kind] = row
        changes.append((row, changed))
    rerank(patient)
    for row, changed in changes:
        row.refresh_from_db(fields=['rank'])
        if changed and row.rank in BILLED_RANKS and not _old_medicare_row(row):
            enqueue(patient, 'coverage', _values(row, COVERAGE_FIELDS) | {'rank': row.rank}, changed)
    return by_kind


def _old_medicare_row(row):
    """Never send OpenEMR a pre-2018 Medicare number: it would replace the
    current one there, and Medicare refuses it on claims."""
    from emr import check_in_forms as forms
    return row.kind == 'medicare' and forms.old_medicare_number(row.member_id)


def _card_values(kind, answers):
    if kind == 'medicare':
        return {'plan': 'Medicare', 'payer': 'Medicare', 'member_id': answers.get('medicare_member_id', ''),
                'group_number': '', 'subscriber_name': '', 'subscriber_relationship': ''}
    plan = answers.get(kind + '_plan') or answers.get(kind + '_plan_known', '')
    mine = answers.get(kind + '_in_your_name') is not False
    dob = None
    if not mine and answers.get(kind + '_subscriber_dob'):
        dob = datetime.date.fromisoformat(answers[kind + '_subscriber_dob'])
    return {'plan': plan, 'payer': plan, 'member_id': answers.get(kind + '_member_id', ''),
            'group_number': answers.get(kind + '_group', ''),
            'subscriber_name': '' if mine else answers.get(kind + '_subscriber_name', ''),
            'subscriber_relationship': '' if mine else answers.get(kind + '_subscriber_relationship', ''),
            'subscriber_dob': dob}


def _card_subscriber(kind, values, answers, facts, notes):
    """Whose name the card is in, when a person on file was tapped."""
    if kind == 'medicare' or answers.get(kind + '_in_your_name') is not False:
        return
    person = person_answer(answers, facts, kind + '_subscriber', notes, 'insurance holder')
    if person is not None:
        values['subscriber_name'], values['subscriber_relationship'] = person['name'], person['relationship']


def _tidy_name(text):
    return ' '.join(str(text or '').split()).casefold()


def _card_details(patient, kind, values, answers, notes):
    """What the patient could not give is never written over what we have
    (2026-12-07). Filler ("Not with me", "n/a", a member ID with no digit) is
    no answer. With no number given, the number on file is kept when the
    plan is the same one; the group too when the card was not here to ask
    it. Staff are told what to do: copy the number from the picture, or ask
    for the card. Notes never carry a member ID."""
    from emr import check_in_forms as forms
    title = card_title(kind)
    here = answers.get('card_%s_with_you' % kind) == 'Take a picture'
    if kind != 'medicare' and forms.filler_answer(values['plan']):
        values['plan'] = values['payer'] = ''
    if values['group_number'] and forms.filler_answer(values['group_number']):
        values['group_number'] = ''
    typed = values['member_id']
    if forms.member_id_given(typed):
        return
    values['member_id'] = ''
    row = PatientCoverage.objects.filter(patient=patient, kind=kind).order_by('-active', '-id').first()
    on_file = row is not None and forms.member_id_given(row.member_id)
    same_plan = on_file and (kind == 'medicare' or not values['plan']
                             or _tidy_name(values['plan']) == _tidy_name(row.plan or row.payer))
    if same_plan:
        values['member_id'] = row.member_id
        if not values['plan'] or not here:                    # the record's spelling, typed from the card
            values['plan'], values['payer'] = row.plan, row.payer
        if not here:
            values['group_number'] = row.group_number
    if here:
        notes.append('%s: number not typed; %s' % (
            title, 'the number on file was kept, check it against the picture' if same_plan
            else 'copy it from the picture'))
    elif not same_plan:
        named = values['plan'] if kind != 'medicare' else ''
        if on_file and named:
            notes.append('%s: they named %s, the record had %s; no number for it, ask them to bring the card' % (
                title, named, row.plan or row.payer or 'another plan'))
        else:
            notes.append('%s: no number on file, ask them to bring the card' % title)


def _old_medicare_number(patient, values, notes):
    """A Medicare number from a card issued before 2018 (the Social Security
    number and a letter): Medicare has refused it on claims since 2020. A
    current number (MBI) already on file is kept, since a person keeps their
    MBI; otherwise the old number is kept so staff can see what the card
    says. Either way staff are told. The note never carries the number."""
    from emr import check_in_forms as forms
    if not forms.old_medicare_number(values.get('member_id')):
        return
    on_file = PatientCoverage.objects.filter(patient=patient, kind='medicare').order_by('-active').first()
    if on_file is not None and forms.mbi_ok(on_file.member_id):
        values['member_id'] = on_file.member_id
        notes.append('Medicare: the patient typed the number from an old card (before 2018); '
                     'the current Medicare number on file was kept')
    else:
        notes.append('Medicare: the number is from an old card (before 2018), which Medicare no longer takes; '
                     'look up the current Medicare number')


def _cards_no_longer_held(patient, answers, now, notes):
    """"I don't have this card anymore" (2026-12-11), offered only when
    nothing changed and a card's picture is due: the card is marked no
    longer held, as a card left unticked is when something changed, and
    staff are asked to check it and whether a new card replaced it. The
    note names the plan, never a number."""
    from emr.registration_forms import NO_LONGER
    gone = [kind for kind in CARD_KINDS if answers.get('card_%s_on_file' % kind) == NO_LONGER]
    if not gone:
        return
    for row in PatientCoverage.objects.filter(patient=patient, active=True, kind__in=gone).order_by('id'):
        row.active, row.source, row.confirmed_at, row.updated_at, row.updated_by = False, 'check_in', now, now, None
        row.save()
        notes.append('%s: they no longer have %s, so it is marked no longer held; check, and ask whether a '
                     'new card replaced it' % (card_title(row.kind), row.plan or row.payer or 'it'))
    rerank(patient)


def _record_coverage(session, definition, answers, now, notes):
    if any(key in answers for key in ('coverage_same', 'is_medicare', 'plan', 'insurance_card_front')):
        return _record_coverage_v1(session, definition, answers, now, notes)   # a form sent before 2026-12-05
    from emr.registration_forms import CARD_OPTIONS, NOT_WITH_ME
    kiosk = _dict(session.kiosk_data)
    patient = session.patient
    if answers.get('has_insurance') is False:
        PatientCoverage.objects.filter(patient=patient, active=True).update(
            active=False, source='check_in', confirmed_at=now, updated_at=now)
        rerank(patient)
    elif answers.get('has_insurance') is True:
        ticked = answers.get('cards') or []
        carried = {kind for kind in CARD_KINDS if CARD_OPTIONS[kind] in ticked}
        if answers.get('supplement_ask') == 'Yes':
            carried.add('supplement')
        values = {kind: _card_values(kind, answers) for kind in carried}
        for kind in carried:
            _card_subscriber(kind, values[kind], answers, kiosk.get('facts'), notes)
        for kind in sorted(carried, key=CARD_KINDS.index):
            _card_details(patient, kind, values[kind], answers, notes)
        if 'medicare' in carried:
            _old_medicare_number(patient, values['medicare'], notes)
        write_cards(patient, carried, values, now, 'check_in')
        if 'medicare' in carried and 'other' in carried and 'advantage' not in carried:
            notes.append('Medicare and another plan: check which one is billed first')
        if answers.get('supplement_ask') == 'Not sure':
            notes.append('Not sure whether they have a Medicare supplement')
    elif answers.get('insurance_changed') is False:
        _cards_no_longer_held(patient, answers, now, notes)
        PatientCoverage.objects.filter(patient=patient, active=True).update(
            source='check_in', confirmed_at=now, updated_at=now)

    local = timezone.localtime(now)
    who = 'photographed %s on %s' % (local.strftime('%-m/%-d/%Y'), session.device.name if session.device_id else 'the iPad')
    for kind in CARD_KINDS:
        if not answers.get('card_%s_front' % kind):
            if NOT_WITH_ME in (answers.get('card_%s_with_you' % kind), answers.get('card_%s_on_file' % kind)):
                notes.append('%s: not with them today, no picture' % card_title(kind))
            continue
        row = PatientCoverage.objects.filter(patient=patient, kind=kind, active=True).first()
        title = card_title(kind)
        plan = (row.plan or row.payer) if row is not None else ''
        images = [('Front', _storage_image(kiosk, 'card_%s_front' % kind)),
                  ('Back', _storage_image(kiosk, 'card_%s_back' % kind))]
        document = _file_images(session, title, [' · '.join(x for x in (plan, who) if x)], images, now,
                                'card-' + kind)
        if document is not None and row is not None:
            row.card_document, row.card_photographed_at = document, now
            row.save(update_fields=['card_document', 'card_photographed_at'])

    if answers.get('id_front'):
        _record_photo_id(session, answers, kiosk, now, notes, who)

    _record_addresses(session, answers, now)
    if answers.get('who_brought') == 'Someone else':
        notes.append('Brought today by %s, who is not on the parents or adults list' %
                     (answers.get('who_brought_name') or 'someone'))


def _record_coverage_v1(session, definition, answers, now, notes):
    kiosk = _dict(session.kiosk_data)
    patient = session.patient
    primary = PatientCoverage.objects.filter(patient=patient, rank='primary').first()
    same = answers.get('coverage_same')
    changed_or_new = same == 'It changed' or answers.get('has_insurance') is True
    none_now = same == "I don't have insurance now" or answers.get('has_insurance') is False
    if none_now:
        PatientCoverage.objects.filter(patient=patient, active=True).update(
            active=False, source='check_in', confirmed_at=now, updated_at=now)
        primary = PatientCoverage.objects.filter(patient=patient, rank='primary').first()
    elif changed_or_new:
        if primary is None:
            primary = PatientCoverage(patient=patient, rank='primary')
        mine = answers.get('in_your_name') is not False
        changed = _set(primary, {
            'active': True, 'plan': answers.get('plan', ''), 'payer': answers.get('plan', ''),
            'member_id': answers.get('member_id', ''), 'group_number': answers.get('group_number', ''),
            'subscriber_name': '' if mine else answers.get('subscriber_name', ''),
            'subscriber_relationship': '' if mine else answers.get('subscriber_relationship', '')})
        primary.subscriber_dob = (datetime.date.fromisoformat(answers['subscriber_dob'])
                                  if answers.get('subscriber_dob') and not mine else None)
        primary.source, primary.confirmed_at, primary.updated_at = 'check_in', now, now
        primary.save()
        enqueue(patient, 'coverage', _values(primary, COVERAGE_FIELDS) | {'rank': 'primary'}, changed)
    elif same == 'Still the same' and primary is not None:
        primary.source, primary.confirmed_at, primary.updated_at = 'check_in', now, now
        primary.save(update_fields=['source', 'confirmed_at', 'updated_at'])
    if not none_now and 'other_insurance' in answers:
        secondary = PatientCoverage.objects.filter(patient=patient, rank='secondary').first()
        if answers['other_insurance']:
            if secondary is None:
                secondary = PatientCoverage(patient=patient, rank='secondary')
            changed = _set(secondary, {'active': True, 'plan': answers.get('plan2', ''),
                                       'payer': answers.get('plan2', ''), 'member_id': answers.get('member_id2', '')})
            secondary.source, secondary.confirmed_at, secondary.updated_at = 'check_in', now, now
            secondary.save()
            if changed:
                enqueue(patient, 'coverage', _values(secondary, COVERAGE_FIELDS) | {'rank': 'secondary'}, changed)
        elif secondary is not None and secondary.active:
            secondary.active, secondary.source, secondary.confirmed_at, secondary.updated_at = \
                False, 'check_in', now, now
            secondary.save()

    local = timezone.localtime(now)
    who = 'photographed %s on %s' % (local.strftime('%-m/%-d/%Y'), session.device.name if session.device_id else 'the iPad')
    if answers.get('insurance_card_front') or answers.get('pharmacy_card_front'):
        images = [('Insurance card: front', _storage_image(kiosk, 'insurance_card_front')),
                  ('Insurance card: back', _storage_image(kiosk, 'insurance_card_back')),
                  ('Pharmacy card', _storage_image(kiosk, 'pharmacy_card_front'))]
        plan = primary.plan or primary.payer or 'insurance'
        document = _file_images(session, 'Insurance card', ['%s · %s' % (plan, who)], images, now, 'card')
        if document is not None and answers.get('insurance_card_front') and primary is not None:
            primary.card_document, primary.card_photographed_at = document, now
            primary.save(update_fields=['card_document', 'card_photographed_at'])

    if answers.get('id_front'):
        _record_photo_id(session, answers, kiosk, now, notes, who)

    _record_addresses(session, answers, now)
    if answers.get('who_brought') == 'Someone else':
        notes.append('Brought today by %s, who is not on the parents or adults list' %
                     (answers.get('who_brought_name') or 'someone'))


def _record_photo_id(session, answers, kiosk, now, notes, who):
    patient = session.patient
    profile = _profile(patient)
    barcode = (answers.get('id_back') or {}).get('barcode') or {}
    kinds = {"Driver's license or state ID": 'license', 'Passport': 'passport', 'Other photo ID': 'other'}
    kind = kinds.get(answers.get('id_kind'), 'other')
    minor = (_dict(session.kiosk_data).get('context') or {}).get('minor') is True
    expires = None
    if barcode.get('expires_on'):
        try:
            expires = datetime.date.fromisoformat(barcode['expires_on'])
        except ValueError:
            expires = None
    name_matches = dob_matches = None
    if barcode and not minor:
        if barcode.get('last_name'):
            name_matches = _norm(barcode.get('last_name')) == _norm(patient.last_name) and \
                (not barcode.get('first_name') or _norm(patient.first_name).startswith(_norm(barcode['first_name'])[:3]))
        if barcode.get('date_of_birth'):
            dob_matches = barcode['date_of_birth'] == (civil_dob(profile).isoformat() if civil_dob(profile) else '')
    header = [{'license': "Driver's license or state ID", 'passport': 'Passport'}.get(kind, 'Photo ID')
              + (' · %s' % barcode['issuing_state'] if barcode.get('issuing_state') else '')
              + (' · expires %s' % _day(expires) if expires else '') + ' · ' + who]
    if minor:
        header.append('For a child: the ID of the parent or guardian who filled in the form.')
    document = _file_images(session, 'Photo ID', header,
                            [('Front', _storage_image(kiosk, 'id_front')), ('Back', _storage_image(kiosk, 'id_back'))],
                            now, 'id')
    PhotoIdRecord.objects.create(
        patient=patient, whose='parent' if minor else 'patient', kind=kind,
        issuing_state=(barcode.get('issuing_state') or '')[:2].upper(), expires_on=expires,
        name_matches=name_matches, dob_matches=dob_matches, document=document, session=session,
        photographed_at=now)
    if name_matches is False or dob_matches is False:
        notes.append('Photo ID: the %s on the ID does not match the chart' % (
            'name and date of birth' if name_matches is False and dob_matches is False else
            'name' if name_matches is False else 'date of birth'))
    if expires and expires < timezone.localdate(now):
        notes.append('Photo ID expired on %s' % _day(expires))


def _record_addresses(session, answers, now):
    patient = session.patient
    for kind, prefix, present in (('home', '', True), ('home2', 'home2_', answers.get('home2') is True),
                                  ('mailing', 'mail_', answers.get('mail_elsewhere') is True)):
        if kind == 'home' and answers.get('address_same') == 'Yes':
            PatientAddress.objects.filter(patient=patient, kind='home').update(source='check_in', confirmed_at=now,
                                                                             updated_at=now)
            continue
        if not present or not answers.get(prefix + 'line1'):
            continue
        row, _ = PatientAddress.objects.get_or_create(patient=patient, kind=kind)
        changed = _set(row, {'line1': answers.get(prefix + 'line1', ''), 'line2': answers.get(prefix + 'line2', ''),
                             'city': answers.get(prefix + 'city', ''), 'state': answers.get(prefix + 'state', ''),
                             'zip_code': answers.get(prefix + 'zip', '')})
        row.source, row.confirmed_at, row.updated_at = 'check_in', now, now
        row.save()
        if changed:
            enqueue(patient, 'address', _values(row, ADDRESS_FIELDS) | {'kind': kind}, changed)


def _record_registration(session, definition, answers, now, notes):
    patient = session.patient
    contact, _ = ContactPreference.objects.get_or_create(patient=patient)
    facts = _dict(session.kiosk_data).get('facts')
    payer = (person_answer(answers, facts, 'guarantor', notes, 'person who pays the bills')
             if answers.get('guarantor') else None) or {}
    _set(contact, {
        'detailed_voicemail': answers.get('voicemail') == 'Yes', 'texts': answers.get('texts') is True,
        'email_ok': answers.get('email_ok') is True,
        'guarantor_name': payer.get('name', ''),
        'guarantor_relationship': payer.get('relationship', ''),
        'guarantor_phone': payer.get('phone', ''),
        'guarantor_address': answers.get('guarantor_address', '') if payer else ''})
    contact.source, contact.confirmed_at = 'check_in', now
    contact.save()
    if 'emergency_name' in answers:        # a Registration form sent before 2026-12-05 asked it
        write_emergency(patient, [{'name': answers['emergency_name'],
                                   'relationship': answers.get('emergency_relationship', ''),
                                   'phone': answers.get('emergency_phone', '')}], now, 'check_in')
    enqueue(patient, 'contact', {'detailed_voicemail': contact.detailed_voicemail, 'texts': contact.texts,
                                 'email_ok': contact.email_ok, 'notice_received': True},
            ['detailed_voicemail', 'texts', 'email_ok', 'notice_received'])
    if 'advocate' in answers:              # likewise
        _record_advocate(session, definition, answers, now, notes)
    agreed = (answers.get('care_consent') == 'I agree' and answers.get('payment_consent') == 'I agree'
              and str(answers.get('privacy_ack', '')).startswith('I was offered'))
    if agreed and answers.get('signature'):
        _consent(session, definition, answers, now, 'registration')
        _end_parents_if_adult(session, now)
    else:
        notes.append('Registration not signed: the patient asked to talk to staff first')


def _record_emergency(session, definition, answers, now, notes):
    patient = session.patient
    if answers.get('emergency_same') == 'Still the same':
        contact = ContactPreference.objects.filter(patient=patient).first()
        write_emergency(patient, emergency_contacts(contact)[0], now, 'check_in')
        return
    facts = _dict(session.kiosk_data).get('facts')
    people = []
    for n in range(1, MAX_EMERGENCY + 1):
        person = person_answer(answers, facts, 'emergency%d' % n, notes, 'emergency contact')
        if person and _person_key(person['name']) not in [_person_key(p['name']) for p in people]:
            people.append(person)
    write_emergency(patient, people, now, 'check_in')
    if not people:
        notes.append('No emergency contact given')


def write_advocate(patient, has, person, successor, wants_information, now, source):
    advocate, _ = PatientAdvocate.objects.get_or_create(patient=patient)
    person = person if has == 'yes' else {}
    _set(advocate, {'has_advocate': has, 'name': person.get('name', ''),
                    'relationship': person.get('relationship', ''), 'phone': person.get('phone', ''),
                    'wants_information': bool(wants_information),
                    'successor': json.dumps(successor) if has == 'yes' and successor and successor.get('name')
                    else ''})
    advocate.source, advocate.confirmed_at = source, now
    advocate.save()
    return advocate


def _record_advocate(session, definition, answers, now, notes):
    has = {'Yes': 'yes', 'No': 'no'}.get(answers.get('advocate'), 'unknown')
    facts = _dict(session.kiosk_data).get('facts')
    successor = None
    if answers.get('successor') is True:
        successor = person_answer(answers, facts, 'successor', notes, 'second advocate')
    person = person_answer(answers, facts, 'advocate', notes, 'patient advocate') if has == 'yes' else None
    advocate = write_advocate(session.patient, has, person or {}, successor,
                              answers.get('advocate_info') is True, now, 'check_in')
    if has == 'yes' and advocate.document_id is None:
        notes.append('Patient advocate named: ask for a copy of the document for the chart')


def _end_parents_if_adult(session, now):
    context = _dict(session.kiosk_data).get('context') or {}
    if context.get('minor') is False:
        PatientParent.objects.filter(patient=session.patient, ended_at__isnull=True).update(
            ended_at=now, ended_reason='turned_18')


def _record_sharing(session, definition, answers, now, notes):
    from emr.registration_forms import MAX_PEOPLE
    patient = session.patient
    facts = _dict(session.kiosk_data).get('facts')
    people = []
    for n in range(1, MAX_PEOPLE + 1):
        person = person_answer(answers, facts, 'person%d' % n, notes, 'person we may talk with')
        if person is None or _person_key(person['name']) in [_person_key(p['name']) for p in people]:
            continue
        people.append(dict(person,
                           hears='appointments_billing' if answers.get('person%d_hears' % n, '').startswith('Only')
                           else 'everything',
                           voicemail=answers.get('person%d_voicemail' % n) is True,
                           pickup=answers.get('person%d_pickup' % n) is True))
    parents = list(PatientParent.objects.filter(patient=patient, ended_at__isnull=True).order_by('position', 'id'))
    for n, parent in enumerate(parents[:4], start=1):
        if answers.get('keep_parent_%d' % n) is True:
            people.append({'name': parent.name, 'relationship': 'Parent', 'phone': parent.phone,
                           'hears': 'everything', 'voicemail': False, 'pickup': False})
    replaced = _replace(SharingContact.objects.filter(patient=patient), now, 'Replaced by a newer list')
    if people and answers.get('signature'):
        consent = _consent(session, definition, answers, now, 'sharing_people',
                           expires_days=definition.get('expires_days', SHARING_DAYS))
        for person in people:
            SharingContact.objects.create(patient=patient, consent=consent, expires_at=consent.expires_at,
                                          **person)
    elif replaced:
        notes.append('The patient listed no one: the earlier list of %d ended' % replaced)
    _end_parents_if_adult(session, now)


def _record_minor_family(session, definition, answers, now, notes):
    from emr.registration_forms import MAX_ADULTS, MAX_PARENTS
    patient = session.patient
    signed = bool(answers.get('signature'))
    if not signed:
        return
    _consent(session, definition, answers, now, 'minor_parents')
    PatientParent.objects.filter(patient=patient, ended_at__isnull=True).update(ended_at=now, ended_reason='replaced')
    for n in range(1, MAX_PARENTS + 1):
        name = answers.get('parent%d_name' % n)
        if not name:
            continue
        PatientParent.objects.create(
            patient=patient, position=n, name=name, relationship=answers.get('parent%d_relationship' % n, ''),
            legal=answers.get('parent%d_legal' % n) is True,
            lives_with={'Yes': 'yes', 'Part of the time': 'part', 'No': 'no'}.get(answers.get('parent%d_lives' % n), ''),
            phone=answers.get('parent%d_phone' % n, ''), email=answers.get('parent%d_email' % n, ''),
            carries_insurance=answers.get('parent%d_insurance' % n) is True,
            pays_bills=answers.get('parent%d_bills' % n) is True, court_order=answers.get('court_order') is True,
            source='check_in', confirmed_at=now)
        if answers.get('parent%d_relationship' % n, '').startswith('Step') and answers.get('parent%d_legal' % n):
            notes.append('%s is listed as a step-parent and a legal parent: check for an adoption or court order'
                         % name)
    enqueue(patient, 'parents', {'parents': [answers.get('parent%d_name' % n) for n in range(1, MAX_PARENTS + 1)
                                             if answers.get('parent%d_name' % n)]}, ['parents'])
    if answers.get('wants_adults') is True:
        signer = answers.get('signer_minor')
        if signer not in ('Legal parent', 'Court-appointed guardian'):
            notes.append('Adults list not saved: only a legal parent or court-appointed guardian may sign it '
                         '(signed by: %s)' % (signer or 'unknown'))
            return
        _replace(MinorCareAdult.objects.filter(patient=patient), now, 'Replaced by a newer list')
        adults_consent = _consent(session, definition, answers, now, 'minor_adults', expires_days=ADULTS_DAYS)
        for n in range(1, MAX_ADULTS + 1):
            name = answers.get('adult%d_name' % n)
            if name:
                MinorCareAdult.objects.create(
                    patient=patient, consent=adults_consent, name=name,
                    relationship=answers.get('adult%d_relationship' % n, ''),
                    phone=answers.get('adult%d_phone' % n, ''),
                    may_agree_to=json.dumps(answers.get('adult%d_may' % n) or []),
                    expires_at=adults_consent.expires_at)


def _record_release(session, definition, answers, now, notes):
    if not answers.get('signature') or answers.get('release_terms') != 'I agree':
        notes.append('Records release not signed')
        return
    facts = _dict(session.kiosk_data).get('facts') or {}
    recipient = _dict(session.kiosk_data).get('release_recipient') or {}
    expires = now + datetime.timedelta(days=365)
    if answers.get('release_ends') == 'On a date I choose' and answers.get('release_end_date'):
        chosen = datetime.date.fromisoformat(answers['release_end_date'])
        expires = timezone.make_aware(datetime.datetime.combine(chosen, datetime.time(23, 59)))
    consent = _consent(session, definition, answers, now, 'records_release', expires_at=expires)
    scope = {'My whole record': 'whole', 'Records from certain dates': 'dates',
             'Only certain parts': 'only'}.get(answers.get('release_scope'), 'whole')
    parts = list(answers.get('release_parts') or [])
    if answers.get('release_parts_other'):
        parts.append(answers['release_parts_other'])
    RecordRelease.objects.create(
        patient=session.patient, consent=consent,
        fax_recipient=FaxRecipient.objects.filter(pk=recipient.get('fax_recipient_id')).first()
        if recipient.get('fax_recipient_id') else None,
        recipient_name=(recipient.get('name') or facts.get('recipient_line') or 'Recipient')[:255],
        recipient_detail=(recipient.get('detail') or '')[:300], scope=scope,
        date_from=datetime.date.fromisoformat(answers['release_from']) if answers.get('release_from') else None,
        date_to=datetime.date.fromisoformat(answers['release_to']) if answers.get('release_to') else None,
        parts=json.dumps(parts),
        purpose=(answers.get('release_purpose_other') or answers.get('release_purpose') or '')[:100],
        sensitive=json.dumps(answers.get('release_sensitive') or []), expires_at=expires)


def _record_records_from_others(session, definition, answers, now, notes):
    if answers.get('records_consent') == 'I agree' and answers.get('signature'):
        # Signed once: it ends when the patient cancels it (version 2's
        # wording). No end date.
        _consent(session, definition, answers, now, 'records_from_others',
                 expires_days=definition.get('expires_days'))


# ---------------------------------------------------------------------------
# Staff actions
# ---------------------------------------------------------------------------

REVOCABLE = {'consent': ConsentRecord, 'contact': SharingContact, 'adult': MinorCareAdult,
             'release': RecordRelease}


def revoke(patient, kind, row_id, user, note, now=None):
    """Record a revocation the patient asked for. A revoked consent also
    ends the people, adults or release it carried. Returns the row, or None
    when there is no such row on this chart."""
    now = now or timezone.now()
    model = REVOCABLE.get(kind)
    if model is None:
        return None
    row = model.objects.filter(patient=patient, pk=row_id).first()
    if row is None:
        return None
    if row.revoked_at is None:
        row.revoked_at, row.revoked_by, row.revoke_note = now, user, (note or '')[:300]
        row.save(update_fields=['revoked_at', 'revoked_by', 'revoke_note'])
        if kind == 'consent':
            for related in (SharingContact, MinorCareAdult, RecordRelease):
                related.objects.filter(consent=row, revoked_at__isnull=True).update(
                    revoked_at=now, revoked_by=user, revoke_note='Its consent was revoked')
    _log('registration_revoked', kind=kind, row_id=row.id, actor_id=user.id, patient_id=patient.id)
    return row


# ---------------------------------------------------------------------------
# Staff edits (2026-12-03): a new address or insurance told over the phone or
# at the desk, or a typing mistake corrected against the card photo.
# ---------------------------------------------------------------------------

ADDRESS_KINDS = ('home', 'home2', 'mailing')
COVERAGE_RANKS = ('primary', 'secondary', 'third')


class EditRefused(ValueError):
    def __init__(self, code, field=None):
        super().__init__(code)
        self.code = code
        self.field = field


def _text(body, name, limit, required=False):
    value = ' '.join(str(body.get(name) or '').split())
    if required and not value:
        raise EditRefused('required', name)
    if len(value) > limit:
        raise EditRefused('too_long', name)
    return value


def staff_edit(patient, body, user, now=None):
    """Write an address or an insurance a staff member entered: source
    'staff', confirmed now, queued for OpenEMR like a patient's change.
    Returns the names of the fields that changed (empty when nothing did).
    Raises EditRefused naming the field."""
    from emr import check_in_forms as forms
    now = now or timezone.now()
    if not isinstance(body, dict):
        raise EditRefused('invalid_json')
    kind = body.get('type')
    if kind == 'address':
        where = body.get('kind') or 'home'
        if where not in ADDRESS_KINDS:
            raise EditRefused('bad_value', 'kind')
        row = PatientAddress.objects.filter(patient=patient, kind=where).first() or \
            PatientAddress(patient=patient, kind=where)
        if body.get('remove') is True:
            if where == 'home':
                raise EditRefused('bad_value', 'remove')
            if row.pk is None or not row.line1:
                return []                           # nothing on file to remove
            values = {name: '' for name in ADDRESS_FIELDS}
        else:
            state = _text(body, 'state', 2, required=True).upper()
            if state not in forms.US_STATES:
                raise EditRefused('bad_value', 'state')
            zip_code = forms.normalize_zip(body.get('zip'))
            if zip_code is None:
                raise EditRefused('bad_value', 'zip')
            values = {'line1': _text(body, 'line1', 200, required=True), 'line2': _text(body, 'line2', 200),
                      'city': _text(body, 'city', 100, required=True), 'state': state, 'zip_code': zip_code}
        changed = _set(row, values)
        row.source, row.confirmed_at, row.updated_at, row.updated_by = 'staff', now, now, user
        row.save()
        if changed:
            enqueue(patient, 'address', _values(row, ADDRESS_FIELDS) | {'kind': where}, changed)
    elif kind == 'coverage' and body.get('kind'):
        changed = _staff_card(patient, body, user, now)
    elif kind == 'pharmacy':
        # {type: 'pharmacy', kind: local|mail, npi? | name?, remove?}: a store
        # from the area list by NPI, or a name typed in.
        which = body.get('kind') or 'local'
        if which not in PHARMACY_KINDS:
            raise EditRefused('bad_value', 'kind')
        if body.get('remove') is True:
            changed = _end_pharmacy(patient, which, now, 'staff', user)
        elif which == 'local' and body.get('npi'):
            store = pharmacies.find(str(body.get('npi')))
            if store is None:
                raise EditRefused('bad_value', 'npi')
            changed = write_pharmacy(patient, 'local', _store_values(store), now, 'staff', user)
        else:
            values = {'name': _text(body, 'name', 200, required=True)}
            if which == 'local':
                values.update(address=_text(body, 'address', 200), city=_text(body, 'city', 100),
                              phone=_text(body, 'phone', 20))
            changed = write_pharmacy(patient, which, values, now, 'staff', user)
    elif kind == 'emergency':
        raw = body.get('contacts')
        if not isinstance(raw, list) or len(raw) > MAX_EMERGENCY:
            raise EditRefused('bad_value', 'contacts')
        people = []
        for item in raw:
            if not isinstance(item, dict):
                raise EditRefused('bad_value', 'contacts')
            phone = forms.normalize_phone(item.get('phone')) if item.get('phone') else ''
            if phone is None:
                raise EditRefused('bad_value', 'phone')
            people.append({'name': _text(item, 'name', 200, required=True),
                           'relationship': _text(item, 'relationship', 40), 'phone': phone})
        changed = ['contacts'] if write_emergency(patient, people, now, 'staff') else []
    elif kind == 'advocate':
        has = body.get('has_advocate')
        if has not in ADVOCATE:
            raise EditRefused('bad_value', 'has_advocate')

        def person(raw, required):
            raw = raw if isinstance(raw, dict) else {}
            phone = forms.normalize_phone(raw.get('phone')) if raw.get('phone') else ''
            if phone is None:
                raise EditRefused('bad_value', 'phone')
            return {'name': _text(raw, 'name', 200, required=required),
                    'relationship': _text(raw, 'relationship', 40), 'phone': phone}
        before = _advocate_json(PatientAdvocate.objects.filter(patient=patient).first())
        named = person(body, has == 'yes')
        successor = person(body.get('successor'), False) if body.get('successor') else None
        row = write_advocate(patient, has, named, successor, body.get('wants_information') is True, now, 'staff')
        after = _advocate_json(row)
        changed = [k for k in after if k != 'confirmed_at' and (before or {}).get(k) != after[k]]
    elif kind == 'contact':
        row, _ = ContactPreference.objects.get_or_create(patient=patient)
        values = {}
        for name in ('detailed_voicemail', 'texts', 'email_ok'):
            if name in body:
                if not isinstance(body[name], bool):
                    raise EditRefused('bad_value', name)
                values[name] = body[name]
        changed = [name for name, value in values.items() if getattr(row, name) != value]
        for name in changed:
            setattr(row, name, values[name])
        row.source, row.confirmed_at = 'staff', now
        row.save()
        if changed:
            enqueue(patient, 'contact', {n: getattr(row, n) for n in ('detailed_voicemail', 'texts', 'email_ok')},
                    changed)
    elif kind == 'coverage':
        rank = body.get('rank') or 'primary'
        if rank not in COVERAGE_RANKS:
            raise EditRefused('bad_value', 'rank')
        row = PatientCoverage.objects.filter(patient=patient, rank=rank).first() or \
            PatientCoverage(patient=patient, rank=rank)
        if body.get('active') is False:
            if row.pk is None:
                raise EditRefused('bad_value', 'active')
            changed = ['active'] if row.active else []
            row.active = False
        else:
            member = _text(body, 'member_id', 60, required=True)
            if body.get('is_medicare') is True:
                member = re.sub(r'[\s-]', '', member).upper()
                if not forms.mbi_ok(member):
                    raise EditRefused('bad_value', 'member_id')
            plan = _text(body, 'plan', 200, required=True)
            dob = None
            if body.get('subscriber_dob'):
                try:
                    dob = datetime.date.fromisoformat(str(body['subscriber_dob']))
                except ValueError:
                    raise EditRefused('bad_value', 'subscriber_dob')
            changed = _set(row, {'active': True, 'plan': plan, 'payer': _text(body, 'payer', 200) or plan,
                                 'member_id': member, 'group_number': _text(body, 'group_number', 60),
                                 'subscriber_name': _text(body, 'subscriber_name', 200),
                                 'subscriber_relationship': _text(body, 'subscriber_relationship', 40)})
            if row.subscriber_dob != dob:
                row.subscriber_dob = dob
                changed.append('subscriber_dob')
        row.source, row.confirmed_at, row.updated_at, row.updated_by = 'staff', now, now, user
        row.save()
        if changed:
            enqueue(patient, 'coverage', _values(row, COVERAGE_FIELDS) | {'rank': rank, 'active': row.active},
                    changed)
    else:
        raise EditRefused('bad_value', 'type')
    _log('registration_staff_edit', patient_id=patient.id, actor_id=user.id, type=kind, fields=changed)
    return changed


def _staff_card(patient, body, user, now):
    """One card, by kind: {kind, plan?, member_id, group_number?,
    subscriber_*?, rx_bin?, rx_pcn?, rx_group?} writes it; {active: false}
    marks it as no longer held; {id} of a card from before kinds were
    recorded turns that row into this kind."""
    from emr import check_in_forms as forms
    card = body.get('kind')
    if card not in CARD_KINDS:
        raise EditRefused('bad_value', 'kind')
    row = PatientCoverage.objects.filter(patient=patient, kind=card).first()
    if row is None and body.get('id') is not None:
        row = PatientCoverage.objects.filter(patient=patient, pk=body.get('id'), kind='').first()
        if row is None:
            raise EditRefused('bad_value', 'id')
        row.kind = card
    if body.get('active') is False:
        if row is None or row.pk is None:
            raise EditRefused('bad_value', 'active')
        changed = ['active'] if row.active else []
        row.active = False
    else:
        if row is None:
            row = PatientCoverage(patient=patient, kind=card, rank='~s%s' % card[:6])
        member = _text(body, 'member_id', 60, required=True)
        if card == 'medicare':
            member = re.sub(r'[\s-]', '', member).upper()
            if not forms.mbi_ok(member):
                raise EditRefused('bad_value', 'member_id')
        plan = 'Medicare' if card == 'medicare' else _text(body, 'plan', 200, required=True)
        dob = None
        if body.get('subscriber_dob'):
            try:
                dob = datetime.date.fromisoformat(str(body['subscriber_dob']))
            except ValueError:
                raise EditRefused('bad_value', 'subscriber_dob')
        changed = _set(row, {'active': True, 'plan': plan, 'payer': _text(body, 'payer', 200) or plan,
                             'member_id': member, 'group_number': _text(body, 'group_number', 60),
                             'subscriber_name': _text(body, 'subscriber_name', 200),
                             'subscriber_relationship': _text(body, 'subscriber_relationship', 40),
                             'rx_bin': _text(body, 'rx_bin', 20), 'rx_pcn': _text(body, 'rx_pcn', 20),
                             'rx_group': _text(body, 'rx_group', 40)})
        if row.subscriber_dob != dob:
            row.subscriber_dob = dob
            changed.append('subscriber_dob')
    row.source, row.confirmed_at, row.updated_at, row.updated_by = 'staff', now, now, user
    row.save()
    if rerank(patient):
        changed = changed or ['rank']
    row.refresh_from_db(fields=['rank'])
    if changed and row.rank in BILLED_RANKS:
        enqueue(patient, 'coverage', _values(row, COVERAGE_FIELDS) | {'rank': row.rank, 'active': row.active},
                changed)
    return changed


PAPER_KINDS = ('registration', 'sharing_people', 'records_release', 'minor_parents', 'minor_adults',
               'records_from_others')


def record_paper(patient, kind, document, signer_name, signer_relationship, user, now=None):
    """A form signed on paper and scanned: it counts as on file."""
    from emr import check_in_forms as forms
    now = now or timezone.now()
    form_key = {'sharing_people': 'sharing', 'records_release': 'release', 'minor_parents': 'minor_family',
                'minor_adults': 'minor_family'}.get(kind, kind)
    definition = forms.FORMS.get(form_key) or {}
    expires = {'sharing_people': SHARING_DAYS, 'records_release': 365,
               'minor_adults': ADULTS_DAYS}.get(kind)
    label_document(document)
    consent = ConsentRecord.objects.create(
        patient=patient, kind=kind, form_key=form_key, form_version=definition.get('version', 1), paper=True,
        signer_name=(signer_name or '')[:200], signer_relationship=(signer_relationship or '')[:40],
        document=document, signed_at=now, expires_at=now + datetime.timedelta(days=expires) if expires else None,
        recorded_by=user)
    _log('registration_paper', kind=kind, consent_id=consent.id, actor_id=user.id, patient_id=patient.id)
    return consent


def changes_since(patient_ids, since):
    """Addresses and insurance patients or staff confirmed or changed since
    `since`, newest first, for whoever updates Practice Fusion. Tracks
    nothing; it is a list."""
    rows = []
    addresses = PatientAddress.objects.filter(source__in=('check_in', 'staff'), confirmed_at__gte=since)
    coverages = PatientCoverage.objects.filter(source__in=('check_in', 'staff'), confirmed_at__gte=since)
    if patient_ids is not None:
        addresses = addresses.filter(patient_id__in=patient_ids)
        coverages = coverages.filter(patient_id__in=patient_ids)
    for a in addresses.select_related('patient'):
        rows.append(dict(_address_json(a), type='address', patient_id=a.patient_id, patient_name=_display(a.patient)))
    for c in coverages.select_related('patient'):
        rows.append(dict(_coverage_json(c), type='coverage', patient_id=c.patient_id, patient_name=_display(c.patient)))
    rows.sort(key=lambda r: r['confirmed_at'] or '', reverse=True)
    return rows


# ---------------------------------------------------------------------------
# OpenEMR: the import, conflicts, and the outbox (phase 5)
# ---------------------------------------------------------------------------

def _clean_snapshot_address(raw):
    if not isinstance(raw, dict):
        return None
    out = {'line1': str(raw.get('line1') or '').strip()[:200], 'line2': str(raw.get('line2') or '').strip()[:200],
           'city': str(raw.get('city') or '').strip()[:100], 'state': str(raw.get('state') or '').strip()[:2].upper(),
           'zip_code': str(raw.get('zip') or raw.get('zip_code') or '').strip()[:10]}
    return out if out['line1'] else None


def _clean_snapshot_coverage(raw):
    if not isinstance(raw, dict) or raw.get('rank') not in ('primary', 'secondary', 'third'):
        return None
    out = {n: str(raw.get(n) or '').strip()[:200 if n in ('payer', 'plan', 'subscriber_name') else 60]
           for n in COVERAGE_FIELDS}
    out['subscriber_relationship'] = out['subscriber_relationship'][:40]
    out['rank'] = raw['rank']
    return out if (out['plan'] or out['payer'] or out['member_id']) else None


def apply_openemr_snapshot(patient, snapshot, user=None, now=None):
    """Bring OpenEMR's address and coverage in, by the fingerprint rule.
    Returns counts: created, updated, kept, conflicts."""
    now = now or timezone.now()
    counts = {'created': 0, 'updated': 0, 'kept': 0, 'conflicts': 0}
    items = []
    address = _clean_snapshot_address((snapshot or {}).get('address'))
    if address:
        items.append((PatientAddress, {'patient': patient, 'kind': 'home'}, address, ADDRESS_FIELDS,
                      {'address_kind': 'home'}))
    for raw in (snapshot or {}).get('coverages') or []:
        coverage = _clean_snapshot_coverage(raw)
        if coverage:
            rank = coverage.pop('rank')
            items.append((PatientCoverage, {'patient': patient, 'rank': rank}, coverage, COVERAGE_FIELDS,
                          {'rank': rank}))
    for model, lookup, values, names, where in items:
        new_fp = fingerprint(values, names)
        row = model.objects.filter(**lookup).first()
        if row is None:
            model.objects.create(**lookup, **values, source='openemr', openemr_fingerprint=new_fp,
                                 updated_at=now, updated_by=user)
            counts['created'] += 1
            continue
        current_fp = fingerprint(_values(row, names), names)
        if row.source == 'openemr' or not row.confirmed_at:
            if current_fp != new_fp or row.openemr_fingerprint != new_fp:
                _set(row, values)
                row.source, row.openemr_fingerprint, row.updated_at, row.updated_by = 'openemr', new_fp, now, user
                row.save()
                counts['updated'] += 1
            else:
                counts['kept'] += 1
        elif row.openemr_fingerprint == new_fp:
            counts['kept'] += 1                     # OpenEMR unchanged: the patient's value stands
        elif current_fp == new_fp:
            row.openemr_fingerprint = new_fp        # both say the same thing now
            row.save(update_fields=['openemr_fingerprint'])
            counts['kept'] += 1
        elif not row.openemr_fingerprint:
            # Confirmed before OpenEMR was ever read for it (the patient typed
            # it on the iPad, or staff entered it). Nothing says OpenEMR is
            # newer, and until go-live it holds the 11-18 Practice Fusion copy:
            # keep the confirmation, and OpenEMR's value becomes the baseline,
            # so a later change there is still noticed and the chart can say
            # OpenEMR still has the old one.
            row.openemr_fingerprint = new_fp
            row.save(update_fields=['openemr_fingerprint'])
            counts['kept'] += 1
        elif current_fp == row.openemr_fingerprint:
            _set(row, values)                       # only OpenEMR changed: it is newer
            row.source, row.openemr_fingerprint, row.updated_at, row.updated_by = 'openemr', new_fp, now, user
            row.confirmed_at = None
            row.save()
            counts['updated'] += 1
        else:
            kind = 'address' if model is PatientAddress else 'coverage'
            payload = dict(where, openemr=values, small_brain=_values(row, names), openemr_fingerprint=new_fp)
            open_conflict = OpenEMRSyncItem.objects.filter(patient=patient, kind=kind, status='conflict')
            if not any(_dict(x.payload).get('openemr_fingerprint') == new_fp and
                       all(_dict(x.payload).get(k) == v for k, v in where.items()) for x in open_conflict):
                OpenEMRSyncItem.objects.create(patient=patient, kind=kind, status='conflict',
                                               payload=json.dumps(payload), fields=json.dumps(list(names)))
            counts['conflicts'] += 1
    _log('registration_openemr_import', patient_id=patient.id, **counts)
    return counts


def resolve_conflict(patient, item_id, keep, user, now=None):
    """Staff pick a side of a conflict: 'small_brain' keeps the chart's value
    (and queues it for OpenEMR); 'openemr' takes OpenEMR's."""
    now = now or timezone.now()
    item = OpenEMRSyncItem.objects.filter(patient=patient, pk=item_id, status='conflict').first()
    if item is None or keep not in ('small_brain', 'openemr'):
        return None
    payload = _dict(item.payload)
    if item.kind == 'address':
        row = PatientAddress.objects.filter(patient=patient, kind=payload.get('address_kind', 'home')).first()
        names = ADDRESS_FIELDS
    else:
        row = PatientCoverage.objects.filter(patient=patient, rank=payload.get('rank', 'primary')).first()
        names = COVERAGE_FIELDS
    if row is not None:
        if keep == 'openemr':
            _set(row, payload.get('openemr') or {})
            row.source, row.confirmed_at = 'openemr', None
        row.openemr_fingerprint = payload.get('openemr_fingerprint', row.openemr_fingerprint)
        row.updated_at, row.updated_by = now, user
        row.save()
        if keep == 'small_brain':
            where = {'rank': payload['rank']} if 'rank' in payload else {'kind': payload.get('address_kind', 'home')}
            enqueue(patient, item.kind, _values(row, names) | where, list(names))
    item.status = 'sent' if keep == 'openemr' else 'refused'
    item.last_error = 'resolved: kept %s' % keep
    item.sent_at = now
    item.save(update_fields=['status', 'last_error', 'sent_at'])
    _log('registration_conflict_resolved', item_id=item.id, keep=keep, actor_id=user.id)
    return item


def forget_openemr(patient, user=None, now=None):
    """The chart's OpenEMR link was removed, or replaced by another chart
    (2026-12-04): what came from the old OpenEMR chart goes with it.

      * Values brought in and never confirmed are deleted. A link can be
        wrong, and those may be another person's address and insurance; the
        iPad must never offer them to this patient.
      * Baselines on what the patient or staff confirmed are cleared, so the
        next chart's first import keeps the confirmed value and starts a new
        baseline instead of opening a conflict against the old chart.
      * Open conflicts are dropped: their OpenEMR side came from the old
        chart.

    An insurance card photo is a chart document and stays on the chart.
    Returns counts; the log names counts, never values."""
    now = now or timezone.now()
    imported = Q(source='openemr', confirmed_at__isnull=True)
    counts = {
        'addresses_removed': PatientAddress.objects.filter(imported, patient=patient).delete()[0],
        'coverages_removed': PatientCoverage.objects.filter(imported, patient=patient).delete()[0],
        'baselines_cleared': 0,
    }
    for model in (PatientAddress, PatientCoverage):
        counts['baselines_cleared'] += (model.objects.filter(patient=patient).exclude(openemr_fingerprint='')
                                        .update(openemr_fingerprint=''))
    counts['conflicts_dropped'] = OpenEMRSyncItem.objects.filter(patient=patient, status='conflict').update(
        status='refused', last_error='dropped: the OpenEMR link was removed', sent_at=now)
    _log('registration_openemr_forgotten', patient_id=patient.id, actor_id=getattr(user, 'id', None), **counts)
    return counts


def enqueue(patient, kind, payload, fields):
    """Queue a Small Brain change for OpenEMR. Nothing while sync is off or
    the chart has no OpenEMR link (a person picks that link; never a name
    match). The log names fields, never values."""
    if not fields or not sync_enabled():
        return None
    if not OpenEMRPatientLink.objects.filter(patient=patient).exists():
        return None
    item = OpenEMRSyncItem.objects.create(patient=patient, kind=kind, payload=json.dumps(payload, default=str),
                                          fields=json.dumps(list(fields)))
    _log('registration_openemr_queued', patient_id=patient.id, kind=kind, fields=list(fields))
    return item


# ---------------------------------------------------------------------------
# The paper fallback
# ---------------------------------------------------------------------------

_PAPER_SKIPPED = ('coverage_same', 'address_same', 'who_brought', 'who_brought_name', 'card_with_you',
                  'id_kind', 'pharmacy_card')


def blank_pdf(definition):
    """A registration form as a blank PDF to print, the practice's details
    filled in. Every question is printed (a paper form can't hide one), the
    "add another?" questions become numbered slots, photographs become a
    line for staff, and the signature gets a line and a date."""
    from emr import check_in_forms as forms
    facts = practice_facts()
    facts['first_name'] = 'the patient'
    facts['one_year_from_today'] = 'one year from the date signed'
    facts['recipient_line'] = '______________________________'
    definition = forms.personalize(definition, facts)
    doc = simple_pdf.Document()
    doc.text(definition['title'], size=18, bold=True, gap_after=4)
    doc.text('Patient name: ______________________________   Date of birth: ____/____/________', size=10,
             gap_after=10)
    if definition.get('intro'):
        doc.text(definition['intro'], size=10, gap_after=10)
    for page in definition['pages']:
        if page.get('show_if', {}).get('key') == 'ctx.turned_18':
            continue
        doc.text(page.get('title') or '', size=13, bold=True, gap_after=4)
        if page.get('intro'):
            for part in page['intro'].split('\n'):
                if part.strip():
                    doc.text(part, size=9, gap_after=3)
        for field in page['fields']:
            key, kind = field['key'], field['type']
            if key in _PAPER_SKIPPED or key.startswith(('add_person', 'add_parent', 'add_adult', 'copy')):
                continue
            if key.startswith('card_') and key.endswith('_on_file'):     # the iPad's "picture due" question
                continue
            label = field.get('label') or ''
            if kind == 'card_photo':
                doc.text('%s: staff will copy it.' % label, size=10, gap_after=6)
                continue
            if kind == 'consent':
                doc.text(label, size=11, bold=True, gap_after=2)
                for block in (field.get('summary'), field.get('document_text') if field.get('print_text', True)
                              else 'The full notice is given to you on its own.'):
                    for part in (block or '').split('\n'):
                        if part.strip():
                            doc.text(part, size=9, gap_after=2, indent=12)
                for option in field.get('options') or forms.CONSENT_OPTIONS:
                    doc.text('[   ] %s' % option, size=10, gap_after=2, indent=12)
                doc.space(6)
                continue
            if kind == 'signature':
                doc.space(10)
                doc.text('Signature: ________________________________________   Date: ____/____/________',
                         size=11, gap_after=8)
                continue
            doc.text(label, size=10, bold=True, gap_after=2)
            if kind in ('choice', 'multichoice') and field.get('options'):
                doc.text('    '.join('[   ] %s' % o for o in field['options']), size=9, gap_after=6,
                         indent=12)
            elif kind in ('yesno',):
                doc.text('[   ] Yes    [   ] No', size=9, gap_after=6, indent=12)
            elif kind == 'agree':
                doc.text('[   ] Yes', size=9, gap_after=6, indent=12)
            elif kind == 'date':
                doc.text('____/____/________', size=10, gap_after=6, indent=12)
            else:
                doc.text('______________________________________________', size=10, gap_after=6, indent=12)
        doc.space(8)
    doc.text('%s · %s v%s' % (facts.get('practice_name') or '', definition['key'], definition['version']),
             size=7, gap_after=0)
    return doc.render()
