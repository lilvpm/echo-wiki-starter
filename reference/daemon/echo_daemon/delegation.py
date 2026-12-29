"""Explicit daemon-managed research children, with preallocated shared budgets.

Supported scope: at most two read-only children, one level, before a fresh parent
starts. Native model delegation stays disabled. Children inherit the parent's
agent/model preferences, receive no approvals/session, and use only the existing
research workspace/profile mapping. No automatic decomposition or role changes.
"""
from __future__ import annotations

import json
import time

from . import budget, db


def reserve(cfg, conn, parent_id, requests, *, check=None):
    from . import coordination
    conf = cfg.raw.get('execution', {})
    if not (conf.get('managed_research_children') and conf.get('slow_workers') and
            conf.get('disable_children') and budget.conf(cfg)):
        raise ValueError('managed children require workers, shared budgets and native delegation disabled')
    if not isinstance(requests, list) or not 1 <= len(requests) <= 2:
        raise ValueError('reserve one or two explicitly scoped research children')
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute('BEGIN IMMEDIATE')
    try:
        parent = db.get(conn, parent_id)
        if (not parent or parent['status'] != 'queued' or parent['attempts'] or parent['hold'] or
                parent['parent_id'] or parent['resume_session'] or parent['phase'] or
                parent['source'] == 'automerge-review' or not parent['budget']):
            raise ValueError('children require a fresh queued budgeted parent, without holds or reviewer role')
        if conn.execute('SELECT 1 FROM child_reservations WHERE child_id=?', (parent_id,)).fetchone():
            raise ValueError('nested child delegation is disabled')
        if conn.execute("SELECT 1 FROM operations WHERE task_id=? AND kind='launch'", (parent_id,)).fetchone():
            raise ValueError('parent preparation already began; its launch budget cannot be changed')
        count = conn.execute('SELECT count(*) FROM child_reservations WHERE parent_id=?', (parent_id,)).fetchone()[0]
        if count + len(requests) > 2:
            raise ValueError('one parent may reserve at most two children')
        workspace, profile = coordination.research_pair(cfg, parent['workspace'])
        prof = cfg.profile(profile)
        if prof.get('exclusive', True) or prof.get('codex_sandbox') != 'read-only' or prof.get('approvals'):
            raise ValueError('child mapping must be a nonexclusive read-only research profile without approvals')
        cfg.validate_task(parent['agent'], workspace, profile)
        if cfg.agent(parent['agent']).get('kind') == 'codex':
            default_model, default_effort = cfg.agent_defaults(parent['agent'])
        else:
            parent_profile = cfg.profile(parent['profile'])
            default_model, default_effort = parent_profile.get('default_model'), parent_profile.get('default_effort')
        model, effort = parent['model'] or default_model, parent['effort'] or default_effort
        if cfg.agent(parent['agent']).get('kind') == 'claude' and any(
                value is None and prof.get(key) is not None for key, value in (('default_model', model), ('default_effort', effort))):
            raise ValueError('research profile would replace an inherited owner model/effort default')
        cfg.validate_model(parent['agent'], model, effort)
        turns = seconds = 0
        for request in requests:
            if not isinstance(request, dict) or not isinstance(request.get('objective'), str) or not request['objective'].strip():
                raise ValueError('every child needs an explicit objective')
            if type(request.get('turns')) is not int or type(request.get('seconds')) is not int:
                raise ValueError('child turns and seconds must be integer reservations')
            if request['turns'] <= budget.reserve_turns(cfg) or request['seconds'] < 30:
                raise ValueError('child reservation must leave capacity for work and reporting')
            turns += request['turns']; seconds += request['seconds']
        if (turns + budget.reserve_turns(cfg) >= budget.turns_left(parent) or
                seconds + budget.reserve_seconds(cfg, parent) >= budget.seconds_left(parent)):
            raise ValueError('children exceed unallocated parent capacity or its reporting reserve')
        # Debit before creating children; the same transaction protects concurrent
        # admission and rollback when a voice cap or profile check rejects a child.
        db.update(conn, parent_id, total_turns=parent['total_turns']-turns,
                  timeout_seconds=parent['timeout_seconds']-seconds)
        children = []
        for request in requests:
            if check:
                check(conn)
            child = db.create_task(conn,
                objective=f"Read-only research child of task #{parent_id}. Report evidence and unresolved questions. "
                          "Do not delegate, edit, publish or grant approval.\n\n" + request['objective'].strip(),
                agent=parent['agent'], workspace=workspace, profile=profile, source='voice-child',
                max_attempts=parent['max_attempts'], max_turns=request['turns']-budget.reserve_turns(cfg),
                total_turns=request['turns'], timeout_seconds=request['seconds'], budget=parent['budget'],
                model=model, effort=effort)
            conn.execute('INSERT INTO child_reservations(child_id,parent_id,turns,seconds) VALUES (?,?,?,?)',
                         (child, parent_id, request['turns'], request['seconds']))
            # An unsuccessful leaf supplies its bounded report; it does not hide
            # another leaf's findings. Safety holds still prevent parent admission.
            conn.execute('INSERT INTO task_dependencies VALUES (?,?,?,NULL)', (parent_id, child, 'terminal'))
            children.append(child)
        db.event(conn, parent_id, 'child_capacity_reserved', {'children': children, 'turns': turns, 'seconds': seconds})
        if own_transaction:
            conn.execute('COMMIT')
        return children
    except Exception:
        if own_transaction:
            conn.execute('ROLLBACK')
        raise


