"""Requests for outside study reports by fax (2026-12-03; SBR1
PLAN_OUTSIDE_STUDY_REPORTS_2026-12.md, build step 1).

A screening test the chart knows about but holds no report for (the
patient's word on the check-in iPad, staff's "done elsewhere", the old colon
module's record) can be confirmed only by the facility that did it, and most
facilities send a report only when asked. This module asks: a one-page
request drawn here, faxed through the clinic's RingCentral number, tracked
until a report is linked on the chart.

Owner decisions (2026-12-03), each load-bearing:
  * **Requests go out with or without a signed consent.** HIPAA lets a
    facility send records to a treating physician (45 CFR 164.506(c)); the
    request says so. The release consent (build step 4) will ride along when
    there is one (`basis` 'consent').
  * **Only for a test we believe was done** (`needs_report`): never "anything
    for this patient?" to a list of hospitals. 1,934 screenings were overdue
    at launch; asking about each would bring back a pile of "no records" faxes
    and break the screening plan's decision 24 (no automatic work on the
    launch backlog).
  * **Records desks have their own fax numbers.** `FaxRecipient.records_recipient`
    says where a place's records requests go. The nightly job sends only where
    that is known (`lookup` returns `automatic`), and only to a number that
    has had a delivered fax. A person can send anywhere in the directory.
  * **Nothing settles a screening by itself.** A request is closed by a report
    being linked on the chart (`answered`), by a person ("no record"), or by
    30 days of silence, which makes a todo asking someone to call.

Load-bearing details:
  * The request row is written before RingCentral is asked, and a manual
    request carries the app's `client_uuid`, so a retry never faxes twice.
  * Each fax is an ordinary `FaxTransmission` (`views._settle_fax` settles
    it, counts deliveries on the directory entry, and calls
    `transmission_settled`). The PDF as sent is kept (`file_path`), the record
    of what left the practice.
  * Off unless `RECORDS_REQUESTS_ENABLED` (and the screening module) is on.
"""
import datetime
import json
import logging
import re
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import screening as rules
from . import screening_orders, simple_pdf
from .screening_todos import _civil_dob

LOGGER = logging.getLogger('smallbrain.records_requests')

DEFAULT_MAX = 20                 # automatic requests per night (the plan's proposed cap)
RESEND_AFTER_DAYS = 14           # one resend when no report has come
RETRY_DAYS = 7                   # the job tries again a request of its own that never reached RingCentral
NO_ANSWER_AFTER_DAYS = 30        # then a todo asks a person to call
REPORT_SLACK_DAYS = 30           # a chart document this long before the test can still be its report
NEEDS_REPORT_SOURCES = ('patient', 'staff', 'legacy')
SOURCE_ORDER = {'patient': 0, 'staff': 1, 'legacy': 2}
WITH_PATHOLOGY = (rules.COLON, rules.CERVIX)
FIT_AND_WELL = '102499006'


def enabled():
    """`RECORDS_REQUESTS_ENABLED`, and the screening module itself."""
    return bool(getattr(settings, 'RECORDS_REQUESTS_ENABLED', False)) and rules.enabled()


def _log(event, **fields):
    LOGGER.info(json.dumps(dict(event=event, serviceContext={'service': 'smallbrain-api'}, **fields)))


class RequestError(Exception):
    """A request that could not be sent. `code` is the route's error."""

    def __init__(self, code, detail='', busy=False):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.busy = busy


# ---------------------------------------------------------------------------
# Which test needs a report, and where to ask
# ---------------------------------------------------------------------------

def needs_report(event):
    """A test the chart counts but holds no report for."""
    return event is not None and not event.document_id and event.source in NEEDS_REPORT_SOURCES


def possible_report(patient_id, screening, event):
    """A chart document that looks like this test's report (its name names
    the screening, filed no earlier than a month before the test) and is not
    yet any test's report. The job asks for nothing when there is one: a
    person links it instead."""
    from .models import Document, ScreeningEvent

    if event is None:
        return None
    since = datetime.datetime.combine(event.performed_on - datetime.timedelta(days=REPORT_SLACK_DAYS),
                                      datetime.time.min, tzinfo=datetime.timezone.utc)
    linked = set(ScreeningEvent.objects.filter(patient_id=patient_id, document__isnull=False)
                 .values_list('document_id', flat=True))
    for doc in (Document.objects.filter(patient_id=patient_id, created_on__gte=since)
                .order_by('-created_on', '-id').only('id', 'document_name', 'created_on')[:500]):
        if doc.id not in linked and screening_orders.screening_for(doc.document_name) == screening:
            return doc
    return None


