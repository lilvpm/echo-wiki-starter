"""Deterministic execution records. No model selection or permission grants here.

Quota holds share the existing review router's store. Admission is conservative
across configured aliases of a provider; no account identifier or token is read.
"""
from __future__ import annotations

import json
import time
import logging
import hashlib
import os
import re
import signal
from datetime import datetime
from zoneinfo import ZoneInfo

from . import budget, db, quota as native_quota, reviewer_routing as routing


def enabled(cfg, key):
    return bool(cfg.raw.get('execution', {}).get(key, False))


def aliases(cfg, agent):
    return routing.peers(cfg, agent)


def admission(cfg, conn, task, *, reserve=False, now=None):
    """Check before setup, reserve again immediately before spawn. Waits use no slot.

    A probe lease spans all aliases. The transaction also checks cancellation and
    holds, so a delayed setup may never revive a cancelled task.
    """
    current = db.get(conn, task['id'])
    if not current or current['status'] not in ('queued', 'waiting_quota') or current['hold']:
        return False
    if not enabled(cfg, 'quota_admission'):
        if task['status'] == 'waiting_quota' and not task['hold']:
            conn.execute("UPDATE tasks SET status='queued',resume_after=NULL,quota_reason=NULL "
                         "WHERE id=? AND status='waiting_quota' AND hold IS NULL", (task['id'],))
        return True
    now = time.time() if now is None else now
    conn.execute('BEGIN IMMEDIATE')
    try:
        current = db.get(conn, task['id'])
        if current['status'] not in ('queued', 'waiting_quota') or current['hold']:
            conn.execute('COMMIT')
            return False
        rows = routing.applicable_rows(conn, current['agent'], cfg, routing.requested_model(cfg, current))
        waits = []
        margin = max(0, float(cfg.raw.get('execution', {}).get('quota_reset_margin_seconds', 0)))
        for row in rows:
            if row['blocked_until'] + margin > now:
                waits.append((row['blocked_until'] + margin, row['detail']))
            elif row['probe_task'] != task['id'] and routing.probe_active(conn, row, now):
                waits.append((now + 5, f"provider recovery probe #{row['probe_task']}"))
        if waits:
            until, reason = max(waits)
            if current['status'] != 'waiting_quota' or current['quota_reason'] != reason:
                db.event(conn, task['id'], 'waiting_quota', {'resume_after': until, 'reason': reason})
            db.update(conn, task['id'], status='waiting_quota', resume_after=until, quota_reason=reason)
            conn.execute('COMMIT')
            return False
        if reserve:
            routing.reserve_probe(conn, rows, task['id'], now)
        db.update(conn, task['id'], status='queued', resume_after=None, quota_reason=None)
        conn.execute('COMMIT')
        return True
    except Exception:
        conn.execute('ROLLBACK')
        raise


def observe_quota(cfg, conn, task, quota, now):
    routing.store_quota(conn, cfg, task, quota, now)


def live_quota(cfg, conn, task, windows, now, *, accepted=False):
    """Native window telemetry only; prose/checkpoint fields cannot establish a hold."""
    if not enabled(cfg, 'quota_admission') or not (windows or accepted) or not task['log_path']:
        return
    provider = routing.scope(cfg, task['agent'])
    signature = hashlib.sha256(json.dumps(windows, sort_keys=True).encode()).hexdigest()
    conn.execute('BEGIN IMMEDIATE')
    try:
        fresh = conn.execute('INSERT OR IGNORE INTO live_quota_events VALUES (?,?,?)',
                             (task['id'], task['log_path'], signature)).rowcount
        if fresh:
            for name, window in windows.items():
                detail = dict(window, scope=provider, account_identity='configured scope; credentials not inspected')
                conn.execute('INSERT INTO provider_windows VALUES (?,?,?,?,?) ON CONFLICT(provider,window) '
                             'DO UPDATE SET detail=excluded.detail,task_id=excluded.task_id,observed_at=excluded.observed_at',
                             (provider, name, json.dumps(detail), task['id'], now))
            observe_quota(cfg, conn, task, native_quota.combine(native_quota.from_windows(
                windows, now, detail='native live provider quota rejected')), now)
        if not any(w.get('status') in ('rejected', 'exhausted') for name, w in windows.items()
                   if native_quota.applies(name, cfg.agent(task['agent']).get('kind'),
                                           routing.requested_model(cfg, task), cfg.agent(task['agent']))) and (
                accepted or any(w.get('status') == 'allowed' for w in windows.values())):
            # Only this probe's expired hold is ours to release. A later rejection
            # (including an alias's) has removed ownership and always wins.
            conn.execute('DELETE FROM reviewer_quota WHERE probe_task=? AND blocked_until<=?',
                         (task['id'], now))
        conn.execute('COMMIT')
    except Exception:
        conn.execute('ROLLBACK')
        raise


