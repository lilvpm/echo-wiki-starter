"""Working memory: which notes a task needs, and how to find the rest.

Notes are findings and decisions that may not be in the wiki yet. There is no routing
table to maintain: everything used here (terms, workstreams, references between notes)
is derived from the stored text when a task launches, so a note saved a second ago is
found like any other. Pinning protects a note from retirement; it says nothing about
which tasks need it.

A launch gets, in this order:
 1. notes its objective names ("notes 508-520");
 2. later notes that refer to a chosen note (a correction travels with what it corrects);
 3. notes that clearly match the request, best first, up to a character budget.
Whatever was chosen but didn't fit, weaker matches and the owner's standing rules follow
as one-line openings. Nothing is dropped silently: the prompt says how many notes exist and
where all of them can be searched (export()).
"""
from __future__ import annotations

import collections
import functools
import json
import math
import os
import re
import tempfile
import time

from . import db
from .context import _STOP, search_query

OWNER_SOURCES = ('voice', 'cli', 'owner')
FILE = 'echo-notes.md'      # in runs/: readable by agents, denied to independent reviewers
FULL_CHARS = 8000           # ranked notes pasted in full ([knowledge].note_chars)
NAMED_CHARS = 16000         # notes the objective names, and their corrections
OPENINGS = 20               # one-line openings ([knowledge].note_openings)
# Scores grow with the logarithm of the collection (BM25's rarity weight), so thresholds
# are multiples of ln(notes). Calibrated Dec 16, 2026 on 20 independently labelled tasks.
FULL_SCORE, OPENING_SCORE, SEARCH_SCORE = 5.0, 3.4, .5
# A short request can't score that high however well a note fits: then this share of the
# best score its words could reach is enough.
FULL_SHARE, OPENING_SHARE = .5, .3

_WORDS_TO_SKIP = _STOP | set(
    '''all and any are but can for has its may new not one our out per the two was way who agent agents
    note notes game force current currently via include including confirmed approved decision direction
    request requested require required requires important public play player players build main keep exact
    explicit preserve verify verified original source local change changed changes update updated final
    separate fix fixed first three continue proceed finish investigate jan feb mar apr jun jul aug sep oct nov dec'''.split())
_REFERENCE = re.compile(r'(?:([A-Za-z]+)\s*)?#(\d{1,6}(?:[/–-]#?\d{1,6})*)\b')   # "task #7", "#581/583", "#573-575"
REVIEW_FOLLOW_UPS = 'non-blocking observations:'    # a reviewer's findings, saved by Echo
NAMED_WORK = 8              # workstreams named in an objective that get their own line
LINK_WEIGHT = 4             # sharing a rare workstream or PR is enough for an opening by itself
_NOTE_LIST = re.compile(r"\bnotes?\s*((?:#?\d{1,6}(?:\s*(?:,|and|&|/|\+|through|to|-|–)\s*)*)+)", re.I)
_RANGE = re.compile(r'#?(\d+)(?:\s*(?:-|–|through|to)\s*#?(\d+))?')
_STANDING = re.compile(r'\bstanding\b|\bapplies globally\b|\bfrom now on\b', re.I)
_NOT_TASKS = frozenset('pr approval restart issue batch update round attempt lease claim item point step'.split())


def _stem(word):
    for end in ('ings', 'ing', 'ied', 'ies', 'ed', 'es', 's'):
        if word.endswith(end) and len(word) - len(end) >= 3:
            return word[:-len(end)] + ('y' if end in ('ied', 'ies') else '')
    return word


@functools.lru_cache(maxsize=20000)
def terms(text):
    """{term: count}; numbers and references are handled separately."""
    words = re.findall(r'[a-z][a-z0-9]+', text.casefold().replace("'s", ''))
    return collections.Counter(_stem(w) for w in words if len(w) >= 3 and w not in _WORDS_TO_SKIP)


@functools.lru_cache(maxsize=20000)
def note_refs(text):
    """Note ids the text names as notes ("notes 508-520, 525", "superseding note #206")."""
    out = set()
    for match in _NOTE_LIST.finditer(text):
        for first, last in _RANGE.findall(match.group(1)):
            a, b = int(first), int(last or first)
            out.update(range(a, b + 1) if a <= b <= a + 100 else (a, b))
    return frozenset(out)


