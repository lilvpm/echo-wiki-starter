"""Durable provider quota observations and independent reviewer selection.

Only provider telemetry establishes quota exhaustion, never an agent's prose.
This controls review admission, not permissions or model/billing preferences.
"""
from __future__ import annotations
import hashlib
import json
import re
import time
from . import quota as native_quota

POLICY = 'infrastructure-quota-fallback-v2'
PROBE_SECONDS = 60  # admission lease, never the duration of the admitted task


def probe_active(conn, row, now):
    if not row['probe_task']:
        return False
    task = conn.execute('SELECT status FROM tasks WHERE id=?', (row['probe_task'],)).fetchone()
    # Legacy rows get a bounded lease measured from their known reset, not an
    # unbounded lock until a possibly hours-long task produces a report.
    until = row['probe_until'] if row['probe_until'] is not None else row['blocked_until'] + PROBE_SECONDS
    return bool(task and task['status'] in ('queued', 'waiting_quota', 'running', 'cancel_requested')
                and until > now)


def scope(cfg, agent):
    value = cfg.agent(agent)
    return value.get('kind', agent) + ':' + value.get('quota_scope', 'shared-unknown')


def peers(cfg, agent):
    if cfg is None:
        return [agent]
    return [name for name in cfg.raw.get('agents', {}) if scope(cfg, name) == scope(cfg, agent)]


def rollout_paths(task, cfg, session):
    """Only the known session's telemetry; never read credentials or other sessions."""
    if not isinstance(session, str) or not re.fullmatch(r'[a-zA-Z0-9-]+', session):
        return []
    from .config import expand
    from .codex_sandbox import sessions_of
    legacy = expand(cfg.agent(task['agent']).get('sessions_dir', '~/.codex/sessions'))
    if cfg.profile(task['profile']).get('sandbox_bash'):
        # Sandboxed Codex runs keep their sessions in the daemon-owned homes of the folder
        # they ran in: the task's worktree, or the workspace itself where there is none (a
        # review's apart from other work's). A run from before its profile was sandboxed is
        # still in the owner's Codex home.
        where = task['workdir'] or cfg.workspace(task['workspace'])['path']
        own = sessions_of(cfg, where, session, dict(task).get('source') == 'automerge-review')
        if own:
            return own
    return sorted(legacy.glob(f'*/*/*/rollout-*-{session}.jsonl'))


