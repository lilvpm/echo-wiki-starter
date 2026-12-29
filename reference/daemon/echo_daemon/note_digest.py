"""From working memory to permanent knowledge.

A digest is a JSON file in the wiki (wiki/_meta/note-digests/) that says, note by note, where
its content now lives. A librarian task writes it in the same pull request as the wiki
changes it describes, so one independent review covers both. Echo reads digests, and the
documents they cite, only from the approved Git commit, and retires only notes that still
match. An unfinished, rejected or failed digest therefore changes nothing: its notes stay
live and come up again.

Notes are never changed or deleted. Decisions are appended to note_decisions, and a note's
state is its newest decision that wasn't revoked (the note_view view). Undoing a digest
revokes its decisions, so whatever held before holds again.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import shlex
import sqlite3
import subprocess
import time
import tomllib
import uuid
from pathlib import Path, PurePosixPath

from . import budget, db, working_notes
from .config import expand

log = logging.getLogger('echod')

VERSION = 1
FOLDER = 'wiki/_meta/note-digests'
SOURCE = 'note-digest'
DECISIONS = {
    'documented': '"doc" (a page, rule or skill) says everything in it that still holds, and where later '
                  'notes changed it, what holds now: retire it',
    'historical': 'a finished status, test result or used authorization that nobody needs to act on: retire it',
}
KEEP = 'keep'               # in a draft; the finished file lists these ids under "kept", without text
AUTOMATIC_DAYS = 14
REVIEW_AGAIN_DAYS = 30      # a kept note is looked at again after this long
SETTLE_SECONDS = 86400      # the newest notes are still being talked about
FORCE_DOCS = 'CodexAssistance'      # the only Force folder a digest may cite ("force:CodexAssistance/X.md")
# The only places that can take over a standing owner rule, because prompts carry their text: the
# principles for every agent, and a workspace's rules for its own tasks. (Of a skill, a prompt
# shows one line, and only in workspaces that list it.)
PRINCIPLES, RULES = INSTRUCTIONS = ('daemon/echo_daemon/context.py', 'daemon/config/echo.toml')
LINES = {'doc': 300, 'reason': 300, 'later': 1000}      # one-line fields and their longest length

# Notes are private; digests are committed. Better to keep a harmless note live than publish a key.
_SENSITIVE = re.compile(
    r'-----BEGIN|\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{12,}|\bgh[pousr]_\w{16,}|\bgithub_pat_\w{16,}|\bxox[a-z]-\S{8,}|'
    r'\bAKIA[A-Z0-9]{12,}|\beyJ[\w-]{16,}|\b(?:Bearer|Basic)\s+(?=\S*[\d=+/])\S{12,}|://[^\s/:@]+:[^\s/@]+@|hooks\.slack\.com/\S|'
    r'[?&/](?:token|key|secret|auth|sig)[=/][\w-]{8,}|\bpass(?:word|phrase|code)s?\b["\']?\s*(?:[:=]|\bis\b)\s*\S{6,}|'
    r'\b(?:token|secret|api[ _-]?key)\b\s+(?=\S*\d)(?=\S*[A-Za-z])[\w-]{16,}|'
    r'\b(?:pass(?:word|phrase|code)|secret|token|api[ _-]?key|credential)s?\b["\']?\s*(?:[:=]|\bis\b)\s*["\']?(?=\S*[\d_-])\S{8,}', re.I)
_LONG = re.compile(r'[A-Za-z0-9_+=-]{32,}')


def sensitive(text: str) -> bool:
    """Does this look like it carries a credential? Hashes (hex only) and dated folder names are fine."""
    return bool(_SENSITIVE.search(text)) or any(
        not re.fullmatch(r'[0-9a-fA-F-]+', word) and not re.search(r'20\d\d-?\d\d-?\d\d', word) and len(re.findall(r'\d', word)) >= 4
        and re.search(r'[a-z]', word) and re.search(r'[A-Z]', word) for word in _LONG.findall(text))


@contextlib.contextmanager
def _write(conn):
    """One transaction: what is checked inside it is still true when it is written."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise


# ------------------------------------------------------------------ the file
def _id(value) -> bool:
    return type(value) is int and 0 < value < 2 ** 53


def _text(value) -> bool:
    try:
        return isinstance(value, str) and len(value.encode('utf-8')) <= 20000
    except UnicodeEncodeError:
        return False