@functools.lru_cache(maxsize=20000)
def task_refs(text):
    """(task ids, pull request numbers) the text mentions."""
    tasks, prs = set(), set()
    for word, numbers in _REFERENCE.findall(_NOTE_LIST.sub(' ', text)):
        word, numbers = word.casefold(), [n for a, b in _RANGE.findall(numbers) for n in (
            range(int(a), int(b) + 1) if b and int(a) <= int(b) <= int(a) + 20 else [int(x) for x in (a, b) if x])]
        if word == 'pr':
            prs.update(numbers)
        elif word not in _NOT_TASKS:
            tasks.update(numbers)
    tasks.update(int(n) for n in re.findall(r'\btasks?\s*(\d{1,6})\b', text, re.I))
    return frozenset(tasks), frozenset(prs)


def parents(conn):
    return {r['id']: r['parent_id'] for r in conn.execute('SELECT id, parent_id FROM tasks')}


def _root(tree, task_id):
    while tree.get(task_id):
        task_id = tree[task_id]
    return task_id


def links(text, tree, task_id=None):
    """Workstreams and PRs a text belongs to: naming any step links to its whole workstream."""
    tasks, prs = task_refs(text)
    out = {f'#{_root(tree, t)}' for t in tasks if t in tree} | {f'PR #{n}' for n in prs}
    if task_id in tree:
        out.add(f'#{_root(tree, task_id)}')
    return out


def standing(note):
    """An owner rule meant to outlast its conversation, not yet moved into permanent docs."""
    return note['source'] in OWNER_SOURCES and bool(_STANDING.search(note['text']))


def automatic(note):
    """Echo's own notice (an alert, a merge result), not something a person or agent wrote.
    Echo also saves reviewers' follow-ups; those are findings like any other."""
    return note['source'] == 'echo' and not note['pinned'] and REVIEW_FOLLOW_UPS not in note['text']


def rank(notes, query, tree, own=()):
    """({id: score}, best): BM25 over words, plus shared workstreams/PRs, newer first when close;
    best is what a note using every word of the query once would score. Both in units of ln(n)."""
    if not notes:
        return {}, 0.0
    wanted, n = terms(query), len(notes)
    own = links(query, tree) | set(own)
    counts = {x['id']: terms(x['text']) for x in notes}
    linked = {x['id']: links(x['text'], tree, x['task_id']) for x in notes}
    with_word = collections.Counter(w for c in counts.values() for w in c)
    with_link = collections.Counter(x for c in linked.values() for x in c)
    lengths = {i: sum(c.values()) for i, c in counts.items()}
    mean = sum(lengths.values()) / n or 1
    rarity = lambda seen: math.log(1 + (n - seen + .5) / (seen + .5))
    newest, unit, out = max(x['created_at'] for x in notes), max(1.0, math.log(1 + n)), {}
    for note in notes:
        i, score = note['id'], 0.0
        for word in wanted.keys() & counts[i].keys():
            seen = counts[i][word]
            score += rarity(with_word[word]) * seen * 2.2 / (seen + 1.2 * (.3 + .7 * lengths[i] / mean))
        score += LINK_WEIGHT * sum(rarity(with_link[x]) for x in own & linked[i])
        out[i] = score * (1 + .6 * math.exp(-(newest - note['created_at']) / (5 * 86400))) / unit
    # A word no note uses (often just a verb) counts half: it says little about the topic.
    return out, sum(rarity(with_word[w]) * (1 if with_word[w] else .5) for w in wanted) / unit


def _corrections(chosen, notes):
    """Notes newer than a chosen one that name it as a note; transitive, also through corrections
    that were retired since (the document or reason in their label is where to look)."""
    found, frontier = {}, dict(chosen)
    while frontier:
        step = {}
        for note in notes:
            if note['id'] in chosen or note['id'] in found:
                continue
            hit = next((i for i in frontier if note['id'] > i and i in note_refs(note['text'])), None)
            if hit:
                step[note['id']] = note
                found[note['id']] = (note, f'refers to note #{hit}')
        frontier = step
    return [found[i] for i in sorted(found, reverse=True)]