def quota_from_log(path, now, *, complete=False, live_signatures=None):
    """Parse native telemetry; migration requires a complete, readable source log.

    Normal terminal reads remain bounded to 2 MiB. Complete reads stream lines and
    fail closed on malformed records. When supplied, every persisted live snapshot
    signature must be reproduced from the same stream used to reconstruct holds;
    valid JSONL alone cannot establish that whole records were retained.
    """
    if live_signatures is not None and not complete:
        raise ValueError('live evidence verification requires a complete log read')
    missing = set(live_signatures or ())
    # Acceptance before the first quota frame can persist an empty snapshot.
    missing.discard(hashlib.sha256(json.dumps({}, sort_keys=True).encode()).hexdigest())
    current_snapshot, legacy_snapshot = {}, {}
    observed, latest_windows, last_rejected = [], {}, []
    try:
        with open(path, 'rb') as f:
            if not complete:
                f.seek(0, 2); size = f.tell(); f.seek(max(0, size - 2 * 1024 * 1024))
            for line in f:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    if complete:
                        raise ValueError('incomplete quota source log')
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get('type') == 'rate_limit_event':
                    info = event.get('rate_limit_info') or {}
                    windows = native_quota.claude_windows(info)
                    if missing:
                        # Both deployed and window-aware Tracker projections are
                        # supported. The old tracker omitted the top-level window
                        # whenever unifiedWindows existed. Hashes cover cumulative
                        # snapshots, not isolated events or provider_windows' last row.
                        legacy = info.get('unifiedWindows') or {info.get('rateLimitType', 'unknown'): info}
                        for snapshot, update in ((current_snapshot, windows), (legacy_snapshot, legacy)):
                            snapshot.update({name: {k: w.get(k) for k in ('status', 'resetsAt', 'utilization')}
                                             for name, w in update.items()})
                            missing.discard(hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest())
                    last_rejected = native_quota.from_windows(windows, now, expired_backoff=True)
                    observed.extend(last_rejected)
                elif event.get('type') == 'event_msg':
                    payload = event.get('payload') or {}
                    if payload.get('type') == 'token_count' and payload.get('rate_limits'):
                        limits = payload['rate_limits']
                        windows = {str(limits.get('limit_id', 'default')) + ':' + name:
                                   {'status': 'exhausted', 'resetsAt': w.get('resets_at')}
                                   for name, w in limits.items() if isinstance(w, dict)
                                   and isinstance(w.get('used_percent'), (int, float)) and w['used_percent'] >= 100}
                        latest_windows[limits.get('limit_id', 'default')] = native_quota.from_windows(
                            windows, now, detail='provider quota window exhausted')
                else:
                    error = None
                    if event.get('type') == 'result' and event.get('api_error') == 'usage_limit_reached':
                        error = {'message': 'usage_limit_reached'}
                    elif event.get('type') in ('error', 'turn.failed'):
                        candidate = event.get('error') or event.get('message') or {}
                        if re.search(r"usage_limit_reached|insufficient_quota|you(?:'ve| have) (?:hit|reached) (?:your |the )?usage limit",
                                     json.dumps(candidate), re.I):
                            error = candidate
                    reset = (error.get('resets_at') or error.get('reset_at')) if isinstance(error, dict) else None
                    # A different explicit reset is additional, unidentified evidence;
                    # never attribute it to the preceding model-only rejection.
                    if error is not None and (not last_rejected or (native_quota.timestamp(reset) is not None
                            and reset not in {h['explicit_reset'] for h in last_rejected})):
                        observed.extend(native_quota.from_windows({'unknown': {'status': 'rejected', 'resetsAt': reset}},
                                        now, detail='provider error: usage_limit_reached', expired_backoff=True))
    except (OSError, TypeError, AttributeError):
        if complete:
            raise ValueError('missing quota source log')
        return None
    if missing:
        raise ValueError('retained live quota snapshots are missing from the source log')
    return native_quota.combine(observed + [w for windows in latest_windows.values() for w in windows])


def task_quota(task, cfg=None):
    finished = task['finished_at'] or time.time()
    quota = quota_from_log(task['log_path'], finished)
    if cfg and cfg.agent(task['agent']).get('kind') == 'codex' and task['session_id']:
        from .config import expand
        session = task['session_id']
        if re.fullmatch(r'[a-zA-Z0-9-]+', session):
            root = expand(cfg.agent(task['agent']).get('sessions_dir', '~/.codex/sessions'))
            paths = list(root.glob(f'*/*/*/rollout-*-{session}.jsonl'))
            paths += list((cfg.state_dir / 'codex-homes').glob(f'*/sessions/*/*/*/rollout-*-{session}.jsonl'))
            for path in paths:
                windows = quota_from_log(path, finished)
                if windows:
                    quota = native_quota.combine(native_quota.holds(quota) + native_quota.holds(windows))
    if quota and cfg:
        agent = cfg.agent(task['agent'])
        applicable = [h for h in native_quota.holds(quota)
                      if native_quota.applies(h['window'], agent.get('kind'), requested_model(cfg, task), agent)]
        quota['applicable'] = bool(applicable)
        quota['rejected'] = any(h.get('rejected') for h in applicable)
        if applicable:
            quota['until'] = max(h['until'] for h in applicable)
    return quota


def observe(conn, task, cfg=None):
    """Atomically persist quota + observation; Codex windows live in its rollout."""
    if not task['log_path']:
        return None
    prior = conn.execute('SELECT quota FROM reviewer_observations WHERE task_id=?', (task['id'],)).fetchone()
    if prior:
        return json.loads(prior['quota']) if prior['quota'] else None
    quota = task_quota(task, cfg)
    finished = task['finished_at'] or time.time()
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute('BEGIN IMMEDIATE')
    try:
        # Another observer may have completed while telemetry was read.
        prior = conn.execute('SELECT quota FROM reviewer_observations WHERE task_id=?', (task['id'],)).fetchone()
        if prior:
            quota = json.loads(prior['quota']) if prior['quota'] else None
        else:
            store_quota(conn, cfg, task, quota, finished)
            conn.execute('INSERT INTO reviewer_observations(task_id,quota) VALUES (?,?)',
                         (task['id'], json.dumps(quota) if quota else None))
        if own_transaction:
            conn.execute('COMMIT')
    except Exception:
        if own_transaction:
            conn.execute('ROLLBACK')
        raise
    return quota