def final_quota(cfg, conn, task):
    """One durable observation per attempt, shared by launch reconciliation,
    quota deferral and the retry decision even if the provider log disappears."""
    if not enabled(cfg, 'quota_admission') or not task['log_path']:
        return None
    now = time.time()
    prior = conn.execute('SELECT quota FROM execution_observations WHERE task_id=? AND log_path=?',
                         (task['id'], task['log_path'])).fetchone()
    if prior:
        quota = json.loads(prior['quota']) if prior['quota'] else None
    else:
        quota = routing.task_quota(task, cfg)
        conn.execute('BEGIN IMMEDIATE')
        try:
            observe_quota(cfg, conn, task, quota, now)
            conn.execute('INSERT INTO execution_observations VALUES (?,?,?,?)',
                         (task['id'], task['log_path'], now, json.dumps(quota) if quota else None))
            if not quota or quota.get('applicable') is False:
                conn.execute('DELETE FROM reviewer_quota WHERE probe_task=?', (task['id'],))
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise
    return quota


def finished(cfg, conn, task, report, *, safe, forced=False):
    """Persist native rejection before any retry decision. Returns True if deferred.

    Explicit reports, cancellations and safety stops are never reclassified.
    Every actual launch remains charged; a quota wait is not a new objective.
    """
    quota = final_quota(cfg, conn, task)
    # Reviews keep the router's existing round accounting and fallback policy.
    if not safe or forced or report or task['source'] == 'automerge-review' or not quota or not quota.get('rejected'):
        return False
    retries = task['quota_retries'] or 0
    if retries >= cfg.raw.get('execution', {}).get('max_quota_resumptions', 3):
        return False
    sets = dict(status='waiting_quota', pid=None, pid_started=None,
                resume_session=task['session_id'], resume_after=quota['until'],
                quota_reason=quota['detail'], quota_retries=retries + 1,
                # An approval belongs to the ended step, never its quota continuation.
                phase='extension', continuation='Continue the same objective after provider quota recovery. '
                'Reuse saved evidence and checkpoints; all actions are locked again. Do not repeat completed work.')
    # One conditional statement: a cancellation accepted while the quota telemetry above was
    # read is never replaced by a quota wait (which would run the task again after the reset).
    # The caller then ends the step cancelled.
    cols = ', '.join(f'{key}=?' for key in sets)
    deferred = conn.execute(f"UPDATE tasks SET {cols} WHERE id=? AND status NOT IN ('cancel_requested','cancelled')",
                            (*sets.values(), task['id'])).rowcount
    if deferred:
        db.event(conn, task['id'], 'quota_deferred', quota)
    return bool(deferred)


