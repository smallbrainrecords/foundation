"""Build apps/emr/data/pharmacies.tsv: the pharmacies a patient can name on
Check-in (owner 2026-12-08). Retail and clinic pharmacies within 100 miles of
the practice (Ludington, ZIP 49431), in Michigan.

Three sources, because the first one alone lists closed stores for years (it
still listed every Rite Aid in 2026, two years after the last one closed):

  1. The CMS NPI Registry API (public, no key): every pharmacy's NPI, name and
     address.
  2. apps/emr/data/pharmacies_in_networks.txt: the NPIs in any Medicare Part D
     plan's pharmacy network with a ZIP code in the area, read from CMS's
     monthly "Prescription Drug Plan Formulary and Pharmacy Network
     Information" file. A retail pharmacy in none of ~5,000 plan networks
     cannot fill a Medicare prescription; on 2026-12-08 every closed store
     checked by hand (Rite Aid, Shopko, HomeTown New Era, the Walgreens no
     longer on walgreens.com) was missing from it and every open one was in it.
  3. apps/emr/data/pharmacies_left_out.tsv, by hand: pharmacies in a network
     that a patient still doesn't fill a prescription at (specialty-only,
     hospital), each with its source. And pharmacies_names.tsv: a display
     name where the registry's is out of date.

Two registry entries at the same street address are one pharmacy that changed
owners; the newer one is kept unless the older is plainly still in use.

    python scripts/build_pharmacy_list.py                 # summary only
    python scripts/build_pharmacy_list.py --write         # writes pharmacies.tsv
    python scripts/build_pharmacy_list.py --dump x.json   # every candidate, for checking
    python scripts/build_pharmacy_list.py --networks URL  # refresh pharmacies_in_networks.txt

URL is the newest monthly zip on data.cms.gov (search "Monthly Prescription
Drug Plan Formulary and Pharmacy Network Information"). It is about 2.3 GB;
--networks streams it and keeps only the area's NPIs.
"""
import argparse
import csv
import json
import math
import re
import struct
import time
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'apps' / 'emr' / 'data'
CENTER_ZIP = '49431'
RADIUS_MILES = 100
API = 'https://npiregistry.cms.hhs.gov/api/'
# Retail and clinic pharmacies, the plain "Pharmacy" code some chains use, and
# tribal pharmacies, judged by the PRIMARY taxonomy. Not hospital
# (institutional), long-term care, nuclear, home infusion, specialty or mail
# order: a patient doesn't fill a prescription there.
KEEP_TAXONOMIES = {'3336C0003X', '3336C0002X', '333600000X'}
PAGE = 200
MAX_SKIP = 1000          # the API's limit


def zip_points():
    points = {}
    with open(DATA / 'mi_zip_points.tsv', encoding='utf-8') as f:
        for row in csv.reader((line for line in f if not line.startswith('#')), delimiter='\t'):
            if row[0] == 'zip':
                continue
            points[row[0]] = (float(row[1]), float(row[2]))
    return points


def miles(p, q):
    (a1, o1), (a2, o2) = p, q
    f1, f2 = math.radians(a1), math.radians(a2)
    h = math.sin((f2 - f1) / 2) ** 2 + math.cos(f1) * math.cos(f2) * math.sin(math.radians(o2 - o1) / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))


def area_zips(points):
    return {z for z, p in points.items() if miles(points[CENTER_ZIP], p) <= RADIUS_MILES}


def hand_kept(name):
    path = DATA / name
    if not path.exists():
        return {}
    with open(path, encoding='utf-8') as f:
        rows = csv.DictReader((line for line in f if not line.startswith('#')), delimiter='\t')
        return {row['npi']: row for row in rows}


def in_networks():
    path = DATA / 'pharmacies_in_networks.txt'
    if not path.exists():
        return None
    with open(path, encoding='utf-8') as f:
        return {line.strip() for line in f if line.strip() and not line.startswith('#')}