def repair_legacy_holds(conn, cfg, now=None):
    """Split provably misclassified old holds without touching tasks or budgets.

    Full native logs, cached terminal observations and live snapshots are replayed
    together. Missing evidence stays shared. Only a matching Fable rejection can
    replace an aggregate row; unknown/native shared rejections keep their bounds.
    A transaction rechecks the inputs before replacing anything, and archives the
    old row plus the replacement evidence in the task's event ledger.
    """
    if cfg is None:
        return
    from . import db
    now = time.time() if now is None else now
    for old in conn.execute("SELECT * FROM reviewer_quota WHERE window='legacy'").fetchall():
        if old['agent'] not in cfg.raw.get('agents', {}) or cfg.agent(old['agent']).get('kind') != 'claude':
            continue
        agents = peers(cfg, old['agent'])
        marks = ','.join('?' for _ in agents)

        def snapshot():
            tasks = {r['id']: dict(r) for r in conn.execute(f'SELECT id,agent,log_path,finished_at FROM tasks WHERE agent IN ({marks})', agents)}
            observations = []
            for table in ('execution_observations', 'reviewer_observations'):
                for row in conn.execute(f'SELECT o.* FROM {table} o JOIN tasks t ON t.id=o.task_id '
                                        f'WHERE t.agent IN ({marks}) AND o.quota IS NOT NULL', agents):
                    observations.append((table, dict(row)))
            live = [dict(r) for r in conn.execute(
                f'SELECT e.task_id,e.log_path,e.signature FROM live_quota_events e JOIN tasks t ON t.id=e.task_id '
                f'WHERE t.agent IN ({marks}) ORDER BY e.task_id,e.log_path,e.signature', agents)]
            windows = [dict(r) for r in conn.execute('SELECT * FROM provider_windows WHERE provider=?',
                                                   (scope(cfg, old['agent']),))]
            return tasks, observations, live, windows

        before = snapshot()
        tasks, observations, live, windows = before
        signatures = {}
        for entry in live:
            signatures.setdefault((entry['task_id'], entry['log_path']), set()).add(entry['signature'])

        def read_source(source, path, at):
            return quota_from_log(path, at, complete=True,
                                  live_signatures=signatures.get((source['id'], path), set()))
        task = tasks.get(old['evidence_task'])
        if not task or not task['log_path']:
            continue
        try:
            proof = read_source(task, task['log_path'], old['observed_at'])
        except ValueError:
            continue
        # Do not narrow a row whose winning reset/provenance cannot be verified.
        if not any(h['window'] == native_quota.FABLE_WINDOW and h['until'] == old['blocked_until']
                   for h in native_quota.holds(proof)):
            continue
        rebuilt = [(task, proof, old['observed_at'])]
        parsed = {(task['id'], task['log_path']): proof}
        uncertain = False
        for _, observation in observations:
            cached = json.loads(observation['quota'])
            if not cached or cached['until'] <= now:
                continue
            source = tasks[observation['task_id']]
            path = observation.get('log_path') or source['log_path']
            at = observation.get('observed_at') or source['finished_at'] or old['observed_at']
            try:
                parsed_quota = read_source(source, path, at)
            except ValueError:
                parsed_quota = None
            # A missing/truncated/changed log cannot erase a cached rejection.
            if not parsed_quota or parsed_quota['until'] < cached['until']:
                parsed_quota = cached
            rebuilt.append((source, parsed_quota, at))
            # Only a readable complete log can also account for earlier live
            # events; a cached terminal tail alone cannot do that.
            if parsed_quota is not cached:
                parsed[(source['id'], path)] = parsed_quota
        for key in signatures:
            source = tasks[key[0]]
            if key in parsed:
                continue
            # Live events have no observation timestamp. Replay every retained
            # source, not just the last writer of provider_windows (which can
            # overwrite an earlier shared rejection with an allowed snapshot).
            at = source['finished_at'] or old['observed_at']
            try:
                observed = read_source(source, key[1], at)
            except ValueError:
                uncertain = True
                break
            rebuilt.append((source, observed, at))
        if uncertain:
            continue
        for window in windows:
            source = tasks.get(window['task_id'])
            if source:
                observed = native_quota.combine(native_quota.from_windows(
                    {window['window']: json.loads(window['detail'])}, window['observed_at']))
                rebuilt.append((source, observed, window['observed_at']))
        own_transaction = not conn.in_transaction
        if own_transaction:
            conn.execute('BEGIN IMMEDIATE')
        try:
            current = conn.execute("SELECT * FROM reviewer_quota WHERE agent=? AND window='legacy'",
                                   (old['agent'],)).fetchone()
            if current and dict(current) == dict(old) and snapshot() == before:
                for source, observation, at in rebuilt:
                    # Already expired reconstructed windows need no new hold. Keep
                    # the legacy probe lease below for its exact reset window.
                    keep = [h for h in native_quota.holds(observation)
                            if h['until'] > now or h['until'] == old['blocked_until']]
                    store_quota(conn, cfg, source, native_quota.combine(keep), at)
                if old['probe_task']:
                    conn.execute("UPDATE reviewer_quota SET probe_task=?,probe_until=? WHERE agent=? "
                                 "AND window=? AND blocked_until=? AND observed_at<=?",
                                 (old['probe_task'], old['probe_until'], old['agent'], native_quota.FABLE_WINDOW,
                                  old['blocked_until'], old['observed_at']))
                conn.execute("DELETE FROM reviewer_quota WHERE agent=? AND window='legacy'", (old['agent'],))
                db.event(conn, task['id'], 'quota_reclassified', {
                    'previous': dict(old), 'evidence_logs': len(signatures),
                    'verified_live_signatures': len(live),
                    'replacement': [dict(r) for r in conn.execute(
                        'SELECT * FROM reviewer_quota WHERE agent=?', (old['agent'],))]})
            if own_transaction:
                conn.execute('COMMIT')
        except Exception:
            if own_transaction:
                conn.execute('ROLLBACK')
            raise


