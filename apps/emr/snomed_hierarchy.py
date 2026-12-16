"""Which broader diagnosis a specific one falls under (2026-12-15).

The app offers the whole SNOMED CT problem set from 2026-12-15 on, so a
physician can pick "Diabetes mellitus type 2 with polyneuropathy" where they
used to pick "Diabetes mellitus type 2". Two features learn per exact
diagnosis: suggested todos (`emr.todo_suggestions`) and usual vitals
(`emr.usual_vitals`). A diagnosis with no history of its own borrows the
history of the nearest broader diagnosis that has some (owner decision
2026-12-15: build this before the app offers the whole set).

The links come from `data/snomed_isa_parents.tsv.gz`, written by
`scripts/build_snomed_hierarchy.py` from the same SNOMED release the app's
search file is built from. They are read once per process, on first use, into
four sorted integer arrays (about 9 MB), so a server that never needs them
never pays for them.

The walk upward stops after `MAX_DEPTH` "is a" steps. Two steps cover the
cases that matter (diabetes with a complication, a pain with a side, a CKD
stage); a third catches a few more without reaching groupings as broad as
"Disorder of endocrine system", where nobody's habits are kept anyway.
"""
import array
import bisect
import gzip
import os
import threading

PATH = os.path.join(os.path.dirname(__file__), 'data', 'snomed_isa_parents.tsv.gz')
MAX_DEPTH = 3

_lock = threading.Lock()
_links = None


# A SNOMED id is at most 18 digits, under 2**63, so a link packs into one
# integer as (first << 64) | second, and sorting the packed integers sorts the
# links. One list of 285,000 integers (about 15 MB) is the whole cost of a load:
# a list of pairs and a keyed sort took about 70 MB, which a worker may keep.
_SHIFT = 64
_MASK = (1 << _SHIFT) - 1


def _split(packed):
    return (array.array('q', (key >> _SHIFT for key in packed)),
            array.array('q', (key & _MASK for key in packed)))


def _read(path=PATH):
    packed = []
    with gzip.open(path, 'rt', encoding='utf-8') as f:
        for line in f:
            if line.startswith('#') or line.startswith('child'):
                continue
            child, _, parent = line.rstrip('\n').partition('\t')
            if child and parent:
                packed.append((int(child) << _SHIFT) | int(parent))
    packed.sort()
    by_child = _split(packed)
    for index, key in enumerate(packed):
        packed[index] = ((key & _MASK) << _SHIFT) | (key >> _SHIFT)
    packed.sort()
    by_parent = _split(packed)
    return by_child, by_parent


def _get():
    global _links
    if _links is None:
        with _lock:
            if _links is None:
                _links = _read() if os.path.exists(PATH) else ((array.array('q'), array.array('q')),) * 2
    return _links


def use_links(pairs):
    """Replace the links with `pairs` [(child, parent), ...], or put the file's
    back with None. For tests."""
    global _links
    with _lock:
        if pairs is None:
            _links = None
            return
        rows = sorted((int(c), int(p)) for c, p in pairs)
        by_child = (array.array('q', (c for c, _ in rows)), array.array('q', (p for _, p in rows)))
        rows.sort(key=lambda pair: (pair[1], pair[0]))
        by_parent = (array.array('q', (p for _, p in rows)), array.array('q', (c for c, _ in rows)))
        _links = (by_child, by_parent)


def _lookup(index, concept_id):
    keys, values = index
    try:
        key = int(str(concept_id).strip())
    except (TypeError, ValueError):
        return []
    start = bisect.bisect_left(keys, key)
    end = bisect.bisect_right(keys, key, start)
    return [str(values[i]) for i in range(start, end)]


def parents(concept_id):
    return _lookup(_get()[0], concept_id)


def children(concept_id):
    return _lookup(_get()[1], concept_id)


def ancestors_by_distance(concept_id, max_depth=MAX_DEPTH):
    """[[parents], [grandparents], ...]: each concept once, at its nearest
    distance, each level sorted so the walk is the same on every run."""
    seen = {str(concept_id).strip()}
    level = [str(concept_id).strip()]
    levels = []
    for _ in range(max_depth):
        nxt = sorted({p for c in level for p in parents(c)} - seen)
        if not nxt:
            break
        seen.update(nxt)
        levels.append(nxt)
        level = nxt
    return levels


def descendants_within(concept_id, max_depth=MAX_DEPTH):
    """Every concept up to `max_depth` steps below this one, not counting it."""
    start = str(concept_id).strip()
    seen = {start}
    level = [start]
    for _ in range(max_depth):
        nxt = {c for p in level for c in children(p)} - seen
        if not nxt:
            break
        seen.update(nxt)
        level = nxt
    seen.discard(start)
    return seen


def nearest_broader(concept_id, score, max_depth=MAX_DEPTH):
    """The nearest broader concept `score` likes: `score(concepts)` gets one
    level of ancestors at a time and returns {concept: weight} for the ones
    with something to offer. The first level with any wins; within it the
    highest weight, then the smallest id. None when nothing within
    `max_depth` steps has anything."""
    for level in ancestors_by_distance(concept_id, max_depth):
        weights = {c: w for c, w in (score(level) or {}).items() if w and w > 0}
        if weights:
            return sorted(weights.items(), key=lambda item: (-item[1], int(item[0])))[0][0]
    return None