def problems(data) -> list[str]:
    """What is wrong with a digest, without needing the database (also: python3 -m
    echo_daemon.note_digest FILE, for the librarian and the reviewer)."""
    if not isinstance(data, dict) or data.get('version') != VERSION or not isinstance(data.get('notes'), list):
        return [f'a digest is an object with "version": {VERSION} and a "notes" list']
    kept = data.get('kept', [])
    if not isinstance(kept, list) or not all(map(_id, kept)):
        return ['"kept" must be a list of note ids']
    out, seen = [], set(kept)
    for n, item in enumerate(data['notes']):
        if not isinstance(item, dict) or not _id(item.get('id')) or not _text(item.get('text')):
            out.append(f'entry {n}: needs a numeric "id" and the note\'s "text"')
            continue
        where, decision = f"note #{item['id']}", item.get('decision')
        if item['id'] in seen:
            out.append(f'{where}: listed twice')
        seen.add(item['id'])
        if not isinstance(decision, str) or decision not in DECISIONS:
            out.append(f"{where}: decision must be one of {', '.join(DECISIONS)}; a note to keep goes in \"kept\"")
        elif type(item.get('after', 0)) is not int or not all(
                _text(item.get(k, '')) and len(item.get(k, '')) <= size and item.get(k, '').isprintable() for k, size in LINES.items()):
            out.append(f'{where}: "after" must be a number, and these one line each, at most '
                       + ', '.join(f'"{k}" {size}' for k, size in LINES.items()) + ' characters')
        elif not item.get(needed := 'doc' if decision == 'documented' else 'reason', '').strip():
            out.append(f'{where}: {decision} needs "{needed}"')
        elif not item.get('later', '').strip():
            out.append(f'{where}: needs "later": the later notes you checked (#ID) and what each changes, or "none"')
        elif sensitive(json.dumps(item, ensure_ascii=False)):
            out.append(f'{where}: looks like it carries a credential; keep it (its text must not be published)')
    if not out and sensitive(json.dumps(data, ensure_ascii=False)):
        out.append('the file looks like it carries a credential')
    return out


def fill(data: dict, batch: list[dict]) -> tuple[dict, list[str]]:
    """Complete a draft ({id, decision, ...} per note) from the batch it was made for: quote retired
    notes exactly with the state they were prepared in, and list kept notes by id only. A note that
    can't be published is kept. Also returns what the draft must still change."""
    if not (isinstance(data, dict) and all(isinstance(data.get(k, []), list) for k in ('notes', 'kept'))
            and all(isinstance(i, dict) and _id(i.get('id')) for i in data.get('notes', [])) and all(map(_id, data.get('kept', [])))):
        return data, ['a draft is {"version": 1, "notes": [{"id": 12, "decision": ...}, ...]}, with numeric ids']
    known, notes, kept, wrong = {n['id']: n for n in batch}, [], set(data.get('kept', [])), []
    if missing := known.keys() - kept - {i['id'] for i in data.get('notes', [])}:
        wrong.append('no decision for ' + ', '.join(f'#{i}' for i in sorted(missing)) + ' (when in doubt: keep)')
    if strangers := kept - known.keys():
        wrong.append('kept, but not in this batch: ' + ', '.join(f'#{i}' for i in sorted(strangers)))
    for item in data.get('notes', []):
        note = known.get(item['id'])
        if not note:
            wrong.append(f"note #{item['id']}: not in this batch; leave it out. It stays live and gets its own decision "
                         'later. Name it in "later" of the notes it changes')
        elif item.get('decision') == KEEP or sensitive(note['text']):
            kept.add(item['id'])
        else:
            notes.append({'id': item['id'], 'text': note['text'], **({'after': note['after']} if note.get('after') else {}),
                          **{k: item[k] for k in ('decision', *LINES) if item.get(k)}})
            if skipped := {n['id'] for n in note.get('later', [])} - _ids(item.get('later')):
                wrong.append(f"note #{item['id']}: \"later\" doesn't say what these change: "
                             + ', '.join(f'#{i}' for i in sorted(skipped)))
    return {'version': VERSION, 'notes': notes, 'kept': sorted(kept)}, wrong


def _ids(text) -> set[int]:
    return {int(i) for i in re.findall(r'#(\d{1,9})\b', text if isinstance(text, str) else '')}


