"""Daemon-owned operation records and conservative process observations.

Native tool metadata and process identity are observations, not authorizations.
Only registered descendants of a positively identified root are attributed to a
task. A missing snapshot never means a process is dead. Sampling cannot prove
that no short-lived child escaped between samples; cleanup remains qualified.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import signal
import subprocess
import time
import uuid


def begin(conn, task_id, kind, detail=None):
    ident = uuid.uuid4().hex
    now = time.time()
    conn.execute('INSERT INTO operations VALUES (?,?,?,?,?,?,?)',
                 (ident, task_id, kind, 'running', now, now, json.dumps(detail or {})))
    return ident


def finish(conn, ident, state, detail=None):
    if state not in ('done', 'failed', 'unresolved'):
        raise ValueError('invalid terminal operation state')
    conn.execute('UPDATE operations SET state=?,updated_at=?,detail=? WHERE id=? AND state=?',
                 (state, time.time(), json.dumps(detail or {}), ident, 'running'))


def interrupted(conn):
    # Called only by the singleton daemon during restart, before new workers.
    conn.execute("UPDATE operations SET state='unresolved',updated_at=? WHERE state='running'", (time.time(),))


def process_snapshot():
    """One bounded diagnostic, no args/environment/credentials in persisted data."""
    from . import procinfo
    return procinfo.snapshot()


@contextmanager
def _inventory_write(conn):
    own = not conn.in_transaction
    conn.execute('BEGIN IMMEDIATE' if own else 'SAVEPOINT inventory_write')
    try:
        yield
        conn.execute('COMMIT' if own else 'RELEASE inventory_write')
    except BaseException:
        conn.execute('ROLLBACK' if own else 'ROLLBACK TO inventory_write')
        if not own:
            conn.execute('RELEASE inventory_write')
        raise


def _identity(value):
    # ps lstart pads single-digit days. An unreadable identity never proves reuse.
    return ' '.join((value or '').split())


def _state(previous, snapshot):
    pid = previous['pid']
    current = snapshot.get(pid)
    if current is None:
        # A subsequent omission (e.g. an inaccessible new owner of this PID) cannot
        # undo positive exit evidence for the saved PID/start pair. A positive match
        # below still wins, including a possible same-second collision.
        if previous['state'] in ('gone', 'zombie', 'reused'):
            return previous['state']
        if hasattr(snapshot, 'missing_state') and snapshot.missing_state(pid) == 'gone':
            return 'gone'
        return 'unknown'
    identity = _identity(current.get('identity'))
    saved = _identity(previous['identity'])
    if not identity or not saved or '?' in (identity, saved):
        return 'unknown'
    if identity != saved:
        return 'reused'
    return 'zombie' if 'Z' in (current.get('state') or '') else 'alive'


def _observe(conn, task, snapshot, now, rows):
    from . import db
    counts = dict(alive=0, unknown=0, gone=0, reused=0, zombie=0, total=len(rows), current=0)
    for previous in rows:
        state = _state(previous, snapshot)
        counts[state] += 1
        counts['current'] += previous['log_path'] == (task['log_path'] or '')
        if state != previous['state']:
            conn.execute('UPDATE process_inventory SET state=?,last_seen=? WHERE task_id=? AND log_path=? '
                         'AND pid=? AND identity=?', (state, now, task['id'], previous['log_path'],
                                                      previous['pid'], previous['identity']))
            if state in ('gone', 'zombie'):
                db.event(conn, task['id'], 'registered_process_exit',
                         {'pid': previous['pid'], 'identity': previous['identity'], 'state': state})
    return counts


def inventory(conn, task, snapshot, now):
    if snapshot is None:
        return {'liveness': 'unknown; process identity unavailable', 'registered_alive': None,
                'cleanup': 'unverified'}
    root = snapshot.get(task['pid'])
    identity = _identity(task['pid_started'])
    matched = root and identity and _identity(root.get('identity')) == identity
    owned = {task['pid']} if matched else set()
    changed = True
    while changed:
        children = {pid for pid, row in snapshot.items() if row['parent'] in owned}
        changed = bool(children - owned)
        owned.update(children)
    # Finalization accounts this log before its last check. Serialize registration
    # with that update so a slow monitor sample cannot insert a live child after
    # the finalizer has read the inventory and authorized release.
    with _inventory_write(conn):
        from . import db
        current = db.get(conn, task['id'])
        if (current['log_path'] != task['log_path'] or current['status'] != task['status']
                or (current['status'] in ('running', 'cancel_requested') and current['log_path']
                    and current['accounted_log'] == current['log_path'])):
            return {'liveness': 'sample superseded', 'registered_alive': None, 'cleanup': 'unverified'}
        for pid in owned:
            row = snapshot[pid]
            conn.execute('INSERT INTO process_inventory VALUES (?,?,?,?,?,?,?,?,?) '
                         'ON CONFLICT(task_id,log_path,pid,identity) DO UPDATE SET '
                         'last_seen=excluded.last_seen,state=excluded.state,parent_pid=excluded.parent_pid,group_id=excluded.group_id',
                         (task['id'], task['log_path'] or '', pid, row['identity'], row['parent'],
                          row['group'], now, now, 'zombie' if 'Z' in row['state'] else 'alive'))
        rows = conn.execute('SELECT * FROM process_inventory WHERE task_id=? AND log_path=?',
                            (task['id'], task['log_path'] or '')).fetchall()
        observed = _observe(conn, task, snapshot, now, rows)
    return {'liveness': 'root identity matches' if matched else 'root absent or identity changed',
            'registered_alive': None if observed['unknown'] else observed['alive'],
            'registered_unknown': observed['unknown'], 'registered_total': len(rows),
            'cleanup': 'registered inventory only; unsampled escaped descendants remain unknown'}


# The finalization flag for registered children seen alive (or unobservable) when a step ended.
PROCESS_HOLD = 'Registered child processes remain alive or unobservable; retain claims and candidate'
CLEANUP_PENDING = 'Work reported complete. Echo is checking registered processes automatically.'


# Holds that exist only because cleanup could not be verified when a step stopped. They
# describe a cause that can disappear; security/tripwire, mismatch and decision holds cannot.
CLEANUP_HOLDS = (PROCESS_HOLD,
                 'Process cleanup unverified after stop; retain claims until reconciled',
                 'Process cleanup unverified after resource stop; retain claims until reconciled',
                 'Recorded process PID was reused; cleanup unverified')
LEASE_HOLDS = ('Shared resources still leased; reconcile stopped processes: ',
               'Shared operation cleanup is unverified; retain leases and reconcile: ')


def cleanup_flags(hold):
    """The cleanup-only flags inside a hold, as exact substrings (flags may contain '; ')."""
    hold = hold or ''
    found = [flag for flag in CLEANUP_HOLDS if flag in hold]
    for prefix in LEASE_HOLDS:
        start = hold.find(prefix)
        if start >= 0:
            end = hold.find('; ', start + len(prefix))
            found.append(hold[start:] if end < 0 else hold[start:end])
    return found


def without_flags(hold, flags):
    rest = hold
    for flag in flags:
        for piece in ('; ' + flag, flag + '; ', flag):
            if piece in rest:
                rest = rest.replace(piece, '', 1)
                break
    return rest.strip() or None


def registered_state(conn, task, snapshot, now):
    """Re-observe every registered identity of the step, across all its runs.

    Returns counts by state. 'current' counts identities recorded
    under the step's current log: inventory() records a run's root (and its descendants) only
    once it positively identified that root, so no current rows means the latest run was never
    observed and nothing here can say it stopped (review #495, R2). Earlier runs' rows still
    count, so a descendant retained from an earlier run keeps the hold too. A recorded root that
    is still the live current process counts as alive even without a row.
    """
    rows = conn.execute('SELECT * FROM process_inventory WHERE task_id=?', (task['id'],)).fetchall()
    observed = _observe(conn, task, snapshot, now, rows)
    root = snapshot.get(task['pid']) if task['pid'] else None
    identity = _identity(task['pid_started'])
    if root and identity and _identity(root.get('identity')) == identity and 'Z' not in root['state'] and not any(
            r['pid'] == task['pid'] and _identity(r['identity']) == identity for r in rows):
        observed['alive'] += 1
    return observed


def _clean(observed):
    return bool(observed and observed['current'] and not observed['alive'] and not observed['unknown'])


def final_process_check(conn, task, *, retry):
    """Recheck all attempts before closing. Never sleep under the SQLite write lock."""
    from . import db
    registered = conn.execute('SELECT 1 FROM process_inventory WHERE task_id=? AND '
                              '(log_path!=? OR pid!=?) LIMIT 1',
                              (task['id'], task['log_path'] or '', task['pid'] or -1)).fetchone()
    if not registered:
        return True
    checks = []
    for delay in ((0, 0.2, 0.8) if retry else (0,)):
        if delay:
            time.sleep(delay)
        snapshot = process_snapshot()
        observed = registered_state(conn, task, snapshot, time.time()) if snapshot is not None else None
        checks.append(observed)
        if _clean(observed) or (observed and not observed['current']):
            break
    db.event(conn, task['id'], 'process_cleanup_checked', {'checks': checks, 'clean': _clean(observed)})
    return _clean(observed)


def pending_success(task):
    """Only an explicitly deferred result from this run, never an agent-provided flag."""
    return (task['status'] == task['result_status'] == 'blocked' and task['error'] == CLEANUP_PENDING
            and task['log_path'] and task['log_path'] == task['accounted_log']
            and task['hold'] == PROCESS_HOLD)


def _same_hold(conn, original):
    from . import db
    current = db.get(conn, original['id'])
    return (current and current['status'] not in ('running', 'cancel_requested')
            and all(current[key] == original[key] for key in
                    ('status', 'hold', 'log_path', 'started_at', 'accounted_log', 'error',
                     'result_status', 'result_json', 'profile', 'pid', 'pid_started')))


def _observed_counts(observed):
    known = observed['current'] and not observed['unknown']
    return dict(observed, registered_alive=observed['alive'] if known else None)


def _finish_pending(conn, task, watched, observed):
    from . import approvals, db
    report = json.loads(task['result_json'])
    late_flags = (approvals.flag_changes(conn, task, watched) if watched is not None else
                  ['Could not recheck watched files after process cleanup'])
    if late_flags:
        db.add_hold(conn, task['id'], *late_flags)
        db.event(conn, task['id'], 'flagged', late_flags)
        report['questions'] = [*late_flags, *(report.get('questions') or [])]
    status = 'needs_decision' if late_flags else 'done'
    db.update(conn, task['id'], status=status, result_status=status, error=None,
              result_summary=report.get('summary'), result_json=json.dumps(dict(report, status=status)))
    db.event(conn, task['id'], 'process_cleanup_completed', {'status': status, 'observed': observed})
    return status


def reconcile_process_hold(conn, task, snapshot, now, *, cfg=None):
    """Lift cleanup-only holds once every registered process is positively gone.

    Dec 7-8, 2026 (#381, #422): a leftover-process hold outlived its processes because
    nothing observed it again. Dec 10 (#412, #476; audit #481): the same was true of the
    timeout/resource-stop cleanup holds and of leases left by a stopped step. This removes
    exactly those flags, and releases the step's leases, when the current run was observed and
    every recorded identity (current and earlier runs) is gone, exited or replaced by an
    unrelated process. Any unknown identity, or no evidence for the current run, keeps them:
    elapsed time is never evidence. Other flags (security tripwires, model mismatch,
    integrations), claims and approvals are untouched. Only an explicitly deferred
    success can change status. Claims are re-evaluated separately (approvals.reconcile_claims).

    The hold change, the lease releases and their events commit together, against the state
    re-read inside the write transaction (review #495, R4): an interruption leaves either the
    whole cleanup hold and its leases or neither. Returns the observation, or None when there
    was nothing to observe.
    """
    if snapshot is None or not cleanup_flags(task['hold']):
        return None
    # A lingering child could have changed a watched path since the exit check.
    # Only scan files once cleanup looks complete, outside the write transaction.
    # Revalidate both the pending record and the process evidence under the lock.
    from . import approvals
    watched = {}
    if pending_success(task):
        if cfg is None:
            return None
        if approvals.gated(cfg, task['profile']):
            with _inventory_write(conn):
                if not _same_hold(conn, task):
                    return None
                observed = registered_state(conn, task, snapshot, now)
                if not _clean(observed):
                    return _observed_counts(observed)
            try:
                watched = approvals.watched_changes(cfg, task, conn)
            except (ValueError, KeyError, TypeError, AttributeError):
                watched = None  # malformed watch evidence must not stall other tasks
    with _inventory_write(conn):
        if not _same_hold(conn, task):
            return None
        return _reconcile_hold(conn, task, snapshot, now, watched)


def _reconcile_hold(conn, task, snapshot, now, watched):
    from . import db
    hold = task['hold']
    flags = cleanup_flags(hold)
    observed = registered_state(conn, task, snapshot, now)
    if not _clean(observed):
        return _observed_counts(observed)
    root = db.root_of(conn, task)['id']
    leases = conn.execute('SELECT * FROM resource_leases WHERE task_id=? AND released_at IS NULL',
                          (task['id'],)).fetchall()
    interrupted = conn.execute("SELECT 1 FROM asset_integrations WHERE root_task=? AND state IN "
                               "('applying','needs_reconciliation')", (root,)).fetchone()
    kept = [lease for lease in leases if lease['resource'] == 'main_project' and interrupted]
    # an interrupted copy-back keeps its lease flag: main still needs reconciling
    lifted = [f for f in flags if not (kept and f.startswith(LEASE_HOLDS))]
    rest = without_flags(hold, lifted)
    conn.execute('UPDATE tasks SET hold=? WHERE id=?', (rest, task['id']))
    for lease in leases:
        if lease in kept:
            continue
        conn.execute('UPDATE resource_leases SET released_at=? WHERE id=? AND released_at IS NULL', (now, lease['id']))
        db.event(conn, task['id'], 'resource_released', {'resource': lease['resource'], 'reconciled': True,
                                                         'by': 'process reconciliation'})
    result = _observed_counts(observed)
    if not rest and not kept and not interrupted and pending_success(task):
        result['completed'] = _finish_pending(conn, task, watched, observed)
        rest = db.get(conn, task['id'])['hold']
    db.event(conn, task['id'], 'hold_cleared',
             {'by': 'process reconciliation', 'flags': lifted,
              'flag': flags[0], 'registered_total': observed['total'], 'remaining_hold': rest,
              'observed': observed,
              'leases_kept': [lease['resource'] for lease in kept]})
    return result


def stop_registered(conn, task, snapshot, now):
    """Bounded owner-cancel/hard-timeout cleanup of previously registered PIDs.

    The current snapshot must match the saved identity; changed, missing or
    unobservable identities are never signalled. This cannot prove ownership of
    unsampled descendants and never authorizes releasing safety holds.
    """
    from . import db
    current = db.get(conn, task['id'])
    if current['status'] not in ('cancel_requested', 'cancelled', 'timed_out'):
        return
    if current['finished_at'] and now - current['finished_at'] > 60:
        conn.execute("UPDATE process_inventory SET state='unresolved' WHERE task_id=? AND state IN ('alive','unknown')", (task['id'],))
        return
    if snapshot is None:
        return
    for saved in conn.execute("SELECT * FROM process_inventory WHERE task_id=? AND log_path=? AND state='alive'",
                              (task['id'], task['log_path'] or '')).fetchall():
        row = snapshot.get(saved['pid'])
        if not row or row['identity'] != saved['identity'] or 'Z' in row['state']:
            continue
        token = json.dumps({'pid': saved['pid'], 'identity': saved['identity'], 'log_path': saved['log_path']}, sort_keys=True)
        first = conn.execute("SELECT ts FROM events WHERE task_id=? AND kind='registered_cancel_term' AND detail=? LIMIT 1",
                             (task['id'], token)).fetchone()
        if first and now-first['ts'] < 10:
            continue
        kind, sig = ('registered_cancel_kill', signal.SIGKILL) if first else ('registered_cancel_term', signal.SIGTERM)
        if conn.execute('SELECT 1 FROM events WHERE task_id=? AND kind=? AND detail=?', (task['id'], kind, token)).fetchone():
            continue
        db.event(conn, task['id'], kind, token)
        try:
            os.kill(saved['pid'], sig)
        except (ProcessLookupError, PermissionError):
            pass


def retry_read(conn, task_id, key, call, *, transient, cancelled=lambda: False,
               reconcile_interrupted=False):
    """One retry for a trusted idempotent read, never a generic command executor.

    The durable key prevents a restart from resetting the retry allowance. A
    caller must classify a specific transport failure; permission and unknown
    failures are not retryable. Only a caller with an explicitly reconciliable
    operation may spend its remaining allowance after an interrupted run. Fetch
    can safely repeat under the Git lock; publication/model launches cannot.
    """
    ident = f'read:{task_id}:{key}'
    prior = conn.execute('SELECT * FROM operations WHERE id=?', (ident,)).fetchone()
    used = json.loads(prior['detail']).get('attempts', 0) if prior else 0
    if prior and (prior['state'] == 'running' or
                  (prior['state'] == 'unresolved' and not reconcile_interrupted)):
        raise RuntimeError('interrupted read requires reconciliation before retry')
    if prior and prior['state'] == 'done':
        return None  # completed prerequisite; caller uses its durable local output
    if prior and prior['state'] == 'failed' and not json.loads(prior['detail']).get('retryable'):
        raise RuntimeError('previous read failure was not classified retryable')
    while used < 2:
        if cancelled():
            raise RuntimeError('read cancelled before attempt')
        used += 1
        now = time.time()
        conn.execute('INSERT INTO operations VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                     'state=excluded.state,updated_at=excluded.updated_at,detail=excluded.detail',
                     (ident, task_id, 'idempotent_read', 'running', now, now, json.dumps({'attempts': used})))
        try:
            value = call()
        except Exception as error:
            retryable = bool(transient(error)) and not isinstance(error, PermissionError)
            finish(conn, ident, 'failed', {'attempts': used, 'error': str(error)[:500], 'retryable': retryable})
            if used >= 2 or not retryable:
                raise
        else:
            finish(conn, ident, 'done', {'attempts': used})
            return value
    raise RuntimeError('bounded read retry exhausted; saved diagnosis retained')


def transient_transport(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return True
    if not isinstance(error, subprocess.CalledProcessError):
        return False
    text = str(error.stderr or error.output or '')
    if re.search(r'permission denied|access denied|authentication failed|not authorized|'
                 r'invalid username|could not read Username|\b(?:401|403)\b', text, re.I):
        return False
    return bool(re.search(r'could not resolve|failed to connect|connection (?:reset|timed out)|'
                          r'network is unreachable|HTTP[^\n]*5[0-9]{2}', text, re.I))