def refresh(conn, cfg=None):
    repair_legacy_holds(conn, cfg)
    # Recent history seeds an upgraded daemon (including PR75/#184). Recorded rows
    # are skipped, so polling does not reread large logs or create retry storms.
    for task in conn.execute('''SELECT * FROM tasks WHERE finished_at > ? AND log_path IS NOT NULL
                              AND id NOT IN (SELECT task_id FROM reviewer_observations)
                              ORDER BY finished_at DESC LIMIT 100''', (time.time() - 7 * 86400,)).fetchall():
        observe(conn, task, cfg)


def requested_model(cfg, task):
    # Match ClaudeAdapter.build: explicit task choice, then profile default.
    # Missing CLI/user defaults cannot safely be inferred from an earlier run.
    return task['model'] or cfg.profile(task['profile']).get('default_model')


def applicable_rows(conn, agent, cfg=None, model=None):
    agents = peers(cfg, agent)
    rows = [row for peer in agents for row in conn.execute('SELECT * FROM reviewer_quota WHERE agent=?', (peer,))]
    settings = cfg.agent(agent) if cfg else {}
    return [row for row in rows if native_quota.applies(row['window'], settings.get('kind'), model, settings)]


def reserve_probe(conn, rows, task_id, now):
    for row in rows:
        if row['blocked_until'] > now:
            continue
        conn.execute('UPDATE reviewer_quota SET probe_task=?,probe_until=? WHERE agent=? AND window=?',
                     (task_id, now + PROBE_SECONDS, row['agent'], row['window']))