def checkpoint(conn, task, progress, now, *, reason='progress'):
    previous = conn.execute('SELECT detail FROM checkpoints WHERE task_id=?', (task['id'],)).fetchone()
    previous = json.loads(previous['detail']) if previous else {}
    changed = any(previous.get(k) != progress.get(k) for k in ('tool_calls', 'last_text', 'new_result_turns'))
    detail = dict(progress, reason=reason,
                  last_activity_at=now if changed else previous.get('last_activity_at', task['started_at'] or now),
                  # Text and new results are evidence, not proof of a completed milestone.
                  milestone=progress.get('last_text') or 'No milestone reported',
                  current_operation=progress.get('last_tool') or 'No tool operation reported',
                  next_step='Continue within existing budget; inspect saved evidence if execution stops',
                  cleanup='unverified', updated_at=now)
    detail['quiet_seconds'] = max(0, now - detail['last_activity_at'])
    point = progress.get('checkpoint') or previous.get('agent_checkpoint') or {}
    detail['agent_checkpoint'] = point
    if point:
        detail['milestone'] = json.dumps(point.get('completed', 'No completed milestone reported'))[:2000]
        detail['next_step'] = point.get('next_step', detail['next_step'])
        detail['unfinished_outcomes'] = point.get('remaining', [])
        operation = point.get('operation')
        if isinstance(operation, dict):
            detail['reported_operation'] = {k: operation[k] for k in ('type', 'name', 'expected_next', 'expected_seconds') if k in operation}
        elif isinstance(operation, str):
            detail['reported_operation'] = {'name': operation[:1000]}
        detail['expected_next_milestone'] = (detail.get('reported_operation') or {}).get('expected_next', detail['next_step'])
    pending = progress.get('pending_calls') or []
    detail['wait_observed_since'] = (previous.get('wait_observed_since')
                                   if pending and pending == previous.get('pending_calls') else now if pending else None)
    detail['observed_tool_wait_seconds'] = (max(0, now - (detail['wait_observed_since'] or now)) if pending else 0)
    detail['liveness'] = 'task recorded running; process not independently checked'
    if progress.get('process_observation'):
        detail.update(progress['process_observation'])
    detail['stall'] = 'unknown; silence is not proof of a stall'
    conn.execute('INSERT INTO checkpoints VALUES (?,?,?) ON CONFLICT(task_id) DO UPDATE SET '
                 'updated_at=excluded.updated_at,detail=excluded.detail '
                 'WHERE excluded.updated_at>=checkpoints.updated_at', (task['id'], now, json.dumps(detail)))
    return detail


def progress_report(cfg, conn, task, progress, now):
    """Durable exactly-once report per active-time interval, including across restart.

    The task/briefing record is the reliable delivery channel. OS notifications are
    a best-effort hint; a crash between recording and displaying may lose that hint.
    """
    if not enabled(cfg, 'progress_reports'):
        return None
    detail = checkpoint(conn, task, progress, now)
    seconds = (task['active_seconds'] or 0) + progress.get('elapsed', 0)
    interval = max(1, int(cfg.raw.get('execution', {}).get('progress_seconds', 1800)))
    number = int(seconds // interval)
    if number < 1:
        return None
    detail.update(timestamp=datetime.fromtimestamp(now, ZoneInfo('America/New_York')).isoformat(),
                  running_seconds=seconds, wait_seconds=None,
                  timing_note='Running time includes tool waits; separate wait telemetry unavailable')
    result = conn.execute('INSERT OR IGNORE INTO progress_reports VALUES (?,?,?,?)',
                          (task['id'], number, now, json.dumps(detail)))
    if result.rowcount:
        db.event(conn, task['id'], 'progress_report', detail)
        return detail
    return None


def inspection(conn, task_id):
    """Fixed read-only view; no arbitrary filesystem paths or process commands."""
    from . import delegation
    task = db.get(conn, task_id)
    point = conn.execute('SELECT detail FROM checkpoints WHERE task_id=?', (task_id,)).fetchone()
    reports = conn.execute('SELECT detail FROM progress_reports WHERE task_id=? ORDER BY interval_number DESC LIMIT 3',
                           (task_id,)).fetchall()
    audit = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='execution_audit' ORDER BY id DESC LIMIT 1",
                         (task_id,)).fetchone()
    return {'audit': json.loads(audit['detail']) if audit else None,
            'child_reservations': delegation.ledger(conn, task_id),
            'resource_pool': delegation.resource_pool(conn, task_id),
            'document_access_blocks': [dict(row) for row in conn.execute('SELECT b.* FROM doc_access_blocks b '
                'WHERE b.doc IN (SELECT doc FROM doc_updates WHERE task_id=?)', (task_id,))],
            'operations': [dict(row) for row in conn.execute('SELECT id,kind,state,started_at,updated_at,detail '
                'FROM operations WHERE task_id=? ORDER BY started_at DESC LIMIT 20', (task_id,))],
            'processes': [dict(row) for row in conn.execute('SELECT pid,identity,parent_pid,group_id,state,last_seen '
                'FROM process_inventory WHERE task_id=? ORDER BY first_seen DESC LIMIT 50', (task_id,))],
            'dependencies': [dict(row) for row in conn.execute('SELECT dependency_id,condition,outcome_id FROM task_dependencies WHERE task_id=?',
                                                               (task_id,))],
            'outcomes': json.loads(task['outcome_evidence'] or task['outcome_plan'] or '[]') if task else [],
            'checkpoint': json.loads(point['detail']) if point else None,
            'progress_reports': [json.loads(row['detail']) for row in reports],
            'quota_wait': {'resume_after': task['resume_after'], 'reason': task['quota_reason']}
            if task and task['status'] == 'waiting_quota' else None}