def settle(conn, child_id):
    """Return unused reservations exactly once; actual work stays charged."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        reservation = conn.execute('SELECT * FROM child_reservations WHERE child_id=?', (child_id,)).fetchone()
        child = db.get(conn, child_id)
        if not reservation or reservation['settled_at'] is not None or child['status'] not in db.TERMINAL:
            conn.execute('COMMIT'); return
        progress = json.loads(child['progress'] or '{}')
        turns = (0 if child['started_at'] and progress.get('response_counter_available') is False else
                 reservation['turns']-(child['turns_used'] or 0))
        # Overshoot (including termination grace) is debt, not free capacity.
        seconds = reservation['seconds']-(child['active_seconds'] or 0)
        conn.execute('UPDATE tasks SET total_turns=total_turns+?,timeout_seconds=timeout_seconds+? WHERE id=?',
                     (turns, seconds, reservation['parent_id']))
        conn.execute('UPDATE child_reservations SET returned_turns=?,returned_seconds=?,settled_at=? WHERE child_id=?',
                     (turns, seconds, time.time(), child_id))
        db.event(conn, reservation['parent_id'], 'child_capacity_settled',
                 {'child': child_id, 'returned_turns': turns, 'returned_seconds': seconds})
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK'); raise


def before_launch(conn, task):
    rows = conn.execute('SELECT * FROM child_reservations WHERE parent_id=?', (task['id'],)).fetchall()
    for row in rows:
        settle(conn, row['child_id'])
    current = db.get(conn, task['id'])
    notes = []
    for row in rows:
        child = db.get(conn, row['child_id'])
        if row['attached_at'] is None:
            notes.append({'task': child['id'], 'status': child['status'], 'summary': child['result_summary'],
                          'reported_evidence': json.loads(child['result_json'] or '{}')})
    if notes:
        conn.execute('BEGIN IMMEDIATE')
        try:
            current = db.get(conn, task['id'])
            db.update(conn, task['id'], objective=current['objective'] + '\n\nRead-only child results (verify before use):\n' +
                      json.dumps(notes)[:16000])
            conn.execute('UPDATE child_reservations SET attached_at=? WHERE parent_id=? AND attached_at IS NULL',
                         (time.time(), task['id']))
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK'); raise
    return db.get(conn, task['id'])


def ledger(conn, task_id):
    return [dict(row) for row in conn.execute('SELECT * FROM child_reservations WHERE parent_id=? OR child_id=?',
                                             (task_id, task_id))]


def resource_pool(conn, task_id):
    child = conn.execute('SELECT parent_id FROM child_reservations WHERE child_id=?', (task_id,)).fetchone()
    root = child['parent_id'] if child else task_id
    reservations = ledger(conn, root)
    if not reservations:
        return None
    parent = db.get(conn, root)
    tasks = [parent, *[db.get(conn, row['child_id']) for row in reservations]]
    turns, seconds, available = 0, 0, True
    for task in tasks:
        progress = json.loads(task['progress'] or '{}')
        live = task['status'] in ('running','cancel_requested') and task['log_path'] != task['accounted_log']
        turns += (task['turns_used'] or 0) + (progress.get('turns', 0) if live else 0)
        seconds += (task['active_seconds'] or 0) + (progress.get('elapsed', 0) if live else 0)
        available = available and progress.get('response_counter_available', True)
    return {'parent': root,
            'approved_turn_capacity': parent['total_turns'] + sum(r['turns']-(r['returned_turns'] or 0) for r in reservations),
            'approved_seconds': parent['timeout_seconds'] + sum(r['seconds']-(r['returned_seconds'] or 0) for r in reservations),
            'observed_responses': turns if available else None, 'charged_running_seconds': seconds,
            'unsettled_children': [r['child_id'] for r in reservations if r['settled_at'] is None],
            'timing_note': 'Sum of separately charged task running time; overlapping children are not parent wall time'}