def fetch(prefix):
    """Every registry pharmacy organisation in Michigan ZIP codes starting
    with `prefix`."""
    found, skip = [], 0
    while True:
        query = {'version': '2.1', 'enumeration_type': 'NPI-2', 'taxonomy_description': 'pharmacy',
                 'state': 'MI', 'postal_code': prefix + '*', 'limit': PAGE, 'skip': skip}
        with urllib.request.urlopen(API + '?' + urllib.parse.urlencode(query), timeout=60) as response:
            results = json.load(response).get('results') or []
        found.extend(results)
        if len(results) < PAGE:
            return found
        if skip >= MAX_SKIP:
            print('WARNING: %s* has more than %d pharmacies; the rest were not read' % (prefix, skip + PAGE))
            return found
        skip += PAGE
        time.sleep(0.5)


_ACRONYMS = {'CVS', 'II', 'III', 'MI', 'US', 'PC', 'D&W', 'RX', 'CMH'}
_SMALL = {'of', 'and', 'the', 'at'}


def title_case(text):
    words = []
    for i, word in enumerate(text.split()):
        upper = word.upper()
        if upper in _ACRONYMS:
            words.append('Rx' if upper == 'RX' else upper)
        elif i and word.lower() in _SMALL:
            words.append(word.lower())
        elif upper.startswith('MC') and len(word) > 3:
            words.append('Mc' + word[2:].capitalize())
        else:
            words.append('/'.join('-'.join(p.capitalize() for p in part.split('-')) for part in word.split('/')))
    return ' '.join(words)


def display_name(raw):
    """"WALGREENS #05560" -> "Walgreens"; "WALMART PHARMACY 10-2102" ->
    "Walmart Pharmacy"; "NICHOLS DRUG STORES INC" -> "Nichols Drug Stores".
    Store numbers and company suffixes never reach the patient."""
    name = ' '.join(raw.split())
    name = re.sub(r'\s*#\s*\w+.*$', '', name)
    name = re.sub(r'\s+\d{1,3}-\d{3,5}$', '', name)
    name = re.sub(r'\s+(STORE|NO\.?)\s*\d+$', '', name, flags=re.I)
    name = re.sub(r'[\s,]+(INC|LLC|PLLC|CORP|CO|LTD|PC)\.?$', '', name, flags=re.I)
    name = re.sub(r'\s+\d{1,6}$', '', name)
    name = re.sub(r'^WAL-?MART\b.*', 'WALMART PHARMACY', name, flags=re.I)
    name = re.sub(r'^SAMS\b.*', "SAM'S CLUB PHARMACY", name, flags=re.I)
    name = re.sub(r'^WALGREEN$', 'WALGREENS', name, flags=re.I)
    return title_case(name.strip(' ,-'))


def location(result):
    for address in result.get('addresses') or []:
        if address.get('address_purpose') == 'LOCATION':
            return address
    return {}


def primary_taxonomy(result):
    taxonomies = result.get('taxonomies') or []
    primary = next((t for t in taxonomies if t.get('primary')), taxonomies[0] if taxonomies else {})
    return primary.get('code') or '', primary.get('desc') or ''


def kept_kind(result):
    code, desc = primary_taxonomy(result)
    return code in KEEP_TAXONOMIES or 'I/T/U' in desc


def first_word(name):
    words = re.findall(r'[a-z0-9]+', name.lower().replace("'", ''))
    return words[0] if words else ''


def address_key(row):
    """The street address as a key: house number, the first street word and
    the ZIP ("3570 Henry St Ste 100" and "3570 Henry Street" match)."""
    words = re.findall(r'[a-z0-9]+', row['address'].lower())
    number = words[0] if words and words[0].isdigit() else ''
    street = next((w for w in words[1:] if w not in ('n', 's', 'e', 'w', 'north', 'south', 'east', 'west')), '')
    return (number, street, row['zip'])


def record(result, points, center):
    where = location(result)
    zip5 = (where.get('postal_code') or '')[:5]
    if where.get('state') != 'MI' or zip5 not in points:
        return None
    distance = miles(center, points[zip5])
    if distance > RADIUS_MILES:
        return None
    basic = result.get('basic') or {}
    dba = next((o.get('organization_name') for o in result.get('other_names') or []
                if o.get('code') == '3' and o.get('organization_name')), None)
    street = ' '.join(filter(None, [where.get('address_1'), where.get('address_2')]))
    return {
        'npi': result['number'],
        'name': display_name(dba or basic.get('organization_name') or ''),
        'legal_name': basic.get('organization_name') or '',
        'address': title_case(street),
        'city': title_case(where.get('city') or ''),
        'state': 'MI',
        'zip': zip5,
        'phone': where.get('telephone_number') or '',
        'miles': round(distance, 1),
        'enumerated': basic.get('enumeration_date') or '',
        'updated': basic.get('last_updated') or '',
        'taxonomy': primary_taxonomy(result)[0],
    }


