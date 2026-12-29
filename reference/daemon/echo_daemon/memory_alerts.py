"""Advisory host-pressure observer. Never participates in execution admission.

One bounded probe per interval, on a separate thread/SQLite connection. Durable
notes are the record; Mac notifications are best-effort, at-most-once hints.
No RAM estimate, process enumeration, scheduling mutation or process control.
"""
import json
import logging
import subprocess
import sys
import threading
import time

from . import capacity, db

log = logging.getLogger('echod')
SAMPLE_SECONDS = 30
SUSTAIN_SECONDS = 60
COOLDOWN_SECONDS = 15 * 60
ERROR_SECONDS = 5 * 60
MAX_SAMPLE_GAP = 45
LEVELS = {'normal': 0, 'warning': 1, 'critical': 2}


def advance(previous, pressure, now):
    """Consecutive observations qualify an episode; gaps never prove recovery."""
    state = dict(previous)
    last = state.get('observed_at')
    continuous = last is not None and 0 < now - last <= MAX_SAMPLE_GAP
    before = state.get('pressure') if continuous else 'unknown'
    level = state.get('notified_level', 0)
    state.update(observed_at=now, pressure=pressure, notified_level=level)
    notice = None
    if pressure == 'normal':
        state['elevated_since'] = state['critical_since'] = None
        state['normal_since'] = previous.get('normal_since') if before == 'normal' else now
        if now - state['normal_since'] >= SUSTAIN_SECONDS:
            if level:
                notice = 'recovered'
            state['notified_level'] = 0
    elif pressure in ('warning', 'critical'):
        state['normal_since'] = None
        state['elevated_since'] = previous.get('elevated_since') if before in ('warning', 'critical') else now
        state['critical_since'] = ((previous.get('critical_since') if before == 'critical' else now)
                                   if pressure == 'critical' else None)
        since = state['critical_since'] if pressure == 'critical' else state['elevated_since']
        last_alert = state.get('last_alert_at')
        # One sustained critical escalation can bypass cooldown within the same
        # alerted episode. A normal recovery does not erase the global cooldown.
        ready = last_alert is None or now - last_alert >= COOLDOWN_SECONDS
        escalation = pressure == 'critical' and level == 1
        if now - since >= SUSTAIN_SECONDS and LEVELS[pressure] > level and (ready or escalation):
            notice = pressure
            state.update(notified_level=LEVELS[pressure], last_alert_at=now)
    else:
        state['normal_since'] = state['elevated_since'] = state['critical_since'] = None
    return state, notice


def record(conn, pressure, now, error=None):
    """Commit deduplication and the owner note atomically, before desktop I/O."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        row = conn.execute('SELECT detail FROM memory_pressure_state WHERE id=1').fetchone()
        previous = json.loads(row['detail']) if row else {}
        state, kind = advance(previous, pressure, now)
        state['probe_error'] = error
        notification = None
        if kind == 'recovered':
            db.add_note(conn, 'macOS memory pressure returned to normal for at least 60s. '
                        'Memory alert episode reset; no scheduling or process changes.', source='echo')
        elif kind:
            active = conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('running','cancel_requested')").fetchone()[0]
            holders = conn.execute("SELECT DISTINCT task_id FROM resource_leases WHERE resource='unity_batch' "
                                   'AND released_at IS NULL ORDER BY task_id LIMIT 3').fetchall()
            leases = ','.join('#' + str(r['task_id']) for r in holders[:2]) or 'none'
            if len(holders) > 2:
                leases += ',…'
            since = state['critical_since'] if kind == 'critical' else state['elevated_since']
            duration = int(now - since)
            label = 'Critical' if kind == 'critical' else 'Elevated'
            title = f'Echo: sustained {kind} memory pressure'
            message = (f'{label} {duration}s; Unity lease: {leases}; {active} active Echo tasks. '
                       'Check Activity Monitor > Memory; save work/close unused apps if needed. '
                       'Advisory only; no automatic action.')
            detail = (f'{title}. {message} Kernel pressure: {pressure}. '
                      'Lease holders are coordination records, not proof of process liveness or cause. '
                      'This is advisory only; no automatic scheduling changes or process termination.')
            state['last_notice_id'] = db.add_note(conn, detail, source='echo')
            notification = title, message
        conn.execute('INSERT INTO memory_pressure_state(id,detail) VALUES (1,?) '
                     'ON CONFLICT(id) DO UPDATE SET detail=excluded.detail', (json.dumps(state),))
        conn.execute('COMMIT')
        return notification
    except BaseException:
        conn.execute('ROLLBACK')
        raise


def monitor(cfg, stop):
    """Never runs a probe or desktop notification on the scheduler's thread."""
    from .runner import notify
    conn = None
    last_error = None
    try:
        while not stop.is_set():
            delay = SAMPLE_SECONDS
            try:
                if conn is None:
                    conn = db.connect(cfg.db_path)
                    conn.execute('PRAGMA busy_timeout=1000')
                if stop.is_set():
                    break
                error = None
                try:
                    pressure = capacity.memory_pressure()
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    pressure = 'unknown'
                    error = f'memory pressure unavailable: {type(exc).__name__}'
                    delay = ERROR_SECONDS
                if stop.is_set():
                    break
                notification = record(conn, pressure, time.time(), error)
                if error != last_error:
                    if error:
                        log.warning('%s (advisory observer only)', error)
                    last_error = error
                if notification and not stop.is_set():
                    # Durable note/dedup state already committed. Delivery failure
                    # or a crash here never creates repeated notification attempts.
                    notify(cfg, *notification)
            except Exception as exc:
                error = f'memory pressure observer failed: {type(exc).__name__}'
                if error != last_error:
                    log.warning('%s; task scheduling is unaffected', error)
                    last_error = error
                delay = ERROR_SECONDS
            stop.wait(delay)
    finally:
        if conn is not None:
            conn.close()


def start(cfg, stop):
    if sys.platform != 'darwin' or not cfg.daemon.get('memory_pressure_notifications', False):
        return None
    thread = threading.Thread(target=monitor, args=(cfg, stop), name='echo-memory-pressure', daemon=True)
    try:
        thread.start()
    except (RuntimeError, OSError):
        log.exception('memory pressure observer could not start; task scheduling is unaffected')
        return None
    return thread