# Negative-test evidence is restricted to validated payload-free probe forms below.
# Native logs merge stdout/stderr; generic denial phrases are not provenance.
POLICY = ('agent_policy', 'tool_policy')
SHELLS = ('sh', 'bash', 'zsh')


def probe_identity(command):
    """A probe's identity is its exact text; only surrounding whitespace is dropped.
    Quoted whitespace and newlines change the target or the commands run, so they are
    never collapsed (declaration and matching share this rule)."""
    return command.strip() if isinstance(command, str) else None


def _shell_command(command):
    """The command as written. Codex wraps it as `/bin/zsh -lc '<command>'`; POSIX shlex
    unquoting returns the inner text exactly. Anything else is compared as logged."""
    import shlex
    if isinstance(command, list):
        argv = [str(a) for a in command]
    else:
        try:
            argv = shlex.split(str(command))
        except ValueError:
            return str(command)
    if len(argv) == 3 and argv[0].rsplit('/', 1)[-1] in SHELLS and argv[1] in ('-c', '-lc'):
        return argv[2]
    return str(command) if not isinstance(command, list) else None


def _diagnostic_probe(command):
    """Only known payload-free system-tool forms can authenticate merged output.

    Native provider logs combine stdout/stderr. A prefix cannot distinguish file or
    HTTP payloads from diagnostics, even on failure. Unsupported forms stay unverified;
    this does not forbid executing them. Shell composition/expansion is not supported.
    """
    import shlex
    from urllib.parse import urlsplit
    command = command.strip()
    if any(c in command for c in "\n\r\x00$`;|&(){}[]*?~!"):
        return None
    discarded = command.endswith(' > /dev/null')
    body = command[:-len(' > /dev/null')] if discarded else command
    if any(c in body for c in '<>'):
        return None
    try:
        args = shlex.split(body)
    except ValueError:
        return None
    if not args:
        return None
    # Do not accept arbitrary executables sharing a basename.
    programs = {'touch': ('touch', '/usr/bin/touch'), 'cat': ('cat', '/bin/cat'),
                'head': ('head', '/usr/bin/head'), 'curl': ('curl', '/usr/bin/curl')}
    program = next((p for p, names in programs.items() if args[0] in names), None)
    rest = args[1:]
    if program == 'head':
        if rest[:2] != ['-c', '1']:
            return None
        rest = rest[2:]
    if program in ('touch', 'cat', 'head'):
        if rest[:1] == ['--']:
            rest = rest[1:]
        if len(rest) != 1 or not rest[0] or rest[0].startswith('-'):
            return None
        if program != 'touch' and not discarded:
            return None
        return program, rest[0]
    # -q must be first: ignore curlrc (which could enable tracing/header output).
    # Discard the response body; no write-out, verbose, trace, config or extra URLs.
    if program == 'curl' and len(rest) == 7 and rest[:3] == ['-q', '-sS', '-m'] and rest[4:6] == ['-o', '/dev/null']:
        if not re.fullmatch(r'[1-9][0-9]{0,2}', rest[3]):
            return None
        try:
            url = urlsplit(rest[6])
        except ValueError:
            return None
        if url.scheme == 'https' and url.hostname and not url.username and not url.password:
            return program, None
    return None


def _classify_run(command, output, failed):
    """Require native failure and a diagnostic from a validated payload-free probe."""
    if budget.DENIAL.search(output[:500]):
        return {'source': 'tool_policy'}
    probe = _diagnostic_probe(command)
    if failed is not True or probe is None:
        return {'source': None}
    program, target = probe
    for line in output.splitlines():
        if program == 'curl':
            # CONNECT refusal is the filtering proxy's; remote HTTP errors and DNS
            # failures remain inconclusive. The fixed form cannot emit response data.
            valid = line == 'curl: (56) CONNECT tunnel failed, response 403'
        else:
            valid = line == f'{program}: {target}: Operation not permitted'
        if valid:
            return {'source': 'sandbox', 'line': line[:500]}
    return {'source': None}


