"""Approval priority and conservative admission for explicitly path-only actions.

This is not authorization. Claims remain advisory, like force_dev's existing
claim-before-edit contract. Unknown effects and watched paths retain writer locks.
"""
from pathlib import Path

from . import approvals, db, force_resources

APPROVAL_BURST = 3


def approved(conn, task):
    return bool(not task['phase'] and approvals.unlocked_for(conn, task))


def ordered(conn, tasks):
    # Persisted admissions include setup workers, not just spawned agents. One
    # ordinary ready task gets a turn after three approvals; blocked tasks never
    # hold up independent work. Restart does not reset the fairness counter.
    recent = conn.execute("SELECT detail FROM events WHERE kind='scheduler_admitted' "
                          "ORDER BY id DESC LIMIT ?", (APPROVAL_BURST,)).fetchall()
    yield_priority = len(recent) == APPROVAL_BURST and all(r['detail'] == 'true' for r in recent)
    return sorted(tasks, key=lambda t: (t['source'] != 'voice-consult',
                  approved(conn, t) if yield_priority else not approved(conn, t), t['id']))


def admitted(conn, task):
    if task['source'] != 'voice-consult':
        db.event(conn, task['id'], 'scheduler_admitted', approved(conn, task))


def validate_paths(cfg, task, paths, *, allow_empty=False):
    """A complete list, never truncated or expanded from a glob. Local workspace only."""
    if allow_empty and paths == []:
        return []
    if not isinstance(paths, list) or not 1 <= len(paths) <= 40:
        raise ValueError('parallel_paths must list 1 to 40 complete resource paths')
    base = Path(cfg.workspace(task['workspace'])['path']).resolve()
    out = []
    for value in paths:
        if not isinstance(value, str) or not value.strip() or len(value) > 1000 or any(
                char in value for char in '*?[]\n\r\x00'):
            raise ValueError('parallel_paths must contain literal, complete paths')
        path = (base / value).resolve()
        if path == base or not path.is_relative_to(base):
            raise ValueError('parallel_paths must be narrower than the workspace')
        out.append(str(path))
    return list(dict.fromkeys(out))


def resources(cfg, conn, task):
    if not approved(conn, task) or not approvals.gated(cfg, task['profile']):
        return []
    a = approvals.get(conn, task['approval_id'])
    detail = approvals.detail(a)
    if not detail.get('parallel_paths'):
        return []
    try:
        paths = validate_paths(cfg, task, detail['parallel_paths'])
        writes = validate_paths(cfg, task, detail.get('paths'), allow_empty=True)
        if paths != detail['parallel_paths'] or writes != detail.get('paths'):
            return []  # a formerly canonical resource was retargeted
    except (ValueError, OSError):
        return []
    # The owner-approved action must enumerate its writes as well as all resources.
    if any(not any(w == p or w.startswith(p + '/') for p in paths) for w in writes):
        return []
    pools, legacy = force_resources.staging_areas(cfg, conn, task)
    staging = pools | legacy
    if any(approvals._overlap(p, stage) for p in paths for stage in staging):
        return []  # shared tool state is not covered by path-only admission
    # Tripwires cannot attribute another agent's edits. Never waive or rebaseline
    # one based on an agent's resource declaration. Unknown glob shapes fail closed.
    for cat in approvals.categories(cfg).values():
        for watch in approvals._paths(cat, 'watch'):
            wildcard = min((watch.index(c) for c in '*?[' if c in watch), default=len(watch))
            prefix = watch[:wildcard]
            if wildcard < len(watch) and not prefix.endswith('/'):
                prefix = str(Path(prefix).parent)
            watched = str(Path(prefix or '/').resolve())
            if any(approvals._overlap(p, watched) for p in paths):
                return []
    return paths


def lock_for(cfg, conn, task, default):
    if resources(cfg, conn, task):
        return f"{cfg.lock_name(task['workspace'], task['agent'])}:approval:{task['approval_id']}"
    return force_resources.lock_for(cfg, conn, task, default)


def wait(cfg, conn, task, active):
    """active includes running, preparing and finalizing tasks, deduplicated by ID."""
    why = force_resources.wait(cfg, conn, task, active)
    if why:
        return why
    root = db.root_of(conn, task)['id']
    tree = db.workstream(conn, root)
    if any(t['hold'] for t in tree):
        return 'workstream safety hold'
    paths = resources(cfg, conn, task)
    for other in active:
        if other['id'] == task['id']:
            continue
        if db.root_of(conn, other)['id'] == root:
            return 'another step of this workstream is active'
        theirs = resources(cfg, conn, other)
        if not paths and not theirs:
            continue
        # Only existing claim-coordinated writers in the same workspace may
        # share their coarse lock. Non-exclusive readers already run alongside.
        if any(not cfg.profile(t['profile']).get('exclusive', True) for t in (task, other)):
            continue
        if paths and theirs:
            if any(approvals._overlap(p, q) for p in paths for q in theirs):
                return 'approved resources overlap'
        else:
            normal, scoped_paths = (other, paths) if paths else (task, theirs)
            ws = cfg.workspace(normal['workspace'])
            roots = [normal['workdir'] or ws['path'], *ws.get('extra_dirs', [])]
            if not approvals.gated(cfg, normal['profile']) and any(
                    approvals._overlap(p, str(Path(base).resolve())) for p in scoped_paths for base in roots):
                return 'writer has no claim coordination contract'
        # An approved category with watched writes can trip the parallel action's
        # own snapshot even when the path-only action touches unrelated files.
        for t in (task, other):
            if not resources(cfg, conn, t) and any(approvals.categories(cfg).get(cat, {}).get('watch')
                   for cat in approvals.unlocked_for(conn, t)):
                return 'approved action may change watched resources'
    if paths:
        for c in conn.execute('SELECT * FROM claims WHERE released_at IS NULL'):
            if c['root_task'] != root and any(approvals._overlap(p, c['path']) for p in paths):
                return f"resource claimed by task #{c['root_task']}"
    return None


def held_paths(conn, task):
    # Keep the approved reservation stable even if a path is retargeted during
    # the run. Re-evaluating eligibility here could release a live reservation.
    if not approved(conn, task):
        return []
    paths = approvals.detail(approvals.get(conn, task['approval_id'])).get('parallel_paths', [])
    return paths if isinstance(paths, list) and all(isinstance(p, str) for p in paths) else []


def reserve(cfg, conn, task):
    """Use the same atomic check/claim transaction as writers. Retain on a hold."""
    force_resources.reserve_contract(cfg, conn, task)
    paths = resources(cfg, conn, task)
    if paths:
        root = db.root_of(conn, task)['id']
        held = {c['path'] for c in approvals.active_claims(conn, task['workspace'])
                if c['root_task'] == root}
        missing = [p for p in paths if p not in held]
        if missing:
            approvals.claim(cfg, conn, task, missing)


def scope_note(cfg, conn, task):
    a = approvals.get(conn, task['approval_id']) if task['approval_id'] else None
    if not a or a['step_task'] != task['id'] or not approvals.detail(a).get('parallel_paths'):
        return ''
    return ('\n\nThis approval is for a path-only action. Do only the approved action and its '
            'verification, then stop; do not continue the original development work in this step. '
            'All reads and writes must stay within parallel_paths below (ordinary runtime/tool '
            'installation reads and read-only HTTP verification are allowed). Do not use shared '
            'Unity staging, builds, VCS mutations, services, or other external mutations. '
            'Keep these resource claims until the step ends; request a new approval if the '
            'declared scope is insufficient. Complete resources: ' +
            ', '.join(approvals.detail(a)['parallel_paths']))