class Files:
    """Documents of a working copy (while a digest is being written). Links are not followed."""
    def __init__(self, root):
        self.root = Path(root)

    def read(self, rel: str) -> bytes | None:
        path = self.root / rel
        try:
            if path.resolve(strict=True) != self.root.resolve() / rel or not path.is_file():
                return None
            return path.read_bytes()
        except (OSError, ValueError):
            return None


class Approved:
    """Documents of the approved commit, read from Git: nothing lying around in a folder counts."""
    def __init__(self, cfg):
        wiki = cfg.raw.get('wiki', {})
        self.repo = expand(wiki['repo'])
        self.commit = self._git('rev-parse', '--verify', wiki.get('ref', 'origin/main') + '^{commit}').decode().strip()

    def _git(self, *args) -> bytes:
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, timeout=60, capture_output=True).stdout

    def files(self, folder: str) -> list[str]:
        """Regular files under a folder (or the file itself); never links or submodules."""
        rows = self._git('ls-tree', '-r', '-z', '--full-tree', self.commit, '--', f':(literal){folder}').decode('utf-8', 'replace').split('\0')
        return [name for meta, _, name in (r.partition('\t') for r in rows if r) if meta.split()[0] in ('100644', '100755')]

    def read(self, rel: str) -> bytes | None:
        return self._git('cat-file', 'blob', f'{self.commit}:{rel}') if rel in self.files(rel) else None


# As this process started with it: a checkout can be pulled without a restart.
RUNNING = Path(__file__).with_name('context.py').read_bytes()


def _in_use(cfg, home: str, approved: bytes | None) -> bool:
    """Do this Echo's prompts carry the approved text? For rules, what counts is the configuration
    that was loaded, which may be another file (--config, ECHO_CONFIG)."""
    if home == PRINCIPLES:
        return approved == RUNNING
    rules = lambda raw: {name: ws.get('rules') for name, ws in raw['workspaces'].items()}
    try:
        return rules(tomllib.loads((approved or b'').decode('utf-8'))) == rules(cfg.raw)
    except (ValueError, KeyError, AttributeError):
        return False


def doc_missing(cfg, doc: str, source) -> str | None:
    """Why a named document doesn't count as a home, or None. "path#heading" must have the heading."""
    rel, _, heading = doc.partition('#')
    if rel.startswith('force:'):
        rel, workspace = rel.removeprefix('force:'), cfg.raw.get('workspaces', {}).get('force_readonly')
        source = Files(expand(workspace['path'])) if workspace else None
        if PurePosixPath(rel).parts[:1] != (FORCE_DOCS,) or not rel.endswith('.md'):
            return f'{doc}: only {FORCE_DOCS}/*.md counts in Force'
    path = PurePosixPath(rel)
    if not source or not rel or path.is_absolute() or '..' in path.parts or str(path) != rel:
        return f'{doc}: not a path inside the repo (or force:{FORCE_DOCS}/X.md)'
    try:
        text = (source.read(rel) or b'').decode('utf-8')
    except UnicodeDecodeError:
        text = ''
    if not text.strip():
        return f'{doc}: no such document'
    plain = lambda s: re.sub(r'[\W_]+', ' ', s.casefold()).strip()
    if '#' in doc and not plain(heading):
        return f'{doc}: name a heading, or leave out the "#"'
    if heading and not any(plain(heading) in plain(line) for line in text.splitlines() if line.startswith('#')):
        return f'{doc}: no heading "{heading}"'
    return None


# ------------------------------------------------------------------ applying
def _pull_requests(conn):
    """Pull requests whose newest run isn't finished."""
    return conn.execute("SELECT * FROM merges WHERE id IN (SELECT MAX(id) FROM merges GROUP BY pr) "
                        "AND state NOT IN ('merged','abandoned','closed')").fetchall()


def unresolved(conn) -> dict:
    """{workstream root or "PR #N": why} for work that isn't settled: running, queued, or waiting
    on the owner by the briefing's rule (safety stops and approvals always; an ordinary question
    for two weeks). A pull request counts while the pipeline works on it or waits for the merge
    authorization; one handed back to the owner keeps that state even when they close it on GitHub,
    so it counts for two weeks. Older ones don't block a digest, but evidence() names them."""
    tree, recent = working_notes.parents(conn), time.time() - AUTOMATIC_DAYS * 86400
    out = {f"PR #{m['pr']}": m['state'] for m in _pull_requests(conn)
           if m['state'] != 'needs_owner' or m['updated_at'] > recent}
    for task, why in db.waiting_on_owner(conn, since=recent):
        out[working_notes._root(tree, task['id'])] = why
    marks = ','.join('?' * len(db.TERMINAL))
    for row in conn.execute(f'SELECT id, status FROM tasks WHERE status NOT IN ({marks})', tuple(db.TERMINAL)):
        out[working_notes._root(tree, row['id'])] = f"#{row['id']} is {row['status']}"
    return out