# ---------------------------------------------------------------------------
# The Part D network file, streamed
# ---------------------------------------------------------------------------

def _members(url):
    """(name, local header offset, next offset) for the members of a remote
    zip, read from its central directory with two small range requests."""
    head = urllib.request.Request(url, method='HEAD')
    with urllib.request.urlopen(head, timeout=60) as response:
        total = int(response.headers['Content-Length'])
    request = urllib.request.Request(url, headers={'Range': 'bytes=-65536'})
    with urllib.request.urlopen(request, timeout=60) as response:
        tail = response.read()
    end = tail.rfind(b'PK\x05\x06')
    size, offset = struct.unpack('<II', tail[end + 12:end + 20])
    directory = tail[len(tail) - (total - offset):][:size]
    members, i = [], 0
    while directory[i:i + 4] == b'PK\x01\x02':
        name_len, extra_len, comment_len = struct.unpack('<HHH', directory[i + 28:i + 34])
        local = struct.unpack('<I', directory[i + 42:i + 46])[0]
        name = directory[i + 46:i + 46 + name_len].decode('utf-8', 'replace')
        members.append((name, local))
        i += 46 + name_len + extra_len + comment_len
    members.sort(key=lambda m: m[1])
    return [(name, start, members[n + 1][1] if n + 1 < len(members) else offset)
            for n, (name, start) in enumerate(members)]


def _stream_rows(url, start, end):
    """The text rows of one nested zip member (a zip inside the zip),
    inflated as they arrive."""
    request = urllib.request.Request(url, headers={'Range': 'bytes=%d-%d' % (start, end - 1)})
    with urllib.request.urlopen(request, timeout=120) as response:
        header = response.read(30)
        method = struct.unpack('<H', header[8:10])[0]
        response.read(sum(struct.unpack('<HH', header[26:30])))
        outer = zlib.decompressobj(-15) if method == 8 else None
        inner, buffer, tail = None, b'', b''
        while True:
            block = response.read(1 << 20)
            if not block:
                break
            data = outer.decompress(block) if outer else block
            if inner is None:
                buffer += data
                if len(buffer) < 30:
                    continue
                skip = 30 + sum(struct.unpack('<HH', buffer[26:30]))
                if len(buffer) < skip:
                    continue
                inner = zlib.decompressobj(-15) if struct.unpack('<H', buffer[8:10])[0] == 8 else False
                data, buffer = buffer[skip:], b''
            text = tail + (inner.decompress(data) if inner else data)
            lines = text.split(b'\n')
            tail = lines.pop()
            yield from lines
            if outer is not None and outer.eof:
                break