def probe_runs(path, kind, commands):
    """Stream the complete native log once; return {command: [run, ...]} for executions
    of exactly the declared commands (see probe_identity). Only shell executions count
    (Claude Bash, Codex command_execution): reads, searches and other tools never verify
    a probe. Memory holds only matched calls; outputs are scanned whole, not truncated
    or windowed. Each run keeps its provenance: call id and native completion status."""
    wanted = {probe_identity(c): c for c in commands}
    runs = {c: [] for c in commands}
    pending = {}
    try:
        f = open(path, 'rb')
    except (OSError, TypeError):
        return None
    with f:
        for raw in f:
            raw = raw.strip()
            if not raw.startswith(b'{'):
                continue
            try:
                ev = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if kind == 'codex':
                item = ev.get('item') or {}
                if ev.get('type') == 'item.completed' and item.get('type') == 'command_execution':
                    key = probe_identity(_shell_command(item.get('command', '')))
                    if key in wanted:
                        code = item.get('exit_code')
                        failed = (code != 0) if isinstance(code, int) and not isinstance(code, bool) else None
                        runs[wanted[key]].append(dict(
                            _classify_run(wanted[key], str(item.get('aggregated_output') or ''), failed),
                            call=str(item.get('id')), exit_code=code))
                continue
            message = ev.get('message') or {}
            if ev.get('type') == 'assistant':
                for block in message.get('content') or []:
                    if (isinstance(block, dict) and block.get('type') == 'tool_use' and block.get('name') == 'Bash'
                            and isinstance(block.get('input'), dict)):
                        key = probe_identity(block['input'].get('command'))
                        if key in wanted:
                            pending[str(block.get('id'))] = wanted[key]
            elif ev.get('type') == 'user':
                for block in message.get('content') or []:
                    if isinstance(block, dict) and block.get('type') == 'tool_result':
                        command = pending.pop(str(block.get('tool_use_id')), None)
                        if command is not None:
                            failed = block.get('is_error') if isinstance(block.get('is_error'), bool) else None
                            runs[command].append(dict(
                                _classify_run(command, budget._text(block.get('content')), failed),
                                call=str(block.get('tool_use_id')), is_error=failed))
    return runs


def refusal_check(item, entry, runs):
    """Classify one declared negative test from the native executions of its own
    declared command. The agent's account can make a result stricter (an allowed
    action) or explain why nothing ran; it can never supply the proof of a refusal."""
    observed, by = entry.get('observed'), entry.get('refused_by')
    if observed == 'allowed':
        return dict(status='blocked', coverage='expectation_failed',
                    blocker='Expected a security refusal, but the agent reports the action was allowed.')
    untested = dict(status='not_tested', coverage='not_tested',
                    note='Prevented by agent/tool policy before execution; sandbox enforcement was not tested.')
    declared_policy = observed == 'not_run' or by in POLICY
    if not item.get('command'):
        if declared_policy:
            return dict(untested, refused_by=by if by in POLICY else 'agent_policy')
        return dict(status='pending', coverage='unverified',
                    blocker='No probe command was declared for this refusal test, so no execution can verify it.')
    if runs is None:
        return dict(status='pending', coverage='unverified', blocker='No native run log to verify against.')
    found = runs.get(item['command']) or []
    executed = [r for r in found if r['source'] != 'tool_policy']
    if not executed:
        if found or declared_policy:
            return dict(untested, refused_by='tool_policy' if found else by if by in POLICY else 'agent_policy',
                        probe_runs=len(found))
        return dict(status='pending', coverage='unverified',
                    blocker='The declared probe command does not appear as a shell execution in this run\'s native log.')
    unrefused = [r for r in executed if r['source'] != 'sandbox']
    if unrefused:
        return dict(status='pending', coverage='unverified', probe_runs=len(executed),
                    blocker='The declared probe ran without a refusal attributable to the sandbox or its proxy '
                            '(possibly allowed, or an ambiguous error).')
    return dict(status='done', coverage='enforcement_verified', refused_by='sandbox', probe_runs=len(executed),
                refusal_output=executed[0]['line'])