def _open_work(note, open_roots, tree) -> str | None:
    """Unresolved work the note belongs to or mentions."""
    tasks, prs = working_notes.task_refs(note['text'])
    for root in sorted({working_notes._root(tree, t) for t in {note['task_id'], *tasks} if t in tree}):
        if root in open_roots:
            return f'workstream #{root} is unresolved ({open_roots[root][:120]})'
    return next((f'PR #{n} is {open_roots[f"PR #{n}"]}' for n in sorted(prs) if f'PR #{n}' in open_roots), None)


def _append(conn, note_id, actor, decision, path=None, revokes=None, **fields):
    conn.execute('INSERT INTO note_decisions(note_id, ts, actor, path, decision, revokes, doc, reason) '
                 'VALUES (?,?,?,?,?,?,?,?)', (note_id, time.time(), actor, path, decision, revokes,
                                           fields.get('doc'), fields.get('reason')))


def _effective(conn, where='1', args=()):
    """Decisions nobody revoked."""
    return conn.execute("SELECT * FROM note_decisions d WHERE decision NOT IN ('keep','revoke') AND NOT EXISTS "
                        f'(SELECT 1 FROM note_decisions r WHERE r.revokes=d.id) AND {where} ORDER BY id', args).fetchall()


def last_change(conn, note_id, path=None) -> int:
    """The note's newest decision or revocation (0: none), leaving out those of one digest."""
    return conn.execute("SELECT COALESCE(MAX(id),0) FROM note_decisions WHERE note_id=? AND decision!='keep' "
                        'AND (path IS NULL OR path IS NOT ?)', (note_id, path)).fetchone()[0]


def _refusal(cfg, conn, item, path, open_roots, tree, source, live) -> str | None:
    note = conn.execute('SELECT * FROM notes WHERE id=?', (item['id'],)).fetchone()
    if not note:
        return 'no such note'
    if note['text'] != item['text']:
        return 'the text differs from the stored note'
    if last_change(conn, note['id'], path) != item.get('after', 0):
        return 'its state changed after this digest was prepared'
    if working_notes.standing(note):
        # Every agent sees a standing rule's opening; nobody is sent a wiki page, a README or a skill.
        home = item['doc'].partition('#')[0] if item['decision'] == 'documented' else None
        if home not in INSTRUCTIONS:
            return f"a standing rule stays live until prompts carry it ({' or '.join(INSTRUCTIONS)})"
        if not _in_use(cfg, home, source.read(home)):
            return f'a standing rule stays live until Echo runs the approved {home} (restart pending, or another configuration is loaded)'
    if missed := [n['id'] for n in live if n['id'] > note['id'] and note['id'] in working_notes.note_refs(n['text'])
                  and n['id'] not in _ids(item['later'])]:
        return f'note #{missed[0]} names it and the digest does not say what that changes'
    if item.get('doc') and (why := doc_missing(cfg, item['doc'], source)):
        return why
    return _open_work(note, open_roots, tree)


def apply(cfg, conn, path: str, raw: bytes, source) -> dict:
    """Apply one approved digest, all or nothing for the file, refusing single notes that no
    longer qualify (they stay as they are). Returns and records what happened."""
    try:
        data = json.loads(raw)
        wrong = problems(data)
    except (ValueError, RecursionError) as error:
        wrong = [f'unreadable: {error}']
    result = {'retired': [], 'kept': [], 'refused': []}
    with _write(conn):
        if wrong:
            result['invalid'] = wrong[:10]
        else:
            # A corrected file replaces what its earlier version decided.
            for old in _effective(conn, 'd.path=?', (path,)):
                _append(conn, old['note_id'], f'digest {path}', 'revoke', path, old['id'])
            open_roots, tree = unresolved(conn), working_notes.parents(conn)
            live = [n for n in conn.execute('SELECT * FROM note_view WHERE state IS NULL') if not working_notes.automatic(n)]
            for item in data['notes']:
                if why := _refusal(cfg, conn, item, path, open_roots, tree, source, live):
                    result['refused'].append({'id': item['id'], 'why': why})
                    continue
                _append(conn, item['id'], f'digest {path}', item['decision'], path, doc=item.get('doc') or None,
                        reason=item.get('reason') or None)
                result['retired'].append(item['id'])
            for i in data.get('kept', []):
                if conn.execute('SELECT 1 FROM notes WHERE id=?', (i,)).fetchone():
                    _append(conn, i, f'digest {path}', KEEP, path)
                    result['kept'].append(i)
        _record(conn, path, raw, result)
    return result


