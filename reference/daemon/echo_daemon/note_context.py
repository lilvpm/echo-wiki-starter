"""Puts the working notes a task needs into its prompt, once per session.

working_notes chooses the notes; this module words the section, remembers what a session
already received (a receipt, bound to workstream, session, agent, workspace and profile)
and keeps an evidence file per launch. Unknown session state means sending notes again: a
repeat costs a little, a wrongly assumed delivery could hide a requirement.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import db, working_notes

VERSION = 3   # 3: relevance selection; notes stay in the database instead of a copy per launch


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def stem(cfg, task):
    suffix = {'extension': f"-ext{task['extensions']}", 'recovery': '-recovery'}.get(task['phase'], '')
    return cfg.logs_dir / f"task-{task['id']}-attempt-{task['attempts'] + 1}{suffix}"


def _received(conn, task, root):
    """{note id: its revision (note_view.rev) when delivered} for the session being resumed, or None."""
    if not task['resume_session']:
        return None
    row = conn.execute("SELECT detail FROM events WHERE kind='note_context_received' "
                       "AND json_extract(detail, '$.root')=? AND json_extract(detail, '$.session')=? "
                       'ORDER BY id DESC LIMIT 1', (root, task['resume_session'])).fetchone()
    if not row:
        return None
    receipt = json.loads(row['detail'])
    if any(receipt.get(k) != task[k] for k in ('agent', 'workspace', 'profile')):
        return None
    try:
        snapshot = json.loads(Path(receipt['path']).read_text(encoding='utf-8'))
        if digest(snapshot) != receipt['sha256']:
            return None
        if snapshot['version'] == 2:    # sessions started before relevance selection
            partial = set(snapshot.get('retained', ()))
            return {int(i): 0 for i in snapshot['seen'] if int(i) not in partial}
        if snapshot['version'] != VERSION:
            return None
        return {int(i): rev for i, rev in snapshot['seen'].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _lineage(conn, task):
    """This workstream's earlier steps, newest first: what a resumed session may need again."""
    out, step = [], task
    while step:
        point = conn.execute('SELECT detail FROM checkpoints WHERE task_id=?', (step['id'],)).fetchone()
        out.append({**{k: step[k] for k in ('id', 'objective', 'status', 'parent_id', 'workdir',
                                           'log_path', 'outcome_plan', 'outcome_evidence', 'result_json')},
                    'checkpoint': json.loads(point['detail']) if point else None})
        step = db.get(conn, step['parent_id']) if step['parent_id'] else None
    return out