@dataclass(frozen=True)
class Suggestion:
    recipient: object          # FaxRecipient
    automatic: bool            # the nightly job may send here
    why: str                   # in the app's words


def _last_ten(number):
    digits = re.sub(r'\D', '', number or '')
    return digits[-10:] if len(digits) >= 10 else ''


def _entry_for_number(number):
    from .models import FaxRecipient

    ten = _last_ten(number)
    if not ten:
        return None
    return FaxRecipient.objects.filter(is_active=True, fax_number__endswith=ten).order_by('id').first()


def _records_desk(entry):
    desk = entry.records_recipient if entry.records_recipient_id else None
    return desk if desk is not None and desk.is_active else None


def place_entries():
    """{place name, lower-cased: FaxRecipient id} from
    CHECK_IN_PLACE_RECIPIENTS ("Corewell Health:12;Trinity Health:40").
    Entries that don't read are ignored."""
    found = {}
    for part in str(getattr(settings, 'CHECK_IN_PLACE_RECIPIENTS', '') or '').split(';'):
        name, _, number = part.rpartition(':')
        name = ' '.join(name.split()).lower()
        if name and number.strip().isdigit():
            found[name] = int(number.strip())
    return found


def _entry_for_place(place):
    from .models import FaxRecipient

    entry_id = place_entries().get(' '.join((place or '').split()).lower())
    if entry_id is None:
        return None
    return FaxRecipient.objects.filter(pk=entry_id, is_active=True).first()


def lookup(patient_id, screening, event=None):
    """-> where to ask for this screening's report, or None.

    0. Where the patient said `event` was done (`reported_place`), when that
       place is a fax directory entry (CHECK_IN_PLACE_RECIPIENTS): its records
       desk if one is set. A place that is no entry ("Somewhere else", a
       typed name) is never sent to by itself: whatever 1 and 2 find is only
       a suggestion a person confirms, with the patient's words beside it.
    1. The place whose fax brought the last report for this screening (its
       records desk if one is set): it sends reports, so it takes requests.
    2. The place the last order for it was faxed to from Small Brain: its
       records desk if one is set (automatic); otherwise the place itself, as
       a suggestion a person confirms.
    """
    place = (getattr(event, 'reported_place', '') or '').strip() if event is not None else ''
    if place:
        entry = _entry_for_place(place)
        if entry is not None:
            return Suggestion(_records_desk(entry) or entry, True, 'the patient said %s' % place)
        found = _lookup_history(patient_id, screening)
        if found is None:
            return None
        return Suggestion(found.recipient, False, '%s; the patient said %s' % (found.why, place))
    return _lookup_history(patient_id, screening)


def _lookup_history(patient_id, screening):
    from .models import FaxTransmission, InboundFax, ScreeningEvent, ToDo

    reports = (ScreeningEvent.objects.filter(patient_id=patient_id, screening=screening, document__isnull=False)
               .order_by('-performed_on', '-id').values_list('document_id', flat=True)[:5])
    for document_id in reports:
        inbound = InboundFax.objects.filter(document_id=document_id).first()
        entry = _entry_for_number(inbound.from_number) if inbound is not None else None
        if entry is not None:
            return Suggestion(_records_desk(entry) or entry, True, 'sent the last report')

    rows = (FaxTransmission.objects.filter(patient_id=patient_id, recipient__isnull=False)
            .exclude(todo_ids='[]').select_related('recipient').order_by('-created_on')[:25])
    for row in rows:
        try:
            ids = [i for i in json.loads(row.todo_ids or '[]') if isinstance(i, int)]
        except ValueError:
            continue
        titles = ToDo.objects.filter(id__in=ids, patient_id=patient_id).values_list('todo', flat=True)
        if not any(screening_orders.screening_for(t) == screening for t in titles):
            continue
        entry = row.recipient
        if not entry.is_active:
            continue
        desk = _records_desk(entry)
        if desk is not None:
            return Suggestion(desk, True, 'records desk of the place the last order went')
        return Suggestion(entry, False, 'the last order went here')
    return None