def store_quota(conn, cfg, task, observation, observed_at):
    for hold in native_quota.holds(observation):
        for agent in peers(cfg, task['agent']):
            conn.execute("""INSERT INTO reviewer_quota
                (agent,window,blocked_until,evidence_task,detail,observed_at) VALUES (?,?,?,?,?,?)
                ON CONFLICT(agent,window) DO UPDATE SET
                evidence_task=CASE WHEN excluded.blocked_until >= reviewer_quota.blocked_until
                    THEN excluded.evidence_task ELSE reviewer_quota.evidence_task END,
                detail=CASE WHEN excluded.blocked_until >= reviewer_quota.blocked_until
                    THEN excluded.detail ELSE reviewer_quota.detail END,
                blocked_until=MAX(reviewer_quota.blocked_until,excluded.blocked_until),
                observed_at=MAX(reviewer_quota.observed_at,excluded.observed_at),
                probe_task=CASE WHEN excluded.observed_at >= reviewer_quota.observed_at
                    THEN NULL ELSE reviewer_quota.probe_task END""",
                (agent, hold['window'], hold['until'], task['id'], hold['detail'], observed_at))


def availability(conn, agent, now, cfg=None, model=None, task_id=None):
    rows = applicable_rows(conn, agent, cfg, model)
    blocked = [row for row in rows if row['blocked_until'] > now
               or (row['probe_task'] != task_id and probe_active(conn, row, now))]
    if blocked:
        return False, dict(max(blocked, key=lambda row: row['blocked_until']))
    return True, dict(max(rows, key=lambda row: row['blocked_until'])) if rows else None


def fallback_allowed(conf, files, owner_approved):
    """Policy eligibility only; quota evidence and independence are separate gates.

    New switches default off for installations retaining the v1 policy. Enabling
    review before authorization never sets the per-PR merge authorization bit.
    Boundary tier still controls review depth and takes precedence over exemption.
    """
    mandatory = tuple(conf.get('mandatory_cross_provider_paths', ['wiki/', 'raw/']))
    boundary = tuple(conf.get('boundary_paths', []))
    return bool(files and conf.get('quota_aware_reviews')
                and conf.get('same_provider_infrastructure_fallback')
                and (owner_approved or (conf.get('review_before_authorization')
                     and conf.get('same_provider_review_before_authorization')))
                and not any(p.startswith(mandatory) for p in files)
                and (not any(p.startswith(boundary) for p in files)
                     or conf.get('same_provider_boundary_fallback')))


def quota_exhausted(evidence, at):
    """A provider probe lease alone is not evidence of current exhaustion."""
    return (isinstance(evidence, dict)
            and isinstance(evidence.get('blocked_until'), (int, float))
            and evidence['blocked_until'] > at
            and bool(evidence.get('detail')))


def choose(conn, conf, author, files, owner_approved, cfg=None):
    preferred = conf.get('reviewer_for', {'claude': 'codex', 'codex': 'claude'}).get(author)
    if not preferred:
        return None, 'unknown_author', {}
    if not conf.get('quota_aware_reviews'):
        return preferred, 'cross_provider', {}
    now = time.time()
    available, evidence = availability(conn, preferred, now, cfg,
        cfg.profile(conf.get('review_profile', 'read_only')).get('default_model') if cfg else None)
    if available:
        return preferred, 'cross_provider', {preferred: evidence} if evidence else {}
    fallback = (fallback_allowed(conf, files, owner_approved)
                and quota_exhausted(evidence, now))
    if fallback and author != preferred:
        available, own_evidence = availability(conn, author, now, cfg,
            cfg.profile(conf.get('review_profile', 'read_only')).get('default_model') if cfg else None)
        if available:
            return author, 'same_provider_fallback', {preferred: evidence, author: own_evidence}
        return None, 'quota_wait', {preferred: evidence, author: own_evidence}
    return None, 'quota_wait', {preferred: evidence}


def author_sessions(conn, merge):
    """Recorded contributors on this branch and their complete task lineages."""
    from . import db
    tasks = conn.execute('SELECT * FROM tasks WHERE branch=?', (merge['branch'],)).fetchall()
    if merge['author_task']:
        tasks.append(db.get(conn, merge['author_task']))
    roots = {db.root_of(conn, t)['id'] for t in tasks if t}
    sessions = set()
    for t in conn.execute('SELECT * FROM tasks WHERE session_id IS NOT NULL OR resume_session IS NOT NULL'):
        if db.root_of(conn, t)['id'] in roots:
            sessions.update(x for x in (t['session_id'], t['resume_session']) if x)
    return sorted(sessions)