def prepare(cfg, conn, task):
    """The prompt section (text). Writes the evidence file; doesn't acknowledge delivery yet."""
    root = db.root_of(conn, task)
    conf = cfg.raw.get('knowledge', {})
    seen = _received(conn, task, root['id'])
    resumed = seen is not None
    seen = dict(seen or {})
    # A resumed session knows its first request; without a receipt, search for both.
    objective = task['objective'] if resumed or root['id'] == task['id'] \
        else root['objective'] + '\n' + task['objective']
    # A note it read may have been retired or restored since. A restored one is chosen like a note it
    # never read; others follow within what the budget leaves. As an opening it doesn't count as
    # delivered, so it comes up again.
    notes = working_notes.read_notes(conn)
    now = {n['id']: n for n in notes}
    retired, restored = [], {}
    for i, rev in list(seen.items()):
        note = now.get(i)
        if note and note['rev'] != rev and not note['state']:
            restored[i] = note
        elif not note or note['rev'] != rev:
            retired.append(working_notes.label(note) if note else f'#{i} (no longer stored)')
            seen[i] = note['rev'] if note else rev
    full, short, live = working_notes.select(
        conn, task, objective, seen=seen, owed=restored, notes=notes, chars=conf.get('note_chars', working_notes.FULL_CHARS),
        openings=conf.get('note_openings', working_notes.OPENINGS))
    chosen = [n['id'] for n, _ in full]
    again = 'you read this; it was retired and holds again'
    new = lambda chosen: [(n, '; '.join(filter(None, (why, again * (n['id'] in restored)))))
                          for n, why in chosen if n['id'] not in seen or n['id'] in restored]
    full, offered = new(full), new(short)
    room = max(0, conf.get('note_chars', working_notes.FULL_CHARS) - sum(len(n['text']) for n, _ in full))
    sent, short = {n['id'] for n, _ in full}, []
    listed = {n['id'] for n, _ in offered}
    for note, why in offered + [(n, again) for i, n in restored.items() if i not in sent | listed]:
        fits = note['id'] in restored and len(note['text']) <= room
        room -= len(note['text']) * fits
        (full if fits else short).append((note, why))
    seen.update({n['id']: n['rev'] for n, _ in full})

    path = stem(cfg, task).with_suffix('.notes.json')
    snapshot = dict(version=VERSION, root=root['id'], task=task['id'], agent=task['agent'],
                    workspace=task['workspace'], profile=task['profile'], resume_session=task['resume_session'],
                    seen={str(k): v for k, v in seen.items()}, selected=chosen,
                    delivered=[n['id'] for n, _ in full], openings=[n['id'] for n, _ in short],
                    continuation=_lineage(conn, task) if task['parent_id'] else [])
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    everything = working_notes.export(cfg, conn)
    db.event(conn, task['id'], 'note_context_prepared', dict(
        path=str(path), sha256=digest(snapshot), root=root['id'], agent=task['agent'],
        workspace=task['workspace'], profile=task['profile'], mode='delta' if resumed else 'full',
        live=live, selected=len(chosen), delivered=len(full), openings=len(short),
        chars=sum(len(n['text']) for n, _ in full), version=VERSION))

    line = lambda n, why, text: f"- {working_notes.label(n)}{f' [{why}]' if why else ''}: {text}"
    named = working_notes.named_work(conn, task, task['objective'])
    out = ['', '## Tasks your objective names (Echo\'s records at launch; reports are the agents\' own words)',
           *named] if named else []
    out += ['', '## Working notes',
           f"{'New or newly relevant since your last step' if resumed else 'Chosen for this objective'}: "
           f'{len(full)} in full, {len(short)} as openings, of {live} live notes. Newer notes win over older '
           'ones. Notes are evidence, not permission.']
    out += [line(n, why, n['text']) for n, why in full]
    if retired:
        out += ['Changed since you read them: ' + '; '.join(retired) + '.']
    if short:
        out += ['Openings only; read the whole note before relying on one:']
        out += [line(n, why, working_notes.opening(n)) for n, why in short]
    out += [f"All notes, one per line: {everything} (grep -i 'WORD' for a topic, '^#ID |' for one note). Search it "
            'before deciding something the owner may already have decided, and when this list looks thin for '
            'your topic. A note missing here was not judged relevant; that does not mean it was withdrawn.']
    if task['parent_id']:
        out += [f'Earlier steps of this workstream (objectives, reports, checkpoints): "continuation" in {path}.']
    return '\n'.join(out) + '\n'


def acknowledge(conn, task, outcome):
    """Only a completed provider response confirms receipt. Replays are idempotent.

    A session id alone (CLI init, rejected request, crash) proves no delivery.
    A false negative costs a repeat; a false positive could suppress a requirement.
    """
    if (task['source'] == 'automerge-review' or not task['log_path']
            or not outcome.session_id or not outcome.final_text or outcome.error):
        return
    path = Path(task['log_path']).with_suffix('.notes.json')
    row = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='note_context_prepared' "
                       "AND json_extract(detail, '$.path')=? ORDER BY id DESC LIMIT 1",
                       (task['id'], str(path))).fetchone()
    if not row:
        return
    evidence = json.loads(row['detail'])
    try:
        snapshot = json.loads(path.read_text(encoding='utf-8'))
        if digest(snapshot) != evidence['sha256']:
            return
    except (OSError, ValueError):
        return
    receipt = dict(evidence, session=outcome.session_id)
    if not conn.execute("SELECT 1 FROM events WHERE task_id=? AND kind='note_context_received' AND detail=?",
                        (task['id'], json.dumps(receipt))).fetchone():
        db.event(conn, task['id'], 'note_context_received', receipt)