def may_send_automatically(suggestion):
    return (suggestion is not None and suggestion.automatic and suggestion.recipient.is_active
            and suggestion.recipient.delivered_count > 0)


def physician_for(patient_id):
    """The patient's physician (the first active `PatientController`), whose
    name and practice the request carries."""
    from .models import PatientController

    link = (PatientController.objects.filter(patient_id=patient_id, physician__is_active=True)
            .select_related('physician').order_by('physician_id').first())
    return link.physician if link is not None else None


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

def reply_fax():
    """The practice's one fax number, ten digits, or '' when not set. It is
    `PRACTICE_INFO`'s `practice_fax`, the number the registration forms print,
    so the two can never disagree (2026-12-04)."""
    from .registration import practice_facts
    return _last_ten(practice_facts().get('practice_fax', ''))


def _display(number):
    """(231) 538-8295, as the letter prints a number."""
    ten = _last_ten(number)
    return '(%s) %s-%s' % (ten[:3], ten[3:6], ten[6:]) if ten else (number or '')


def _listed(number):
    """231-538-8295, as the app shows a directory number."""
    ten = _last_ten(number)
    return '%s-%s-%s' % (ten[:3], ten[3:6], ten[6:]) if ten else (number or '')


def _date_words(day):
    return '%d/%d/%d' % (day.month, day.day, day.year)


def _long_date(day):
    return '%s %d, %d' % (day.strftime('%B'), day.day, day.year)


def _name(user):
    if user is None:
        return ''
    return user.get_full_name() or user.username


def test_words(screening, test_type):
    """"mammogram", "colonoscopy", or the screening's name and "test" when the
    test was not stated."""
    if test_type:
        return rules.TEST_NAMES.get(test_type, test_type)
    return '%s test' % rules.RULES[screening].title.lower()


def when_words(performed_on, reported_range, entered_on=None):
    if reported_range:
        said = ' (said on %s)' % _date_words(entered_on) if entered_on else ''
        return 'which the patient reports was done %s%s' % (reported_range, said)
    if performed_on:
        return 'done on or about %s' % _date_words(performed_on)
    return 'done recently'


RELEASE_KIND = 'records_from_others'


def current_release(patient):
    """The patient's signed "Get my records from my other doctors" form that
    is still in force (not revoked, not expired), or None. A revoked or
    expired one is never sent."""
    from .registration import latest_consent
    return latest_consent(patient, RELEASE_KIND)


def release_pdf(release):
    """The signed release as filed on the chart (PDF bytes), or None when it
    has no document or the file can't be read; the request then goes
    without it."""
    document = getattr(release, 'document', None) if release is not None else None
    if document is None or not document.document or not document.document.name:
        return None
    try:
        with default_storage.open(document.document.name, 'rb') as handle:
            data = handle.read()
    except Exception:
        LOGGER.exception('records release unreadable (non-fatal: the request goes without it)')
        return None
    return data if data.startswith(b'%PDF') else None


def release_json(release):
    if release is None:
        return None
    return {'id': release.id, 'signed_at': _iso(release.signed_at), 'expires_at': _iso(release.expires_at),
            'signer_name': release.signer_name, 'document_id': release.document_id, 'paper': release.paper}