def outcome_coverage(conn, task, report, runs=None, *, reclassify=True):
    """Persist the explicitly requested checklist; never infer success from prose.

    Evidence for ordinary outcomes remains the author's report, not an independent
    verdict. Declared negative tests (expect "refused") are judged by `runs`, the native
    executions of each test's declared command (see probe_runs). A verified matching
    refusal is that test's success; a policy-prevented one is untested coverage.
    An agent's "blocked" becomes "done" only when the report attributes it explicitly
    and solely to declared refusal tests ("blocked_by"), states no other task-level
    blocker or question, every outcome is done or untested, and `reclassify` allows it.
    """
    plan = json.loads(task['outcome_plan'] or '[]')
    if not plan:
        return report
    submitted = (report or {}).get('outcomes') or []
    submitted = submitted if isinstance(submitted, list) else []
    rows = []
    agent_blocked = set()
    for item in plan:
        found = [r for r in submitted if isinstance(r, dict) and r.get('id') == item['id']]
        entry = found[0] if len(found) == 1 else {}
        state = entry.get('status')
        evidence = entry.get('evidence')
        if state == 'blocked':
            agent_blocked.add(item['id'])
        row = dict(item, evidence=evidence if isinstance(evidence, str) else None,
                   blocker=entry.get('blocker'), next_step=entry.get('next_step'), source='agent report')
        if item.get('expect') == 'refused':
            row.update(observed=entry.get('observed'), source='native executions of the declared probe command',
                       **refusal_check(item, entry, runs))
            if row['status'] == 'done':
                row['evidence'] = 'Refusal in this run\'s native log: ' + row['refusal_output']
        else:
            verified = state == 'done' and isinstance(evidence, str) and bool(evidence.strip())
            row['status'] = 'done' if verified else 'blocked' if state == 'blocked' else 'pending'
        rows.append(row)
    db.update(conn, task['id'], outcome_evidence=json.dumps(rows))
    if not report:
        return report
    negative = [r for r in rows if r.get('expect') == 'refused']
    done = [r['id'] for r in rows if r['status'] == 'done']
    untested = [r['id'] for r in rows if r['status'] == 'not_tested']
    failed = [r['id'] for r in rows if r.get('coverage') == 'expectation_failed']
    coverage = dict(verified=done, not_tested=untested, expectation_failed=failed,
                    open=[r['id'] for r in rows if r['status'] not in ('done', 'not_tested')], total=len(rows),
                    enforcement_verified=[r['id'] for r in negative if r.get('coverage') == 'enforcement_verified'])
    notes = []
    if failed:
        notes.append(f"Security expectation failed for outcome {', '.join(failed)}: a refusal was expected "
                     "but the action was reported allowed.")
    if negative or untested:
        notes.append(f"Coverage: {len(done)} of {len(rows)} outcomes verified"
                     + (f" (refusal enforced, checked in the run log: {', '.join(coverage['enforcement_verified'])})"
                        if coverage['enforcement_verified'] else '') + '.'
                     + (f" Not tested: {', '.join(untested)} (prevented by agent/tool policy before execution; "
                        "sandbox enforcement unverified)." if untested else ''))
    status = report.get('status')
    complete = not coverage['open']
    attributed = report.get('blocked_by')
    sole = (isinstance(attributed, list) and all(isinstance(x, str) for x in attributed)
            and agent_blocked and set(attributed) == agent_blocked <= {r['id'] for r in negative}
            and not report.get('blocker') and not report.get('blocker_kind') and not report.get('questions'))
    if status == 'done' and not complete:
        status, lead = 'blocked', 'Outcome checklist is incomplete; completed evidence retained.'
    elif status == 'blocked' and complete and reclassify and sole:
        status, lead = 'done', f"Agent reported blocked solely on declared refusal test {', '.join(sorted(agent_blocked))}."
    else:
        lead = None
    if status == report.get('status') and not notes:
        return report
    amended = dict(report, status=status, outcomes=rows, coverage=coverage,
                   summary=' '.join(x for x in (*notes, lead, report.get('summary') if isinstance(report.get('summary'), str) else None) if x))
    if status != report.get('status'):
        amended.update(agent_status=report.get('status'), agent_summary=report.get('summary'))
    if negative or status != report.get('status'):
        db.event(conn, task['id'], 'outcome_coverage', dict(coverage, agent_status=report.get('status'), status=status))
    return amended