def refresh_networks(url, points):
    zips = area_zips(points)
    found, rows = set(), 0
    for name, start, end in _members(url):
        if not name.lower().startswith('pharmacy networks file'):
            continue
        t0 = time.time()
        for line in _stream_rows(url, start, end):
            rows += 1
            cols = line.split(b'|')
            # CONTRACT_ID|PLAN_ID|SEGMENT_ID|PHARMACY_NUMBER|PHARMACY_ZIPCODE|...
            # PHARMACY_NUMBER ends in the NPI.
            if len(cols) > 4 and cols[4].strip()[:5].decode('ascii', 'replace') in zips:
                found.add(cols[3].strip().decode('ascii', 'replace')[-10:])
        print('%s: %.0f s, %d rows so far, %d area pharmacies' % (name, time.time() - t0, rows, len(found)))
    if rows < 1000000:
        raise SystemExit('Only %d rows read: not writing a network list from that' % rows)
    with open(DATA / 'pharmacies_in_networks.txt', 'w', encoding='utf-8') as f:
        f.write('# NPIs in any Medicare Part D plan pharmacy network with a ZIP code within %d miles of %s.\n'
                % (RADIUS_MILES, CENTER_ZIP))
        f.write('# From %s, read %s by scripts/build_pharmacy_list.py --networks.\n'
                % (url.rsplit('/', 1)[-1], time.strftime('%Y-%m-%d')))
        f.writelines(npi + '\n' for npi in sorted(found))
    print('wrote', DATA / 'pharmacies_in_networks.txt', len(found))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--dump')
    parser.add_argument('--networks', metavar='URL')
    args = parser.parse_args()
    points = zip_points()
    if args.networks:
        refresh_networks(args.networks, points)
        return
    center = points[CENTER_ZIP]
    prefixes = sorted({z[:3] for z in area_zips(points)})
    networks = in_networks()
    left_out = hand_kept('pharmacies_left_out.tsv')
    renamed = hand_kept('pharmacies_names.tsv')
    candidates, skipped_kind, seen = [], Counter(), set()
    for prefix in prefixes:
        for result in fetch(prefix):
            if (result.get('basic') or {}).get('status', 'A') != 'A' or result['number'] in seen:
                continue
            seen.add(result['number'])
            if not kept_kind(result):
                skipped_kind[primary_taxonomy(result)[0]] += 1
                continue
            row = record(result, points, center)
            if row is not None:
                candidates.append(row)
    for row in candidates:
        row['in_networks'] = networks is None or row['npi'] in networks
        row['left_out'] = (left_out.get(row['npi']) or {}).get('reason', '')
        row['replaced_by'] = ''
        if row['npi'] in renamed:
            row['name'] = renamed[row['npi']]['name']
    live = [r for r in candidates if r['in_networks'] and not r['left_out']]
    # One pharmacy per street address: an older entry is the same pharmacy
    # under an earlier owner when it has the same name, or when nobody has
    # updated it since the newer one was registered. A medical building can
    # hold two live pharmacies, so an older entry still being kept up stays.
    groups = {}
    for row in live:
        groups.setdefault(address_key(row), []).append(row)
    for group in groups.values():
        group.sort(key=lambda r: r['enumerated'], reverse=True)
        newest = group[0]
        for older in group[1:]:
            if first_word(older['name']) == first_word(newest['name']) or older['updated'] < newest['enumerated']:
                older['replaced_by'] = newest['npi']
    rows = [r for r in live if not r['replaced_by']]
    rows.sort(key=lambda r: (r['miles'], r['name'], r['address']))
    print('%d pharmacies within %d miles of %s. Left out: %d in no Medicare drug plan network, %d by hand, '
          '%d older entries at the same address, %d of other kinds.'
          % (len(rows), RADIUS_MILES, CENTER_ZIP, sum(1 for r in candidates if not r['in_networks']),
             sum(1 for r in candidates if r['in_networks'] and r['left_out']),
             sum(1 for r in live if r['replaced_by']), sum(skipped_kind.values())))
    if networks is None:
        print('WARNING: no pharmacies_in_networks.txt, so closed stores are not filtered out')
    for name, count in Counter(r['name'] for r in rows).most_common(8):
        print('  %3d  %s' % (count, name))
    stale = sorted(set(left_out) - {r['npi'] for r in candidates})
    if stale:
        print('Left-out NPIs the registry no longer lists here (can come out of the file):', ', '.join(stale))
    if args.dump:
        with open(args.dump, 'w', encoding='utf-8') as f:
            json.dump(candidates, f, indent=1)
    if args.write:
        with open(DATA / 'pharmacies.tsv', 'w', encoding='utf-8', newline='') as f:
            f.write('# Pharmacies a patient can name on Check-in: retail and clinic pharmacies within %d miles\n'
                    % RADIUS_MILES)
            f.write('# of ZIP %s in Michigan that are in a Medicare drug plan network, from the CMS NPI Registry.\n'
                    % CENTER_ZIP)
            f.write('# Built by scripts/build_pharmacy_list.py on %s; do not edit by hand.\n'
                    % time.strftime('%Y-%m-%d'))
            writer = csv.DictWriter(f, fieldnames=['npi', 'name', 'address', 'city', 'state', 'zip', 'phone',
                                                   'legal_name', 'miles'], delimiter='\t', lineterminator='\n',
                                    extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        print('wrote', DATA / 'pharmacies.tsv')


if __name__ == '__main__':
    main()