def request_pdf(req, *, patient, physician, today, entered_on=None, release=None):
    """The request page as PDF bytes. The answer goes to the practice's one
    fax number (`PRACTICE_INFO`'s `practice_fax`), whatever a physician's own profile
    says. Raises RequestError('no_reply_fax') when it is not set."""
    from .models import UserProfile

    profile = UserProfile.objects.filter(user=physician).first()
    reply = reply_fax()
    if not reply:
        raise RequestError('no_reply_fax', 'The server has no practice fax number (PRACTICE_INFO practice_fax).')
    doctor = _name(physician)
    if profile and profile.credentials:
        doctor = '%s, %s' % (doctor, profile.credentials)
    patient_profile = UserProfile.objects.filter(user=patient).first()
    dob = _civil_dob(patient_profile.date_of_birth) if patient_profile else None

    doc = simple_pdf.Document()
    doc.text((profile.practice_name if profile else '') or doctor, size=14, bold=True, gap_after=2)
    if profile and profile.practice_street_address:
        doc.text(profile.practice_street_address, size=10, gap_after=1)
    if profile and (profile.practice_city or profile.practice_state or profile.practice_zip):
        doc.text(('%s, %s %s' % (profile.practice_city, profile.practice_state, profile.practice_zip)).strip(' ,'),
                 size=10, gap_after=1)
    phone = _display(profile.practice_phone) if profile and profile.practice_phone else ''
    doc.text(('Phone %s · ' % phone if phone else '') + 'Fax %s' % _display(reply), size=10)
    doc.space(18)
    doc.text('Request for records', size=16, bold=True, gap_after=6)
    doc.text(_long_date(today), size=11, gap_after=10)
    doc.text('To: %s' % req.recipient_name, bold=True, gap_after=2)
    doc.text('Fax: %s' % _display(req.fax_number), gap_after=2)
    doc.text('From: %s' % doctor, gap_after=10)
    doc.text('Patient: %s' % (_name(patient) or 'patient'), bold=True, gap_after=2)
    doc.text('Date of birth: %s' % (_date_words(dob) if dob else 'not on file'), gap_after=12)
    pathology = ', with any pathology' if req.screening in WITH_PATHOLOGY else ''
    doc.text("Please fax us the report of this patient's %s, %s%s." % (
        test_words(req.screening, req.test_type),
        when_words(req.performed_on, req.reported_range, entered_on), pathology), gap_after=6)
    doc.text('Fax it to %s, attention %s.' % (_display(reply), doctor), gap_after=12)
    if release is not None:
        until = (' It is valid until %s.' % _long_date(timezone.localtime(release.expires_at).date())
                 if release.expires_at else '')
        doc.text("The patient's signed authorization for us to receive these records follows this page "
                 "(signed %s).%s" % (_long_date(timezone.localtime(release.signed_at).date()), until),
                 size=10, bold=True, gap_after=6)
    doc.text("We are this patient's primary care physician and ask for these records for the patient's "
             "care. HIPAA permits a health care provider to share them for treatment without the "
             "patient's authorization (45 CFR 164.506(c)).", size=10, gap_after=6)
    doc.text('If you have no record of this test, a note saying so lets us stop asking.', size=10)
    doc.space(24)
    doc.text('This fax holds confidential health information meant only for the recipient named above. '
             'If you received it in error, please let us know at the number above and destroy it.',
             size=8)
    return doc.render()


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

def new_request(patient_id, screening, event, recipient, *, requested_by, physician, client_uuid=None):
    from .models import ScreeningRecordsRequest

    return ScreeningRecordsRequest.objects.create(
        patient_id=int(patient_id), screening=screening, event=event,
        test_type=event.test_type if event else '', performed_on=event.performed_on if event else None,
        reported_range=event.reported_range if event else '',
        recipient=recipient, recipient_name=recipient.name, fax_number=recipient.fax_number,
        requested_by=requested_by, physician=physician, client_uuid=client_uuid,
        status=ScreeningRecordsRequest.SENDING)


def preflight(physician):
    """Refuse before anything is written when a request could not be sent:
    no physician, no fax credential, no practice fax to answer to."""
    from emr import ringcentral_fax

    if physician is None:
        raise RequestError('no_physician', 'The chart has no physician to send the request for.')
    if not ringcentral_fax.is_configured():
        raise RequestError('fax_not_configured')
    if not reply_fax():
        raise RequestError('no_reply_fax', 'The server has no practice fax number (PRACTICE_INFO practice_fax).')