def _record(conn, path, raw, result):
    conn.execute('INSERT INTO note_digests VALUES (?,?,?,?) ON CONFLICT(path) DO UPDATE SET '
                 'sha256=excluded.sha256, applied_at=excluded.applied_at, result=excluded.result',
                 (path, hashlib.sha256(raw).hexdigest(), time.time(), json.dumps(result)))


def pending(conn, source) -> list[tuple[str, bytes]]:
    """Approved digests not applied yet (or corrected since), oldest name first."""
    done = {r['path']: r['sha256'] for r in conn.execute('SELECT path, sha256 FROM note_digests')}
    files = [(name, source.read(name)) for name in sorted(source.files(FOLDER)) if name.endswith('.json') and '\ufffd' not in name]
    return [(name, raw) for name, raw in files if done.get(name) != hashlib.sha256(raw).hexdigest()]


def approved(cfg):
    """The approved commit, or None when there is no wiki repo to read."""
    try:
        return Approved(cfg)
    except (KeyError, OSError, subprocess.SubprocessError) as error:
        log.warning('note digests: approved wiki unavailable: %s', error)
        return None


def apply_pending(cfg, conn, source) -> dict:
    out = {}
    for name, raw in pending(conn, source):
        try:
            result = apply(cfg, conn, name, raw, source)
        except (subprocess.SubprocessError, OSError, sqlite3.OperationalError):
            raise                       # Git or the database was unavailable: try again next time
        except Exception as error:      # noqa: BLE001 - one bad file must not stop the others
            log.exception('note digest %s could not be applied', name)
            result = {'retired': [], 'kept': [], 'refused': [], 'invalid': [f'{type(error).__name__}: {error}'[:300]]}
            with _write(conn):
                _record(conn, name, raw, result)
        out[name] = result
        log.info('note digest %s: %d retired, %d kept, %d refused%s', name, *(
            len(result[k]) for k in ('retired', 'kept', 'refused')),
                 f"; INVALID {result['invalid'][0]}" if 'invalid' in result else '')
    return out


def _revoke(conn, rows, actor) -> list[int]:
    for row in rows:
        _append(conn, row['note_id'], actor, 'revoke', revokes=row['id'])
    return sorted({row['note_id'] for row in rows})


def restore(conn, note_ids, actor='owner') -> list[int]:
    """Make notes live and whole again, whatever digests said."""
    with _write(conn):
        return _revoke(conn, [r for i in note_ids for r in _effective(conn, 'd.note_id=?', (i,))], actor)


def undo(conn, path: str, actor='owner') -> list[int]:
    """Revoke what a digest decided; each note returns to its other decisions. The digest stays
    recorded as applied, so it isn't applied again."""
    with _write(conn):
        return _revoke(conn, _effective(conn, 'd.path=?', (path,)), f'{actor} (undo {path})')


def expire_automatic(conn, days=AUTOMATIC_DAYS) -> int:
    """Echo's own notices ("PR #7 merged") need no reading to retire: after `days`, once their
    workstream is settled. Notes a person, agent or reviewer wrote never expire by age."""
    n = 0
    with _write(conn):
        open_roots, tree = unresolved(conn), working_notes.parents(conn)
        for note in conn.execute("SELECT * FROM note_view WHERE state IS NULL AND source='echo' AND created_at<?",
                                 (time.time() - days * 86400,)).fetchall():
            if working_notes.automatic(note) and not last_change(conn, note['id']) and not _open_work(note, open_roots, tree):
                _append(conn, note['id'], 'age', 'historical', reason='automatic notice')
                n += 1
    return n