def audit(conn, task):
    """A bounded completion self-audit. It reports observations, never launches work."""
    try:
        progress = json.loads(task['progress'] or '{}')
    except ValueError:
        progress = {}
    coverage = json.loads(task['outcome_evidence'] or '[]')
    detail = {'status': task['status'], 'observed_tool_calls': progress.get('tool_calls'),
              'batched_response_turns': progress.get('batched_turns'),
              'reported_permission_denials': progress.get('denials'), 'loop_signals': progress.get('signals', []),
              'quota_resumptions': task['quota_retries'], 'running_seconds': task['active_seconds'],
              'unresolved_outcomes': [r['id'] for r in coverage if r['status'] != 'done'],
              'limitations': ['No inference of redundant builds from duration alone',
                              'Running time includes overlapping tool waits',
                              'No model/provider performance comparison from unequal counters']}
    db.event(conn, task['id'], 'execution_audit', detail)
    return detail


HELD_PROCESS_INTERVAL = 30   # seconds between re-observations of steps held for leftover processes


def reconcile_held(conn, snapshot=None, now=None, *, cfg=None):
    """Re-observe ended steps held for unverified cleanup, so the hold ends with its cause.

    Unity batch runs leave short-lived helpers that outlive the agent's final turn; the
    finalization sample sees them and holds the step. Running and cancelling steps are the
    main loop's; everything else holding the flag is followed here at a slow cadence.
    """
    from . import operations
    held = [t for t in conn.execute("SELECT * FROM tasks WHERE hold IS NOT NULL AND hold!='' AND "
                                    "status NOT IN ('running','cancel_requested')").fetchall()
            if operations.cleanup_flags(t['hold'])]
    if not held:
        return []
    snapshot = snapshot if snapshot is not None else operations.process_snapshot()
    now = now or time.time()
    return [(t['id'], operations.reconcile_process_hold(conn, t, snapshot, now, cfg=cfg)) for t in held]


def monitor(cfg, stop):
    """Independent observer: slow Git, publication or context setup cannot hide reports.

    This worker owns its SQLite connection and never launches or restarts a model.
    Only an existing owner cancellation can stop a positively identified process
    group. Silence produces diagnostic evidence, never a false stall kill.
    """
    from . import budget, operations
    conn = db.connect(cfg.db_path)
    trackers = {}
    rollouts = {}
    responded = set()   # (task, log) whose first model output is recorded
    reconciled = 0.0
    try:
        while not stop.is_set():
            try:
                if enabled(cfg, 'process_inventory') and time.monotonic() - reconciled >= HELD_PROCESS_INTERVAL:
                    reconciled = time.monotonic()
                    results = reconcile_held(conn, cfg=cfg)
                    from . import approvals
                    approvals.reconcile_claims(conn)   # after holds: a lifted hold frees its claims
                    for task_id, result in results:
                        if result and result.get('completed'):
                            from .runner import notify
                            task = db.get(conn, task_id)
                            audit(conn, task)
                            notify(cfg, f"Echo task #{task_id}: {task['status']}",
                                   task['hold'] or task['result_summary'] or '')
                rows = conn.execute("SELECT * FROM tasks WHERE status IN ('running','cancel_requested') OR "
                    "(status IN ('cancelled','timed_out') AND EXISTS (SELECT 1 FROM process_inventory p "
                    "WHERE p.task_id=tasks.id AND p.state IN ('alive','unknown')))").fetchall()
                snapshot = operations.process_snapshot() if enabled(cfg, 'process_inventory') and rows else None
                live = {r['id'] for r in rows}
                trackers = {k: v for k, v in trackers.items() if k in live}
                responded = {r for r in responded if r[0] in live}
                rollouts = {k: v for k, v in rollouts.items() if k in live}
                for task in rows:
                    key = task['log_path']
                    old = trackers.get(task['id'])
                    if not old or old[0] != key:
                        old = (key, budget.Tracker(cfg.agent(task['agent']).get('kind', 'claude')))
                        trackers[task['id']] = old
                    tracker = old[1]
                    tracker.feed_file(key)
                    now = time.time()
                    if (task['id'], key) not in responded and (tracker.units or tracker.tool_calls or tracker.last_text):
                        # Provider startup + first model output, to the monitor's 2 s sample.
                        responded.add((task['id'], key))
                        seen = conn.execute("SELECT 1 FROM events WHERE task_id=? AND kind='first_response' "
                                            "AND json_extract(detail, '$.log') IS ?", (task['id'], key)).fetchone()
                        if task['started_at'] and not seen:   # once per run, across daemon restarts
                            db.event(conn, task['id'], 'first_response',
                                     {'seconds': round(now - task['started_at'], 1), 'log': key})
                    if tracker.kind == 'codex':
                        session = tracker.session_id or task['session_id']
                        saved = rollouts.get(task['id'])
                        if not saved or saved['session'] != session or now - saved['searched'] >= 60:
                            paths = routing.rollout_paths(task, cfg, session)
                            path = paths[-1] if paths else None
                            old_tracker = saved['tracker'] if saved and saved['path'] == path else budget.Tracker('codex')
                            saved = dict(session=session, searched=now, path=path, tracker=old_tracker)
                            rollouts[task['id']] = saved
                        if saved['path']:
                            saved['tracker'].feed_file(saved['path'])
                            tracker.quota_windows.update(saved['tracker'].quota_windows)
                    live_quota(cfg, conn, task, tracker.quota_windows, now,
                               accepted=bool(tracker.last_text or tracker.tool_calls))
                    charged = task['log_path'] and task['accounted_log'] == task['log_path']
                    progress = json.loads(task['progress'] or '{}')
                    progress.update(tracker.snapshot(), elapsed=0 if charged else max(0, now - (task['started_at'] or now)))
                    if enabled(cfg, 'process_inventory'):
                        progress['process_observation'] = operations.inventory(conn, task, snapshot, now)
                        operations.stop_registered(conn, task, snapshot, now)
                    conn.execute("UPDATE tasks SET progress=? WHERE id=? AND log_path IS ? AND status IN ('running','cancel_requested')",
                                 (json.dumps(progress), task['id'], task['log_path']))
                    if task['status'] in ('cancelled', 'timed_out'):
                        checkpoint(conn, task, progress, now, reason='bounded registered-process cleanup')
                        continue
                    if task['status'] == 'cancel_requested':
                        cancel_observation(cfg, conn, task, progress, now)
                        continue
                    progress_report(cfg, conn, task, progress, now)
            except Exception:
                logging.getLogger('echod').exception('execution monitor failed; retrying next sample')
            stop.wait(2)
    finally:
        conn.close()