def send(req, *, actor=None, now=None):
    """Fax the request (first time, a retry after a refusal, or the resend).
    `actor` is the person who pressed Request report; None for the nightly
    job, whose faxes then have no sender and so never show as anyone's fax
    on their Mac. -> the row. Raises RequestError; a first fax that could not
    go leaves the row `failed`, and the same request may be sent again."""
    from emr import ringcentral_fax

    from .models import FaxTransmission, ScreeningRecordsRequest

    now = now or timezone.now()
    try:
        preflight(req.physician)
        entered_on = (timezone.localtime(req.event.entered_at).date()
                      if req.event_id and req.event and req.event.entered_at else None)
        # The patient's signed release goes with it when one is in force
        # (2026-12-04); read at every send, so a revoked one never goes.
        release = current_release(req.patient)
        signed = release_pdf(release)
        if signed is None:
            release = None
        pdf = request_pdf(req, patient=req.patient, physician=req.physician, today=timezone.localdate(now),
                          entered_on=entered_on, release=release)
    except RequestError as error:
        if req.sent_count == 0:
            req.status = ScreeningRecordsRequest.FAILED
        req.error = error.code
        req.save(update_fields=['status', 'error'])
        raise

    row = FaxTransmission.objects.create(
        client_uuid=str(uuid.uuid4()), patient_id=req.patient_id, sender=actor,
        provider_name=_name(req.physician), recipient=req.recipient, recipient_name=req.recipient_name,
        fax_number=req.fax_number, todo_ids='[]', status=FaxTransmission.SENDING)
    row.file_path = default_storage.save('faxes/%s.pdf' % uuid.uuid4().hex, ContentFile(pdf))
    row.save(update_fields=['file_path'])

    try:
        sent = ringcentral_fax.send_fax(pdf, req.fax_number, filename='records-request.pdf',
                                        attachments=[(signed, 'signed-release.pdf')] if release else ())
    except (ringcentral_fax.FaxError, ringcentral_fax.FaxNotConfigured) as error:
        from .storable import delete_stored_files

        row.status = FaxTransmission.FAILED
        row.error = str(error)[:500]
        row.settled_on = timezone.now()
        delete_stored_files([row.file_path])
        row.file_path = ''
        row.save()
        if req.sent_count == 0:
            req.status = ScreeningRecordsRequest.FAILED
        req.error = row.error
        req.save(update_fields=['status', 'error'])
        _log('records_request_not_accepted', request_id=req.id, patient_id=req.patient_id,
             transmission_id=row.id, error=row.error)
        raise RequestError('fax_send_failed', row.error, busy=ringcentral_fax.is_busy(error))

    row.rc_message_id = sent['message_id']
    row.rc_status = sent.get('rc_status') or ''
    row.page_count = sent.get('page_count')
    row.status = FaxTransmission.QUEUED
    row.save()
    first = req.sent_count == 0
    req.transmission = row
    req.release = release
    req.sent_count += 1
    req.status = ScreeningRecordsRequest.SENT
    req.error = ''
    if first:
        req.sent_at = now
    else:
        req.resent_at = now
    req.save()
    _log('records_request_sent' if first else 'records_request_resent', request_id=req.id,
         patient_id=req.patient_id, screening=req.screening, recipient_id=req.recipient_id,
         fax_number=req.fax_number, transmission_id=row.id, automatic=req.requested_by_id is None,
         release_id=release.id if release else None)
    if sent.get('state') in ('delivered', 'failed'):
        from apps.mobile_api.views import _settle_fax
        _settle_fax(row.id, sent)
        req.refresh_from_db()
    return req


def transmission_settled(row, state):
    """Called by `views._settle_fax`, inside its transaction, for every fax it
    settles: a request whose fax failed says so. A failed resend leaves the
    request sent (the first one went)."""
    from .models import ScreeningRecordsRequest

    if state != 'failed':
        return
    for req in ScreeningRecordsRequest.objects.select_for_update().filter(transmission_id=row.id):
        if req.status != ScreeningRecordsRequest.SENT:
            continue
        req.error = (row.error or row.rc_status or 'the fax failed')[:500]
        if req.sent_count <= 1:
            req.status = ScreeningRecordsRequest.FAILED
        req.save(update_fields=['status', 'error'])
        _log('records_request_fax_failed', request_id=req.id, patient_id=req.patient_id,
             transmission_id=row.id, error=req.error)


