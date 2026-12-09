"""The pharmacies a patient can name on Check-in, and the patient's own
(owner 2026-12-08: "a preferred pharmacy, local from the home address, mail
from the insurance").

The area list is `data/pharmacies.tsv`: retail and clinic pharmacies within
100 miles of the practice that are in a Medicare drug plan network, so a
closed store is not offered (built by scripts/build_pharmacy_list.py, which
says how). Check-in offers the twelve nearest the patient's home ZIP, by the
distance between ZIP codes (`data/mi_zip_points.tsv`, the Census Bureau's
interior point of each Michigan ZIP code); the practice's own ZIP stands in
when no home address is on file. A store outside the list is typed in.

Mail order is a short fixed list. The pharmacy that belongs to the patient's
insurance comes first when a card on file names an insurer that owns one
(Humana, UnitedHealthcare/AARP, Aetna, Cigna); it is only an order, never a
choice made for the patient.
"""
import csv
import functools
import math
from pathlib import Path

DATA = Path(__file__).resolve().parent / 'data'
CENTER_ZIP = '49431'
NEARBY_COUNT = 12
SOMEWHERE_ELSE = 'Somewhere else'
NO_LOCAL = "I don't use a local pharmacy"
ANOTHER_MAIL = 'Another mail-order pharmacy'

# (name, words in a card's plan or payer that make it the insurance's own)
MAIL_ORDER = (
    ('CenterWell Pharmacy', ('humana', 'centerwell')),
    ('Optum Home Delivery', ('unitedhealthcare', 'united healthcare', 'uhc', 'aarp', 'optum')),
    ('CVS Caremark Mail Service Pharmacy', ('aetna', 'caremark', 'silverscript')),
    ('Express Scripts Pharmacy', ('cigna', 'express scripts', 'evernorth')),
    ('Amazon Pharmacy', ()),
    ('Cost Plus Drugs', ()),
)


def _rows(name):
    with open(DATA / name, encoding='utf-8') as f:
        return list(csv.DictReader((line for line in f if not line.startswith('#')), delimiter='\t'))


@functools.lru_cache(maxsize=1)
def _points():
    return {r['zip']: (float(r['lat']), float(r['lon'])) for r in _rows('mi_zip_points.tsv')}


@functools.lru_cache(maxsize=1)
def area_list():
    """Every pharmacy on the area list, as dicts (npi, name, address, city,
    state, zip, phone)."""
    return tuple(_rows('pharmacies.tsv'))


@functools.lru_cache(maxsize=1)
def _by_npi():
    return {r['npi']: r for r in area_list()}


def find(npi):
    return _by_npi().get(npi or '')


def miles(zip_a, zip_b):
    points = _points()
    if zip_a not in points or zip_b not in points:
        return None
    (a1, o1), (a2, o2) = points[zip_a], points[zip_b]
    f1, f2 = math.radians(a1), math.radians(a2)
    h = math.sin((f2 - f1) / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(math.radians(o2 - o1) / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))


def home_zip(zip_code):
    """The ZIP to measure from: the home address's, else the practice's."""
    zip_code = (zip_code or '').strip()[:5]
    return zip_code if zip_code in _points() else CENTER_ZIP


def nearby(zip_code, count=NEARBY_COUNT):
    """The `count` pharmacies nearest a ZIP code, nearest first; stores in
    the same ZIP code by name."""
    start = home_zip(zip_code)

    def distance(row):
        d = miles(start, row['zip'])
        return 9999 if d is None else d          # 0.0 is a store in the same ZIP code, not "unknown"
    return sorted(area_list(), key=lambda r: (distance(r), r['name'], r['address']))[:count]


def line(row):
    """'Walgreens, 33 S Pere Marquette Hwy, Ludington'."""
    if not row:
        return ''
    return ', '.join(x for x in (row.get('name'), row.get('address'), row.get('city')) if x)


def option(row):
    """How a store reads as a choice on the iPad."""
    return '%s · %s, %s' % (row['name'], row['address'], row['city'])


def choices(zip_code):
    """(the options Check-in shows, {option: NPI}) for a patient's home ZIP.
    Two stores never read the same: a repeat gets its ZIP code."""
    options, by_option = [], {}
    for row in nearby(zip_code):
        text = option(row)
        if text in by_option:
            text = '%s %s' % (text, row['zip'])
        options.append(text)
        by_option[text] = row['npi']
    return options, by_option


def mail_options(plan_texts):
    """The mail-order pharmacies, the insurance's own first. `plan_texts`
    are the plan and payer names on the patient's cards."""
    words = ' '.join(t.lower() for t in plan_texts if t)
    own = [name for name, keys in MAIL_ORDER if keys and any(k in words for k in keys)]
    return own[:1] + [name for name, _ in MAIL_ORDER if name not in own[:1]]