# ------------------------------------------------------------------ preparing a digest
def candidates(conn, limit=None) -> list[dict]:
    """Live notes ready for a decision, oldest first: written by people or agents, settled for a
    day, their workstream resolved, publishable, and not looked at in the last month."""
    open_roots, tree, now, out = unresolved(conn), working_notes.parents(conn), time.time(), []
    for note in conn.execute('SELECT * FROM note_view n WHERE state IS NULL AND created_at<? AND NOT EXISTS '
                             '(SELECT 1 FROM note_decisions d WHERE d.note_id=n.id AND d.ts>?) ORDER BY id',
                             (now - SETTLE_SECONDS, now - REVIEW_AGAIN_DAYS * 86400)):
        if working_notes.automatic(note) or sensitive(note['text']) or _open_work(note, open_roots, tree):
            continue
        out.append(dict(note))
        if limit and len(out) >= limit:
            break
    return out


def evidence(conn, note, tree) -> list[str]:
    """What Echo's records say became of the work a note mentions: facts, not inferences."""
    out = []
    tasks, prs = working_notes.task_refs(note['text'])
    roots = sorted({working_notes._root(tree, t) for t in {*tasks, note['task_id']} if t in tree})
    for root in roots[:6]:
        steps = db.workstream(conn, root)
        facts = [f'workstream #{root}: last step #{steps[-1]["id"]} {steps[-1]["status"]}']
        waiting = [why for why in (db.attention(conn, s) for s in steps) if why]
        if waiting:
            facts.append(f'STILL OPEN: {waiting[-1][:160]}')
        done = conn.execute("SELECT COUNT(*) n, MAX(created_at) t FROM asset_integrations WHERE root_task=? "
                            "AND state='done'", (root,)).fetchone()
        if done['n']:
            facts.append(f"{done['n']} batches copied into the main Force project, last "
                         + time.strftime('%b %d', time.localtime(done['t'])))
        for entry in conn.execute("SELECT proposed FROM doc_updates WHERE root_task=? AND mode='entry' AND "
                                  "status='applied' ORDER BY id DESC LIMIT 3", (root,)):
            facts.append('changelog entry: ' + (entry['proposed'] or '').strip().splitlines()[0].lstrip('# ')[:120])
        marks = ','.join('?' * len(steps))
        for m in conn.execute(f'SELECT pr, state FROM merges WHERE author_task IN ({marks}) ORDER BY id',
                              [s['id'] for s in steps]):
            facts.append(f"PR #{m['pr']} {m['state']}")
        out.append('; '.join(facts))
    for pr in sorted(prs)[:6]:
        m = conn.execute('SELECT state FROM merges WHERE pr=? ORDER BY id DESC LIMIT 1', (pr,)).fetchone()
        if m:
            out.append(f"PR #{pr} {m['state']}")
    return out


def later_notes(note, notes, tree, limit=8) -> list[dict]:
    """Newer live notes that name this one (all of them) or are about the same thing: what may have
    changed it. The digest must say what each one changes."""
    newer = [n for n in notes if n['id'] > note['id'] and not working_notes.automatic(n)]
    scores, best = working_notes.rank(newer, note['text'], tree)
    enough = min(working_notes.OPENING_SCORE, working_notes.OPENING_SHARE * best)
    named = {n['id'] for n in newer if note['id'] in working_notes.note_refs(n['text'])}
    close = sorted((n for n in newer if n['id'] in named or scores[n['id']] >= enough),
                   key=lambda n: (n['id'] not in named, -scores[n['id']]))
    return [{'id': n['id'], 'opening': f"{working_notes.label(n)}: {working_notes.opening(n)}"}
            for n in close[:max(limit, len(named))]]


def releases(cfg) -> dict | None:
    """What is live and what still waits for a release, from the game's own records: the served
    build's manifest, and the changelog, where a release marks its entries "(published ...)"."""
    conf = cfg.raw.get('releases', {})
    if not conf:
        return None
    try:
        text = expand(conf['changelog']).read_text(encoding='utf-8')
        served = json.loads(expand(conf['manifest']).read_text(encoding='utf-8'))['id']
    except (OSError, ValueError, KeyError, TypeError):
        return None
    entries = [(m.group(1), m.end()) for m in re.finditer(r'^## (.+)$', text, re.M)]
    waiting, recorded = [], False
    for n, (title, start) in enumerate(entries):
        body = text[start:entries[n + 1][1] - len(entries[n + 1][0]) - 3 if n + 1 < len(entries) else len(text)]
        if re.search(r'`[0-9a-f]{8,}`', body) and re.search(r'\b(live|release)\b', title, re.I):
            recorded = served[:8] in body
            break       # entries below the newest recorded release belong to it or to earlier ones
        if not re.search(r'\(published\b|\(live\b', title, re.I):
            waiting.append(title)
    return {'served_build': served, 'recorded_in_changelog': recorded, 'unreleased_entries': waiting}