def answered(patient_id, screening, document, user=None):
    """A report for this screening was linked on the chart: open requests for
    it are answered. -> how many."""
    from .models import ScreeningRecordsRequest

    count = (ScreeningRecordsRequest.objects
             .filter(patient_id=patient_id, screening=screening,
                     status__in=(ScreeningRecordsRequest.SENT, ScreeningRecordsRequest.NO_ANSWER))
             .update(status=ScreeningRecordsRequest.ANSWERED, answered_document=document,
                     closed_at=timezone.now(), closed_by=user))
    if count:
        _log('records_request_answered', patient_id=int(patient_id), screening=screening,
             document_id=document.id if document else None, requests=count)
    return count


def mark_no_record(req, user):
    """The facility said it has no record: stop asking, and say so on the
    screening."""
    from .models import ScreeningNote, ScreeningRecordsRequest

    req.status = ScreeningRecordsRequest.NO_RECORD
    req.closed_at = timezone.now()
    req.closed_by = user
    req.save(update_fields=['status', 'closed_at', 'closed_by'])
    asked = _date_words(timezone.localtime(req.sent_at).date()) if req.sent_at else 'earlier'
    ScreeningNote.objects.create(
        patient_id=req.patient_id, screening=req.screening, source='staff', author=user,
        text='%s has no record of the %s (asked %s).' % (
            req.recipient_name, test_words(req.screening, req.test_type), asked))
    return req


# ---------------------------------------------------------------------------
# What the screening list shows
# ---------------------------------------------------------------------------

def request_json(req):
    tx = req.transmission
    return {
        'id': req.id,
        'status': req.status,
        'event_id': req.event_id,
        'test_name': test_words(req.screening, req.test_type),
        'recipient_id': req.recipient_id,
        'recipient_name': req.recipient_name,
        'display_number': _listed(req.fax_number),
        'automatic': req.requested_by_id is None,
        'requested_by_name': _name(req.requested_by),
        'sent_count': req.sent_count,
        'sent_at': _iso(req.sent_at),
        'resent_at': _iso(req.resent_at),
        'closed_at': _iso(req.closed_at),
        'closed_by_name': _name(req.closed_by),
        'answered_document_id': req.answered_document_id,
        'fax_status': tx.status if tx is not None else None,
        'error': req.error,
        'basis': req.basis,
        'release_attached': req.release_id is not None,
    }


def _iso(value):
    if value is None:
        return None
    return value.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _recipient_json(suggestion):
    if suggestion is None:
        return None
    entry = suggestion.recipient
    return {'id': entry.id, 'name': entry.name, 'display_number': _listed(entry.fax_number),
            'delivered_count': entry.delivered_count, 'automatic': may_send_automatically(suggestion),
            'why': suggestion.why}


def records_json(patient_id, screening, event, requests):
    """The screening's records section: whether the test that counts needs a
    report, a chart document that may be it, where to ask, and the requests
    so far (newest first)."""
    need = needs_report(event)
    candidate = possible_report(patient_id, screening, event) if need else None
    return {
        'needs_report': need,
        'event_id': event.id if need else None,
        'possible_report': ({'document_id': candidate.id, 'document_name': candidate.document_name or ''}
                            if candidate is not None else None),
        'suggested_recipient': _recipient_json(lookup(patient_id, screening, event)) if need else None,
        'reported_place': (event.reported_place or '') if need else '',
        'requests': [request_json(r) for r in requests],
        # The signed release a request would carry now (2026-12-04).
        'release': release_json(current_release_by_id(patient_id)),
    }


def current_release_by_id(patient_id):
    from django.contrib.auth.models import User
    patient = User.objects.filter(pk=patient_id).first()
    return current_release(patient) if patient is not None else None


def refresh_open_faxes(patient_id, limit=3):
    """Ask RingCentral about a chart's request faxes still queued (at most a
    few, each at most every few seconds; `views._refresh_fax` decides), so
    the list shows a failure without waiting for the night."""
    from apps.mobile_api.views import _refresh_fax

    from .models import FaxTransmission, ScreeningRecordsRequest

    ids = (ScreeningRecordsRequest.objects.filter(patient_id=patient_id, status=ScreeningRecordsRequest.SENT,
                                                  transmission__status=FaxTransmission.QUEUED)
           .order_by('-sent_at').values_list('transmission_id', flat=True)[:limit])
    for row in FaxTransmission.objects.filter(id__in=list(ids)):
        _refresh_fax(row)


