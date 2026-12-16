#!/usr/bin/env python3
"""Write apps/emr/data/snomed_isa_parents.tsv.gz from a SNOMED CT US Edition
release: one row per active "is a" link, child then parent.

`emr.snomed_hierarchy` reads it to find the broader diagnosis a specific one
falls under (todo suggestions and usual vitals fall back to it, 2026-12-15).

Kept: every active "is a" link from an active concept in the problem set the
app offers (clinical findings, situations and events, plus the NLM CORE
problem list subset, which also holds procedures and regimes) and from every
ancestor of those, so a walk upward never stops early.

Run with each new SNOMED release (March and September), with the app's
search file built from the same release:

    python3 scripts/build_snomed_hierarchy.py \
        --release ~/Projects/ontologies/SnomedCT_ManagedServiceUS_PRODUCTION_US1000124_20260301T120000Z \
        --core ~/Projects/SBR1/SBR1/SNOMEDCT_CORE_SUBSET_202511.txt
"""
import argparse
import collections
import glob
import gzip
import os
import sys

IS_A = '116680003'
ROOTS = ('404684003', '243796009', '272379006')  # finding, situation, event
OUT = os.path.join(os.path.dirname(__file__), '..', 'apps', 'emr', 'data', 'snomed_isa_parents.tsv.gz')


def one(pattern):
    found = glob.glob(pattern)
    if len(found) != 1:
        sys.exit(f'expected one file for {pattern}, found {found}')
    return found[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--release', required=True)
    parser.add_argument('--core', required=True)
    parser.add_argument('--out', default=OUT)
    args = parser.parse_args()
    terminology = os.path.join(os.path.expanduser(args.release), 'Snapshot', 'Terminology')

    active = set()
    with open(one(os.path.join(terminology, 'sct2_Concept_Snapshot_*.txt')), encoding='utf-8') as f:
        next(f)
        for line in f:
            p = line.rstrip('\n').split('\t')
            if p[2] == '1':
                active.add(p[0])

    parents = collections.defaultdict(set)
    children = collections.defaultdict(set)
    with open(one(os.path.join(terminology, 'sct2_Relationship_Snapshot_*.txt')), encoding='utf-8') as f:
        next(f)
        for line in f:
            p = line.rstrip('\n').split('\t')
            if p[2] == '1' and p[7] == IS_A and p[4] in active and p[5] in active:
                parents[p[4]].add(p[5])
                children[p[5]].add(p[4])

    offered = set()
    stack = list(ROOTS)
    while stack:
        concept = stack.pop()
        if concept in offered:
            continue
        offered.add(concept)
        stack.extend(children.get(concept, ()))
    core = set()
    with open(os.path.expanduser(args.core), encoding='utf-8', errors='replace') as f:
        for line in f:
            p = line.rstrip('\n').split('|')
            if len(p) > 2 and p[2] == 'Current' and p[0] in active:
                core.add(p[0])
    offered |= core

    keep = set()
    stack = list(offered)
    while stack:
        concept = stack.pop()
        if concept in keep:
            continue
        keep.add(concept)
        stack.extend(parents.get(concept, ()))

    rows = sorted((int(c), int(p)) for c in keep for p in parents.get(c, ()))
    release = os.path.basename(os.path.normpath(os.path.expanduser(args.release)))
    with gzip.open(args.out, 'wt', encoding='utf-8', compresslevel=9) as out:
        out.write(f'# SNOMED CT "is a" links, child then parent. From {release}.\n')
        out.write('# Written by scripts/build_snomed_hierarchy.py; do not edit by hand.\n')
        out.write('child\tparent\n')
        for child, parent in rows:
            out.write(f'{child}\t{parent}\n')
    print(f'{len(rows):,} links from {len(keep):,} concepts ({len(offered):,} offered, '
          f'{len(core):,} in CORE) -> {os.path.normpath(args.out)} '
          f'({os.path.getsize(args.out) / 1e6:.1f} MB)')


if __name__ == '__main__':
    main()
