"""Smoking history a staff member sets (2026-12-07).

Before this, the lung and aortic aneurysm screenings learned a patient's
smoking only from the check-in forms. A physician who knew the patient never
smoked typed it as the reason lung screening was "not appropriate", and the
aneurysm screening still asked. `set_history` records it once, for the chart:
both screenings read it (`emr.screening_check_in.smoking_history`), and a
later check-in answer still wins, so a patient who starts smoking is screened
again without anyone undoing anything.

It also writes a "Tobacco" line in My Story's Behaviors section, so the fact
is visible where the practice keeps a patient's habits. **Nothing reads that
line back**: My Story is free text ("no tobacco" there means not smoking now,
not never smoked), and a screening must never be switched off by a guess.
"""
import datetime

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from emr import screening as rules

NEVER, FORMER, CURRENT = 'never', 'former', 'current'
STATUSES = (NEVER, FORMER, CURRENT)

BEHAVIORS_TAB = 'Behaviors'
TOBACCO = 'Tobacco'
#: SNOMED CT: Tobacco use and exposure (observable entity).
TOBACCO_CONCEPT = '229819007'


class Refused(Exception):
    """A value the record can't hold; `.error` is the route's error code."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


def _number(value, low, high, error, whole=False):
    if value is None or value == '':
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Refused(error)
    if whole and int(value) != value:
        raise Refused(error)
    if not low <= value <= high:
        raise Refused(error)
    return int(value) if whole else float(value)


def clean(status, pack_years, quit_year, today=None):
    """-> (status, pack_years, quit_year) as stored. A never-smoker has
    neither number; only a former smoker has a year quit."""
    today = today or timezone.localdate()
    if status not in STATUSES:
        raise Refused('status_invalid')
    pack_years = _number(pack_years, 0, 300, 'pack_years_invalid')
    quit_year = _number(quit_year, 1900, today.year, 'quit_year_invalid', whole=True)
    if status == NEVER:
        return NEVER, None, None
    if status == CURRENT:
        quit_year = None
    return status, pack_years, quit_year


def words(status, pack_years, quit_year):
    """The record in words: "Never smoked", "Former smoker, 30 pack-years,
    quit 2010", "Current smoker, 20 pack-years"."""
    if status == NEVER:
        return 'Never smoked'
    parts = ['Former smoker' if status == FORMER else 'Current smoker']
    if pack_years is not None:
        parts.append('%g pack-years' % pack_years)
    if status == FORMER and quit_year:
        parts.append('quit %d' % quit_year)
    return ', '.join(parts)


def as_smoking(row):
    """-> rules.Smoking for a `SmokingHistory` row, its source in words."""
    who = ''
    if row.set_by is not None:
        who = ('%s %s' % (row.set_by.first_name, row.set_by.last_name)).strip() or row.set_by.username
    day = rules.fmt(timezone.localtime(row.set_at).date())
    return rules.Smoking(row.status, row.pack_years, row.quit_year,
                         '%s, %s' % (who, day) if who else 'staff, %s' % day)


def _tobacco_component(patient):
    """The chart's "Tobacco" line under Behaviors, made the first time it is
    needed, or None when the chart shows no Behaviors section. Behaviors is
    a shared section: `get_my_story` shows it on every chart whose physician
    wrote it, so the line is made once per section, in the section's own
    name, and found again on that physician's other charts."""
    from emr.models import MyStoryTab, MyStoryTextComponent, PatientController, UserProfile

    physicians = list(PatientController.objects.filter(patient=patient).order_by('id')
                      .values_list('physician_id', flat=True))

    def visible(rows):
        return rows.filter(private=False).filter(Q(patient=patient) | Q(is_all=True, author_id__in=physicians))

    tab = visible(MyStoryTab.objects.filter(name=BEHAVIORS_TAB)).order_by('id').first()
    if tab is None:
        return None
    found = visible(MyStoryTextComponent.objects.filter(tab=tab, name=TOBACCO)).order_by('id').first()
    if found is not None:
        return found
    if tab.author_id is not None:
        # Two charts of one physician set at once still make one line.
        UserProfile.objects.select_for_update().filter(user_id=tab.author_id).first()
        found = visible(MyStoryTextComponent.objects.filter(tab=tab, name=TOBACCO)).order_by('id').first()
        if found is not None:
            return found
    return MyStoryTextComponent.objects.create(
        name=TOBACCO, concept_id=TOBACCO_CONCEPT, tab=tab,
        patient=patient if not tab.is_all else tab.patient, author_id=tab.author_id,
        is_all=tab.is_all, private=False)


def set_history(patient, user, status, pack_years=None, quit_year=None):
    """Records the patient's smoking history (replacing any earlier record)
    and writes the My Story line. -> (the row, whether My Story has the
    line). Raises `Refused` for a value it can't hold."""
    from emr.models import MyStoryTextComponentEntry, SmokingHistory

    status, pack_years, quit_year = clean(status, pack_years, quit_year)
    with transaction.atomic():
        row, _ = SmokingHistory.objects.update_or_create(
            patient=patient,
            defaults={'status': status, 'pack_years': pack_years, 'quit_year': quit_year,
                      'set_by': user, 'set_at': timezone.now()})
        component = _tobacco_component(patient)
        if component is not None:
            MyStoryTextComponentEntry.objects.create(
                component=component, text=words(status, pack_years, quit_year), patient=patient, author=user)
    return row, component is not None


def newer_than(row, moment):
    """True when the staff record was set after `moment` (a form's submitted
    time), or there is no such moment."""
    if moment is None:
        return True
    return row.set_at > moment