# ---------------------------------------------------------------------------
# The nightly job
# ---------------------------------------------------------------------------

def _due_moment(day):
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(12, 0)))


def _fit_and_well(patient_id):
    from .models import Problem

    return (Problem.objects.filter(patient_id=patient_id, concept_id=FIT_AND_WELL)
            .order_by('-is_active', 'id').first())


def _callers(req):
    """Who is asked to call: the secretaries on the physician's team, else
    the physician."""
    from .models import PhysicianTeam, User

    people = []
    if req.physician_id:
        people = list(User.objects.filter(
            id__in=PhysicianTeam.objects.filter(physician_id=req.physician_id).values('member_id'),
            is_active=True, profile__role='secretary').order_by('id'))
        if not people and req.physician.is_active:
            people = [req.physician]
    return people


def follow_up_todo(req, today):
    """The todo for a request with no answer in 30 days, or None when the
    chart has no Fit and well problem to put it on."""
    from todo_app.operations import add_todo_activity

    from .models import TaggedToDoOrder, ToDo
    from .screening_todos import screening_label

    problem = _fit_and_well(req.patient_id)
    if problem is None:
        return None
    title = 'Call %s for the %s report' % (req.recipient_name, test_words(req.screening, req.test_type))
    todo = ToDo.objects.create(todo=title[:255], patient_id=req.patient_id, problem_id=problem.id,
                               due_date=_due_moment(today))
    todo.labels.add(screening_label())
    add_todo_activity(todo, None, 'Added todo: %s (made automatically: no answer to a records request '
                                  'in %d days)' % (title, NO_ANSWER_AFTER_DAYS))
    for person in _callers(req):
        TaggedToDoOrder.objects.create(todo=todo, user=person)
        add_todo_activity(todo, None, 'Tagged %s' % _name(person))
    return todo


def _follow_ups(today, apply):
    from .models import ScreeningRecordsRequest

    resend_before = timezone.make_aware(datetime.datetime.combine(
        today - datetime.timedelta(days=RESEND_AFTER_DAYS), datetime.time.max))
    give_up_before = timezone.make_aware(datetime.datetime.combine(
        today - datetime.timedelta(days=NO_ANSWER_AFTER_DAYS), datetime.time.max))
    counts = {'resent': 0, 'resend_failed': 0, 'no_answer': 0, 'todos': 0, 'no_fit_and_well': 0}
    sent = (ScreeningRecordsRequest.objects.filter(status=ScreeningRecordsRequest.SENT)
            .select_related('patient', 'physician', 'recipient', 'event'))
    for req in sent.filter(sent_at__lte=give_up_before).order_by('sent_at'):
        counts['no_answer'] += 1
        if not apply:
            continue
        with transaction.atomic():
            todo = follow_up_todo(req, today)
            req.status = ScreeningRecordsRequest.NO_ANSWER
            req.closed_at = timezone.now()
            req.follow_up_todo = todo
            req.save(update_fields=['status', 'closed_at', 'follow_up_todo'])
        counts['todos' if todo else 'no_fit_and_well'] += 1
        _log('records_request_no_answer', request_id=req.id, patient_id=req.patient_id,
             todo_id=todo.id if todo else None)
    for req in (sent.filter(sent_count=1, sent_at__lte=resend_before, sent_at__gt=give_up_before)
                .order_by('sent_at')):
        if not apply:
            counts['resent'] += 1
            continue
        try:
            send(req)
            counts['resent'] += 1
        except RequestError:
            counts['resend_failed'] += 1
    return counts


@dataclass
class Candidate:
    patient_id: int
    screening: str
    event: object
    suggestion: Suggestion
    physician: object
    retry_id: int | None = None     # the job's own failed request for this test, sent again