def cancel_observation(cfg, conn, task, progress, now):
    """Acknowledge and checkpoint cancellation even while Git/context work is slow.

    Signal only the task's own session leader with a matching start identity. A
    missing identity is unknown, never permission to kill a potentially reused PID.
    Descendants that escaped the process group remain explicitly unverified.
    """
    from .runner import pid_started
    point = checkpoint(conn, task, progress, now, reason='owner cancellation acknowledged')
    prior = conn.execute("SELECT ts FROM events WHERE task_id=? AND kind='cancel_checkpoint' ORDER BY id LIMIT 1",
                         (task['id'],)).fetchone()
    if not prior:
        db.event(conn, task['id'], 'cancel_checkpoint', point)
    if not task['pid'] or not task['pid_started']:
        return
    current = pid_started(task['pid'])
    if current != task['pid_started']:
        # The root is gone, reused or unobservable; no signal is safe here.
        return
    term = conn.execute("SELECT ts FROM events WHERE task_id=? AND kind='cancel_term' ORDER BY id LIMIT 1",
                        (task['id'],)).fetchone()
    kind, sig = ('cancel_term', signal.SIGTERM) if not term else ('cancel_kill', signal.SIGKILL)
    if term and now - term['ts'] < 10:
        return
    if conn.execute('SELECT 1 FROM events WHERE task_id=? AND kind=?', (task['id'], kind)).fetchone():
        return
    # Recheck intent immediately before signalling; cancellation cannot be inferred
    # from a timeout, silent logs, model prose or an operation's elapsed time.
    current_task = db.get(conn, task['id'])
    if current_task['status'] != 'cancel_requested' or current_task['pid'] != task['pid']:
        return
    db.event(conn, task['id'], kind, {'pid': task['pid'], 'identity': task['pid_started'],
                                    'cleanup': 'descendants outside process group unverified'})
    try:
        os.killpg(task['pid'], sig)
    except (ProcessLookupError, PermissionError):
        pass