def read_notes(conn):
    """Every note with its state, newest first, as of one moment: a digest may be applied or undone
    while a prompt is being built."""
    return [dict(r) for r in conn.execute('SELECT * FROM note_view ORDER BY id DESC')]


def select(conn, task, objective, seen=(), chars=FULL_CHARS, openings=OPENINGS, owed=(), notes=None):
    """(full, short, live): [(note, why)] pasted in full, [(note, why)] as openings, live count.
    seen: ids this session read before; owed: those of them it must get again.
    notes: read_notes(), when the caller looks at their state too."""
    notes = read_notes(conn) if notes is None else notes
    live = [n for n in notes if not n['state']]
    by_id = {n['id']: n for n in notes}
    tree = parents(conn)
    query = search_query(objective, 10 ** 6)
    # Only a follow-up links to its own workstream by itself: a first step has no earlier notes.
    own = links('', tree, task['id']) if task['parent_id'] or task['resume_session'] else set()
    scores, best = rank(live, query, tree, own)
    enough = max(SEARCH_SCORE, min(FULL_SCORE, FULL_SHARE * best))
    some = max(SEARCH_SCORE, min(OPENING_SCORE, OPENING_SHARE * best))
    ranked = sorted(live, key=lambda n: (-scores[n['id']], -n['id']))

    named = [(by_id[i], 'named in your objective') for i in sorted(note_refs(query), reverse=True) if i in by_id]
    sure = named + _corrections({n['id']: n for n, _ in named}, notes)
    full, short, used, taken, have = [], [], 0, set(), set(seen) - set(owed)

    def place(note, why, limit):
        nonlocal used
        if note['id'] in taken:
            return
        taken.add(note['id'])
        # A named note the session still has isn't sent again: it takes no room from the others.
        size = 0 if limit == NAMED_CHARS and note['id'] in have else len(note['text'])
        if note['state'] and why.startswith('refers to'):
            short.append((note, why))       # documented (its label says where) or finished
        elif used + size <= limit:
            used += size
            full.append((note, why))
        else:
            short.append((note, why))

    for note, why in sure:
        place(note, why, NAMED_CHARS)
    limit = max(chars, min(used + chars // 2, NAMED_CHARS + chars // 2))
    # A collection that fits the budget whole needs no choosing (and is too small to rank).
    few = sum(len(n['text']) for n in live) <= chars
    wanted, linked_to = terms(query), own | links(query, tree)
    def fits(n):      # one shared word out of several is a coincidence, not a topic
        return (scores[n['id']] >= enough and not automatic(n) and
                (len(wanted) <= 2 or len(wanted.keys() & terms(n['text']).keys()) >= 2
                 or bool(linked_to & links(n['text'], tree, n['task_id']))))
    strong = [n for n in ranked if few or fits(n)]
    for note in strong:
        if note['id'] in taken or used + len(note['text']) > limit:
            continue          # it stays a candidate for an opening below
        place(note, '', limit)
        for later, why in _corrections({note['id']: note}, notes):
            place(later, why, limit)
    # A note delivered earlier in this session may have been corrected since.
    for later, why in _corrections({i: by_id[i] for i in seen if i in by_id}, notes):
        place(later, why, limit)
    # "#502" alone may mean a task or a note: offer the note if it is at all on topic.
    for i in sorted(task_refs(query)[0] & by_id.keys() - taken):
        if not automatic(by_id[i]) and scores.get(i, 0) >= some / 2:
            short.append((by_id[i], 'same number as a task in your objective; use it only if it fits' if i in tree
                          else 'its number is in your objective'))
            taken.add(i)
    # Echo's own notices matter only for a pull request the request is about.
    reviews = {x for x in linked_to if x.startswith('PR')}
    short += [(n, '') for n in ranked if n['id'] not in taken and scores[n['id']] >= some and not (
        automatic(n) and not reviews & links(n['text'], tree, n['task_id']))][:openings]
    taken |= {n['id'] for n, _ in short}
    if own:     # a reopened workstream still sees what it wrote before those notes were retired
        short += [(n, '') for n in notes if n['state'] and n['id'] not in taken and not automatic(n)
                  and own & links('', tree, n['task_id'])][:openings]
        taken |= {n['id'] for n, _ in short}
    short += [(n, "owner's standing rule") for n in live if n['id'] not in taken and standing(n)]
    return full, short, len(live)


def named_work(conn, task, objective):
    """One line per other workstream the objective names: what it was, where it stands, and what its
    last finished step reported. Objectives say "#581" for tasks, and notes have numbers too.
    Not reviews: a fix request names its reviewer and already quotes the findings."""
    tree = parents(conn)
    reviews = {r['id'] for r in conn.execute("SELECT id FROM tasks WHERE source='automerge-review'")}
    own, named = _root(tree, task['id']), {}
    for i in sorted(task_refs(search_query(objective, 10 ** 6))[0]):
        if i in tree and i not in reviews and i < task['id'] and _root(tree, i) != own:
            named.setdefault(_root(tree, i), []).append(i)
    cut = lambda text, size: text if len(text) <= size else text[:size].rsplit(' ', 1)[0] + ' …'
    out = []
    for root, ids in list(named.items())[:NAMED_WORK]:
        steps = db.workstream(conn, root)
        first, last = next(s for s in steps if s['id'] == ids[0]), steps[-1]
        told = next((s for s in reversed(steps) if s['result_summary']), None)
        later = f"; latest step #{last['id']} {last['status']}" if last['id'] not in ids else ''
        states = ', '.join(f"#{s['id']} {s['status']}" for s in steps if s['id'] in ids)
        out.append(f"- task {states}{later}: {cut(search_query(first['objective'], 10 ** 6), 160)}"
                   + (f" | #{told['id']} reported: {cut(' '.join(told['result_summary'].split()), 320)}" if told else ''))
    if len(named) > NAMED_WORK:
        out.append('- also named: ' + ', '.join(f'#{i}' for ids in list(named.values())[NAMED_WORK:] for i in ids))
    return out


def label(note):
    when = time.strftime('%b %d', time.localtime(note['created_at']))
    state = ''
    if note['state']:
        state = f"; {note['state']}" + (f" in {note['doc']}" if note['doc'] else f": {note['reason']}")
    return f"#{note['id']} | {when} ({note['source']}{', pinned' if note['pinned'] else ''}{state})"


def opening(note, size=170):
    text = note['text']
    return text if len(text) <= size else text[:size].rsplit(' ', 1)[0] + ' …'


def search(conn, query, limit=10, retired=True):
    """[(score, note)] for a person or the voice assistant: ids first, then relevance."""
    notes = [dict(r) for r in conn.execute('SELECT * FROM note_view' + ('' if retired else ' WHERE state IS NULL'))]
    wanted = note_refs(query) | {int(x) for x in re.findall(r'^\s*#?(\d{1,6})\s*$', query)}
    scores, _ = rank(notes, query, parents(conn))
    hits = [(99.0 if n['id'] in wanted else scores[n['id']], n) for n in notes]
    return sorted((h for h in hits if h[0] > SEARCH_SCORE), key=lambda h: (-h[0], -h[1]['id']))[:limit]


def export(cfg, conn):
    """Every note, one per line, for grep: sandboxed agents can't open the database.
    Rewritten only when a note changed. Returns its path."""
    path = cfg.logs_dir / FILE
    mark = conn.execute("SELECT COUNT(*)||'.'||COALESCE(MAX(id),0)||'.'||COALESCE(SUM(pinned),0)||'.'||"
                        '(SELECT COUNT(*) FROM note_decisions) FROM notes').fetchone()[0]
    head = f'# Echo working notes, one per line, newest first [{mark}]'
    try:
        with path.open(encoding='utf-8') as f:
            if f.readline().rstrip('\n') == head:
                return path
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f'.{FILE}.', dir=path.parent)   # launches may run side by side
    with os.fdopen(fd, 'w', encoding='utf-8') as out:
        out.write(head + '\n# Evidence, not permission. "live" notes are current working memory; documented '
                  'and historical notes are kept for reference.\n')
        for n in conn.execute('SELECT * FROM note_view ORDER BY id DESC'):
            n = dict(n)
            step = f" | task #{n['task_id']}" if n['task_id'] else ''
            out.write(f"{label(n)} | {n['state'] or 'live'}{step} | {n['text']}\n")
    os.replace(temporary, path)
    return export(cfg, conn)     # a slower export may just have replaced a newer one: check again