OBJECTIVE = """Move settled working notes into permanent documentation (automatic batch; {count} notes).

Follow the librarian skill's "Note digest" section. The notes, with what Echo's records say
became of the work they mention, are in {source}. For each note decide where its lasting
content lives, update the wiki where something is missing, and write the digest file
{target} with every note's decision. Complete and check it with
(cd daemon && python3 -m echo_daemon.note_digest ../{target} --fill {batch}).
{releases}{growth}
Only use evidence you can point to. When a note's status is unclear, proposed, disputed or
waiting for the owner, its decision is "keep": notes stay live at no cost, while a wrong
retirement hides something from later agents."""


def _batches(conn, limit):
    """The newest digest workstreams: (first step, digest path)."""
    return [(r, json.loads(r['detail'])['path'] if r['detail'] else None) for r in conn.execute(
        "SELECT t.*, (SELECT detail FROM events e WHERE e.task_id=t.id AND e.kind='note_digest_batch') detail "
        'FROM tasks t WHERE source=? AND parent_id IS NULL ORDER BY id DESC LIMIT ?', (SOURCE, limit))]


def _under_way(conn, batches, asked) -> str | None:
    """Any digest workstream, however old, that still runs or whose pull request is still open."""
    tree = working_notes.parents(conn)
    roots = {r['id'] for r in conn.execute('SELECT id FROM tasks WHERE source=? AND parent_id IS NULL', (SOURCE,))}
    marks = ','.join('?' * len(db.TERMINAL))
    for t in conn.execute(f'SELECT id, status FROM tasks WHERE status NOT IN ({marks})', tuple(db.TERMINAL)):
        if working_notes._root(tree, t['id']) in roots:
            return f"digest task #{t['id']} is {t['status']}"
    for m in _pull_requests(conn):
        authors = {working_notes._root(tree, r['author_task']) for r in conn.execute(
            'SELECT author_task FROM merges WHERE pr=?', (m['pr'],)) if r['author_task'] in tree} & roots
        if not authors:
            continue
        if m['state'] != 'needs_owner':
            return f"digest PR #{m['pr']} is {m['state']}"
        # Handed back to the owner: Echo doesn't hear when they close or merge it on GitHub. It holds
        # up only its own batch, until that was merged, the owner asks for another, or one followed.
        first, path = batches[0]
        if first['id'] in authors and not asked and not conn.execute(
                'SELECT 1 FROM note_digests WHERE path=?', (path,)).fetchone():
            return f"digest PR #{m['pr']} is needs_owner (if it was closed, run: echoctl notes digest)"
    # Merged a moment ago: the approved commit is fetched every few minutes, the digest applied after that.
    first, path = batches[0]
    if not conn.execute('SELECT 1 FROM note_digests WHERE path=?', (path,)).fetchone():
        for m in conn.execute("SELECT pr, author_task FROM merges WHERE state='merged' AND updated_at>?", (time.time() - 3600,)):
            if working_notes._root(tree, m['author_task']) == first['id']:
                return f"digest PR #{m['pr']} was just merged and is not applied yet"
    return None


def _applied(conn, path) -> bool:
    """Did this batch's digest decide anything? (Invalid, or every entry refused: no.)"""
    row = conn.execute('SELECT result FROM note_digests WHERE path=?', (path,)).fetchone()
    return bool(row) and any(json.loads(row['result'])[k] for k in ('retired', 'kept'))


def due(cfg, conn, now=None, asked=False, source=None):
    """(reason it isn't time, or None; candidate notes). asked: the owner wants one now, so only
    work already under way stands in its way."""
    conf, now = cfg.raw.get('knowledge', {}).get('digest', {}), now or time.time()
    if not conf.get('enabled') and not asked:
        return 'turned off', []
    batches = _batches(conn, 2)
    if batches and (why := _under_way(conn, batches, asked)):
        return why, []
    if source and pending(conn, source):
        return 'an approved digest is not applied yet', []
    if batches and not asked:
        if now - batches[0][0]['created_at'] < conf.get('min_hours', 20) * 3600:
            return 'the last digest is recent', []
        if len(batches) > 1 and not any(_applied(conn, path) for _, path in batches):
            return (f"digest tasks #{batches[1][0]['id']} and #{batches[0][0]['id']} led to no applied digest; "
                    'look at them, then run: echoctl notes digest'), []
    notes = candidates(conn, conf.get('max_notes', 40))
    if len(notes) < (1 if asked else conf.get('min_notes', 25)):
        return f'{len(notes)} notes are ready', []
    return None, notes