def candidates(today, patient_ids=None):
    """-> (the tests the job would ask about, best first; counts of the ones
    it skips)."""
    from .models import ScreeningRecordsRequest
    from .screening_todos import load_charts

    charts = load_charts(patient_ids)
    # A request of the job's own that never reached RingCentral (busy, an
    # outage, no practice fax yet) is tried again for a week; one RingCentral
    # took and could not deliver (a wrong number) is not.
    since = timezone.now() - datetime.timedelta(days=RETRY_DAYS)
    retry = dict(ScreeningRecordsRequest.objects
                 .filter(status=ScreeningRecordsRequest.FAILED, requested_by__isnull=True, event__isnull=False,
                         created_at__gte=since)
                 .filter(Q(transmission__isnull=True) | Q(transmission__rc_message_id=''))
                 .values_list('event_id', 'id'))
    asked = set(ScreeningRecordsRequest.objects.filter(event__isnull=False)
                .values_list('event_id', flat=True)) - set(retry)
    skipped = {'already_asked': 0, 'report_on_chart': 0, 'no_place': 0, 'place_not_automatic': 0,
               'no_physician': 0}
    found = []
    for chart in charts.values():
        for key in rules.enabled_screenings():
            verdict = chart.status(key, today)
            event = verdict.covering
            if not needs_report(event):
                continue
            if event.id in asked:
                skipped['already_asked'] += 1
                continue
            if possible_report(chart.patient_id, key, event) is not None:
                skipped['report_on_chart'] += 1
                continue
            suggestion = lookup(chart.patient_id, key, event)
            if suggestion is None:
                skipped['no_place'] += 1
                continue
            if not may_send_automatically(suggestion):
                skipped['place_not_automatic'] += 1
                continue
            physician = physician_for(chart.patient_id)
            if physician is None:
                skipped['no_physician'] += 1
                continue
            found.append(Candidate(chart.patient_id, key, event, suggestion, physician, retry.get(event.id)))
    found.sort(key=lambda c: (SOURCE_ORDER.get(c.event.source, 9),
                              -(c.event.entered_at.timestamp() if c.event.entered_at else 0)))
    return found, skipped, len(charts)


def run(*, today=None, apply=False, limit=DEFAULT_MAX, patient_ids=None):
    """One night: settle request faxes still queued, the follow-ups (a resend
    after 14 days, a todo after 30), then new automatic requests up to the
    cap. A dry run writes nothing and sends nothing. -> a summary (ids and
    counts only)."""
    from apps.mobile_api.views import _refresh_fax

    from .models import FaxTransmission, ScreeningEvent, ScreeningRecordsRequest

    today = today or timezone.localdate()
    settled = 0
    if apply:
        queued = FaxTransmission.objects.filter(
            status=FaxTransmission.QUEUED,
            id__in=ScreeningRecordsRequest.objects.filter(status=ScreeningRecordsRequest.SENT)
            .values('transmission_id'))
        for row in queued:
            if _refresh_fax(row).status != FaxTransmission.QUEUED:
                settled += 1
    follow = _follow_ups(today, apply)
    found, skipped, patients = candidates(today, patient_ids)
    chosen, waiting = found[:limit], found[limit:]
    sent, failed = [], 0
    if apply:
        for candidate in chosen:
            event = ScreeningEvent.objects.filter(id=candidate.event.id).first()
            if event is None:
                continue
            req = (ScreeningRecordsRequest.objects.filter(id=candidate.retry_id).first()
                   if candidate.retry_id else None)
            if req is None:
                req = new_request(candidate.patient_id, candidate.screening, event, candidate.suggestion.recipient,
                                  requested_by=None, physician=candidate.physician)
            try:
                send(req)
                sent.append(req.id)
            except RequestError as error:
                failed += 1
                if error.busy:
                    break
    by_screening = {}
    for candidate in chosen:
        by_screening[candidate.screening] = by_screening.get(candidate.screening, 0) + 1
    return {
        'event': 'records_requests',
        'apply': apply,
        'today': today.isoformat(),
        'patients': patients,
        'sent' if apply else 'would_send': len(sent) if apply else len(chosen),
        'failed': failed,
        'waiting_for_cap': len(waiting),
        'by_screening': dict(sorted(by_screening.items())),
        'skipped': skipped,
        'follow_ups': follow,
        'faxes_settled': settled,
        'request_ids': sent,
    }