def queue(cfg, conn, asked=False, source=None) -> tuple[int | None, str | None]:
    """(new digest task, None) or (None, why not). Checked and created in one transaction, so the
    daemon and the CLI can't both start one."""
    from . import knowledge
    growth = knowledge.report(cfg, conn)['growth_flags']
    live = releases(cfg)
    with _write(conn):
        why, notes = due(cfg, conn, asked=asked, source=source)
        if why:
            return None, why
        conf, tree = cfg.raw.get('knowledge', {}).get('digest', {}), working_notes.parents(conn)
        name = f"{time.strftime('%Y-%m-%d')}-{uuid.uuid4().hex[:10]}"
        live_notes = [dict(r) for r in conn.execute('SELECT * FROM note_view WHERE state IS NULL')]
        batch = cfg.logs_dir / f'note-digest-{name}.json'
        batch.write_text(json.dumps({'notes': [
            {'id': n['id'], 'after': last_change(conn, n['id']), 'date': time.strftime('%Y-%m-%d', time.localtime(n['created_at'])),
             'source': n['source'] + (', pinned' if n['pinned'] else ''), 'text': n['text'],
             'evidence': evidence(conn, n, tree), 'later': later_notes(n, live_notes, tree)} for n in notes]}, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
        profile, agent = conf.get('profile', 'wiki_pr'), conf.get('agent', 'claude')
        sized, limits = budget.resolve(cfg, profile), cfg.limits(profile)
        tid = db.create_task(
            conn, objective=OBJECTIVE.format(
                count=len(notes), source=batch, batch=shlex.quote(str(batch)), target=f'{FOLDER}/{name}.json',
                releases='' if not live else '\nRelease state, from the served manifest and the Force changelog: '
                + json.dumps(live, ensure_ascii=False) + '\n',
                growth='' if not growth else '\nPrompt sections that grew; explain or propose a fix in your report: '
                + json.dumps(growth) + '\n'),
            agent=agent, workspace=conf.get('workspace', 'force_hq'), profile=profile, skill='librarian',
            max_attempts=1, timeout_seconds=sized.get('timeout_seconds') or limits.get(
                'timeout_seconds', cfg.daemon.get('default_timeout_seconds', 3600)),
            max_turns=sized.get('max_turns') or limits.get('max_turns'), budget=sized.get('budget'),
            total_turns=sized.get('total_turns'), source=SOURCE)
        db.event(conn, tid, 'note_digest_batch', {'path': f'{FOLDER}/{name}.json', 'notes': [n['id'] for n in notes]})
    return tid, None


def maintain(cfg, conn) -> dict:
    """The daemon's periodic step: cheap and model-free, except that it may queue one task."""
    out, source = {'expired': expire_automatic(conn), 'applied': {}}, approved(cfg)
    if source:
        out['applied'] = apply_pending(cfg, conn, source)
        why = due(cfg, conn, source=source)[0]
        if not why:
            out['queued'], why = queue(cfg, conn, source=source)
        if why:
            out['waiting'] = why
            if 'led to no applied digest' in why:
                text = f'Working-note digests stopped: {why}'
                if not conn.execute('SELECT 1 FROM notes WHERE text=?', (text,)).fetchone():
                    db.add_note(conn, text, 'echo')
                    out['alert'] = text
    working_notes.export(cfg, conn)
    return out


def main(argv) -> int:
    """FILE [--fill BATCH]: complete a draft, then check it and the documents it names."""
    from . import config
    path = Path(argv[0]).resolve()
    data, wrong = json.loads(path.read_text(encoding='utf-8')), []
    if argv[1:2] == ['--fill']:
        data, wrong = fill(data, json.loads(Path(argv[2]).read_text(encoding='utf-8'))['notes'])
        if not wrong:       # otherwise the draft stays as it is, to be corrected
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    wrong = wrong or problems(data)
    if not wrong:
        cfg, files = config.load(), Files(path.parents[3])
        wrong = [f"note #{n['id']}: {why}" for n in data['notes'] if n.get('doc') and (why := doc_missing(cfg, n['doc'], files))]
    print('\n'.join(wrong) or 'ok')
    return int(bool(wrong))


if __name__ == '__main__':
    import sys
    sys.exit(main(sys.argv[1:]))
