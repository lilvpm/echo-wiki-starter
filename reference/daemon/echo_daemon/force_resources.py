"""Coordinated shared-checkout writers; leases are cooperation, not authority.

Unity Version Control projects keep their canonical checkout. Independent roots
own private staging and actual file claims. Old sessions are never migrated.
Host admission reuses the capacity implementation shared with PR91.
"""
import json
import math
import os
import sys
import time
from pathlib import Path

from . import approvals, capacity, db
from .config import Config


class ResourceWait(ValueError):
    """Transient observation/contention; never an approval or permission error."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason['detail'])


def configured(cfg):
    return any(w.get('coordinated_writers') for w in cfg.raw.get('workspaces', {}).values())


def contract(cfg, conn, task):
    if task['workspace'] not in cfg.raw.get('workspaces', {}):
        return None  # removed configurations still count as observed tasks
    root = db.root_of(conn, task)
    saved = conn.execute('SELECT * FROM writer_workstreams WHERE root_task=?', (root['id'],)).fetchone()
    if saved:
        return dict(saved)
    ws = cfg.workspace(task['workspace'])
    if not ws.get('coordinated_writers'):
        return None
    tree = db.workstream(conn, root['id'])
    legacy = any(t['started_at'] is not None or t['session_id'] or t['resume_session'] or t['log_path'] for t in tree)
    staging = (ws.get('staging', {}).get(task['agent'], '') if legacy else
               f"{ws['staging_root']}/task-{root['id']}/Unity")
    return {'root_task': root['id'], 'workspace': task['workspace'],
            'mode': 'legacy' if legacy else 'coordinated', 'staging': staging}


def coordinated(cfg, conn, task):
    saved = contract(cfg, conn, task)
    return bool(saved and saved['mode'] == 'coordinated')


def _check_stage(cfg, conn, saved):
    from .staging_inventory import OP_KIND
    base = cfg.workspace(saved['workspace'])['path'].resolve()
    folder = base / saved['staging']
    if folder.resolve() != folder or (folder / 'Library').is_symlink():
        raise ValueError('private staging path or Library was retargeted')
    # After a crash even an ordinary directory may be an unverified restore
    # containing redirects. Only a committed detach permits fresh imports.
    if conn.execute("SELECT 1 FROM operations WHERE kind=? AND state IN ('running','unresolved') "
                    "AND json_extract(detail,'$.root')=? AND json_extract(detail,'$.phase') IS NOT 'renamed'",
                    (OP_KIND, saved['root_task'])).fetchone():
        raise ValueError('staging cleanup requires reconciliation before reuse')


def reserve_contract(cfg, conn, task):
    saved = contract(cfg, conn, task)
    if saved:
        if saved['mode'] == 'coordinated':
            _check_stage(cfg, conn, saved)
        created = conn.execute('INSERT OR IGNORE INTO writer_workstreams VALUES (?,?,?,?,?)',
                               (saved['root_task'], saved['workspace'], saved['mode'], saved['staging'], time.time()))
        # Never enroll old staging copies on upgrade, even if their tasks resume.
        if (created.rowcount and saved['mode'] == 'coordinated'
                and cfg.workspace(saved['workspace']).get('library_cleanup') is True):
            from .staging_inventory import enroll
            enroll(cfg, conn, saved)
        from .staging_inventory import record_location
        record_location(cfg, conn, saved, created=bool(created.rowcount))


def lock_for(cfg, conn, task, default):
    if coordinated(cfg, conn, task):
        ws = cfg.workspace(task['workspace'])
        return f"{ws['lock']}:root:{db.root_of(conn, task)['id']}"
    return default


def workspace(cfg, conn, task, ws):
    saved = contract(cfg, conn, task)
    if not saved:
        return ws
    return dict(ws, staging={**ws.get('staging', {}), task['agent']: saved['staging']})


def staging_areas(cfg, conn, task):
    """Protect configured AND retained locations after a staging-root change.

    Include workspace aliases and finished roots: their unclaimed candidates
    still belong to them and may be used by a continuation. This changes no
    stored contract and never moves or creates a project.
    """
    base = cfg.workspace(task['workspace'])['path'].resolve()
    pools, legacy = set(), set()
    aliases = set()
    for name in cfg.raw['workspaces']:
        ws = cfg.workspace(name)
        if ws['path'].resolve() != base:
            continue
        aliases.add(name)
        if ws.get('staging_root'):
            pools.add(str((base / ws['staging_root']).resolve()))
        legacy.update(str((base / p).resolve()) for p in ws.get('staging', {}).values())
    for saved in conn.execute('SELECT workspace,mode,staging FROM writer_workstreams'):
        if saved['workspace'] not in aliases or not saved['staging']:
            continue
        stage = (base / saved['staging']).resolve()
        if saved['mode'] == 'coordinated':
            pools.add(str(stage.parent.parent))
        else:
            legacy.add(str(stage))
    return pools, legacy


def count_wait(cfg, conn, task, active):
    return capacity.count_wait(cfg, task, active, conn)


def policy(cfg, task):
    settings = cfg.workspace(task['workspace']).get('writer_capacity', {})
    return Config({**cfg.raw, 'execution': {**cfg.raw.get('execution', {}), **settings,
                                           'owner_task_admission': True}}, cfg.path)


def resource_wait(cfg, conn, task, snapshot, preparing=0):
    """Agent admission under host pressure, only where explicitly enabled globally.

    Coordinated Force writers are never refused admission for CPU load or free disk:
    investigation, editing and test preparation are cheap. Those checks apply to the
    expensive operation itself, when a unity_batch lease is acquired (acquire()).
    """
    if not capacity.enabled(cfg) or coordinated(cfg, conn, task):
        return None
    check_memory = not cfg.workspace(task['workspace']).get('coordinated_writers')
    return capacity.resource_wait(cfg, task, snapshot, preparing, check_memory=check_memory)


def wait(cfg, conn, task, active):
    root = db.root_of(conn, task)['id']
    if any(r['root_task'] == root and (r['task_id'] != task['id'] or task['status'] != 'running')
           for r in leases(conn)):
        return 'workstream retains shared operation leases; reconcile before resuming'
    mine = coordinated(cfg, conn, task)
    base = cfg.workspace(task['workspace'])['path'].resolve()
    for other in active:
        if other['id'] == task['id']:
            continue
        if other['workspace'] not in cfg.raw.get('workspaces', {}) or other['profile'] not in cfg.raw.get('profiles', {}):
            if mine:
                return 'active task configuration unavailable; cannot establish resource independence'
            continue
        theirs = coordinated(cfg, conn, other)
        if not mine and not theirs:
            continue
        if not cfg.profile(other['profile']).get('exclusive', True) or not cfg.profile(task['profile']).get('exclusive', True):
            continue
        same = cfg.workspace(other['workspace'])['path'].resolve() == base
        from . import scheduling
        path_only = scheduling.resources(cfg, conn, task) or scheduling.resources(cfg, conn, other)
        if same and mine != theirs and not path_only:
            return 'legacy writer/session must finish its active step before coordinated writers start'
        if same and approvals.gated(cfg, task['profile']) and approvals.gated(cfg, other['profile']):
            if any(scheduling.approved(conn, t) and not scheduling.resources(cfg, conn, t)
                   for t in (task, other)):
                return 'approved action without a complete parallel scope needs exclusive workspace access'
        # Each gated Force task watches globally shared protected paths. An
        # approved watched mutation must not run beside another such observer.
        if approvals.gated(cfg, task['profile']) and approvals.gated(cfg, other['profile']):
            for t in (task, other):
                if not t['phase'] and any(approvals.categories(cfg).get(cat, {}).get('watch')
                                         for cat in approvals.unlocked_for(conn, t)):
                    return 'approved watched mutation needs exclusive access to tripwire observers'
    return None


def note(cfg, conn, task):
    saved = contract(cfg, conn, task)
    if not saved:
        return ''
    memory_note = (
        "Echo does not gate Force task launches or Unity imports, graphics tests or player builds on "
        "RAM estimates or memory pressure. Memory observations are diagnostic only; missing telemetry "
        "does not refuse or retry a launch. This supersedes older memory-budget notes/instructions. "
        "--unity-workload is optional compatibility metadata, not an admission class. "
        "Report actual Unity exit codes, crashes/OOM and harness failures; admission is not validation success. ")
    base = cfg.workspace(task['workspace'])['path'].resolve()
    stage = base / saved['staging']
    retained_note = ''
    relative = stage.relative_to(base) if stage.is_relative_to(base) else Path()
    if relative.parts and relative.parts[0].casefold() == 'temp':
        retained_note = (
            f"\nRetained staging contract: {saved['staging']}. WARNING: Unity can delete the main "
            "project's Temp on opening or closing its editor, including this project and old integration backups. "
            "The new staging_root does not migrate existing workstreams. Preserve and hash-verify candidate "
            "sources and recovery evidence outside Temp before editor lifecycle operations; coordinate with "
            "the owner. Never silently rebuild a missing copy from main or assume its unintegrated work was "
            "saved. Use a fresh workstream at the durable root after verifying the handoff; do not move, "
            "delete or retarget an active copy.\n")
    if saved['mode'] != 'coordinated':
        return '\n\n## Force memory diagnostics\n' + memory_note + retained_note
    ws = cfg.workspace(task['workspace'])
    from .knowledge import skill_catalog
    skill = next((s['path'] for s in skill_catalog(ws) if s['name'] == WORKSTREAM_SKILL), None)
    # The commands stay in every prompt: a Dec 10, 2026 matched evaluation found Codex
    # naming the skill without opening it and describing a manual copy into Assets/.
    procedure = ("Required commands: Unity batch runs `echoctl resources acquire unity_batch --task "
                 "$ECHO_TASK_ID --wait-seconds 300`, release after the process exits. Never copy files into "
                 "the main project by hand: `echoctl assets begin --task $ECHO_TASK_ID FILE...` before editing a "
                 "candidate, then `echoctl assets apply ID --from STAGING --task $ECHO_TASK_ID` while holding "
                 "the main_project lease. Shared docs only via `echoctl docs begin/stage`. Tools/ scripts "
                 "hard-code Temp/CourtyardBuild: run a task-local copy with staging paths, -projectPath, outputs "
                 "and C# isolation guards retargeted to your stage; never edit the shared scripts."
                 + (f" Read the {WORKSTREAM_SKILL} skill ({skill}) before your first Unity run, copy-back or "
                    "doc change for the details (refusals, etiquette, staging copies)." if skill else ""))
    return (f"\n\n## Coordinated Force workstream {saved['root_task']}\n"
            + memory_note + retained_note +
            f"Your private Unity staging project is {saved['staging']}. This overrides older per-provider "
            "staging instructions, including AGENTS.md. Never use another workstream's staging, Library, Temp, "
            "outputs or editor. Claim exact canonical paths (with .meta files) before edits; keep candidates "
            "and evidence outside any Temp. CPU and disk are checked when you acquire unity_batch, not at "
            "launch: a lease wait means checkpoint and keep preparing. Leases and claims never authorize "
            "publication, service/VCS changes or other protected actions; respect the owner's editor and "
            "other sessions. " + procedure + "\n")


WORKSTREAM_SKILL = 'force-echo-workstream'


def claim_paths(cfg, conn, task, paths):
    if not coordinated(cfg, conn, task):
        return paths
    base = cfg.workspace(task['workspace'])['path'].resolve()
    saved = contract(cfg, conn, task)
    own = str((base / saved['staging']).parent)
    pools, legacy = staging_areas(cfg, conn, task)
    for path in paths:
        if any(approvals._overlap(path, pool) for pool in pools) and not (path == own or path.startswith(own + '/')):
            raise ValueError('cannot claim another workstream staging area or the whole staging pool')
    if any(approvals._overlap(p, old) for p in paths for old in legacy):
        raise ValueError('coordinated writers cannot claim legacy shared staging')
    assets = str(base / 'Assets') + '/'
    paired = [p[:-5] if p.endswith('.meta') else p + '.meta' for p in paths if p.startswith(assets)]
    return list(dict.fromkeys([*paths, *paired]))


def actor(conn, task_id):
    task = db.get(conn, int(task_id))
    if not task:
        raise ValueError('no such task')
    caller = os.environ.get('ECHO_TASK_ID')
    if caller and int(caller) != task['id']:
        raise ValueError('agents may operate only their own step resources')
    return task


def scope(cfg, task, name):
    return 'host' if name == 'unity_batch' else str(cfg.workspace(task['workspace'])['path'].resolve())


def leases(conn):
    return conn.execute('SELECT * FROM resource_leases WHERE released_at IS NULL ORDER BY id').fetchall()


UNITY_WORKLOADS = ('unclassified', 'cold-import', 'warm-validation')


def acquire(cfg, conn, task, name, *, unity_workload='unclassified'):
    task = db.get(conn, task['id'])
    if task['status'] != 'running' or task['hold'] or not coordinated(cfg, conn, task):
        raise ValueError('resource acquisition needs a running coordinated step without a hold')
    limits = cfg.workspace(task['workspace']).get('resources', {})
    if name not in limits:
        raise ValueError('unknown resource')
    if unity_workload not in UNITY_WORKLOADS or (name != 'unity_batch' and unity_workload != 'unclassified'):
        raise ValueError('invalid Unity workload (only valid for unity_batch)')
    snapshot = None
    if name == 'unity_batch':
        snapshot = capacity.sample(cfg, pressure=True)
    key = scope(cfg, task, name)
    conn.execute('BEGIN IMMEDIATE')
    try:
        current = db.get(conn, task['id'])
        if current['status'] != 'running' or current['hold']:
            raise ValueError('step stopped or held before resource acquisition')
        if name == 'unity_batch':
            saved = contract(cfg, conn, current)
            _check_stage(cfg, conn, saved)
        rows = [r for r in leases(conn) if r['scope'] == key and r['resource'] == name]
        owned = next((r for r in rows if r['task_id'] == task['id']), None)
        if owned:
            conn.execute('COMMIT')
            return owned['id']
        if name == 'unity_batch':
            from .staging_inventory import record_location
            record_location(cfg, conn, saved)
            if snapshot and snapshot.get('error_retryable') is False:
                raise ValueError(snapshot['error'] + '; host telemetry is not retryable in this environment')
            why = capacity.resource_wait(policy(cfg, task), task, snapshot, check_memory=False)
            if why:
                raise ResourceWait(why)
        if len(rows) >= limits[name]:
            raise ResourceWait({'kind': 'resource_busy', 'detail': f"{name} busy: held by task(s) " +
                                ', '.join(str(r['task_id']) for r in rows)})
        ident = conn.execute('INSERT INTO resource_leases(task_id,root_task,scope,resource,created_at) '
                             'VALUES (?,?,?,?,?)', (task['id'], db.root_of(conn, task)['id'], key, name, time.time())).lastrowid
        db.event(conn, task['id'], 'resource_acquired', {'id': ident, 'resource': name,
                                                     'resources': snapshot,
                                                     'unity_workload': unity_workload if name == 'unity_batch' else None})
        conn.execute('COMMIT')
        return ident
    except BaseException:
        conn.execute('ROLLBACK')
        raise


def acquire_wait(cfg, conn, task, name, seconds=0, *, interval=10, notify=None, unity_workload='unclassified'):
    """Bounded CLI retry, with no transaction or lease held while sleeping.

    Re-read task/hold and sample again on every attempt. Cancellation, claims,
    actor/permission failures and other ValueErrors are never retried.
    """
    if not math.isfinite(seconds) or not 0 <= seconds <= 3600:
        raise ValueError('--wait-seconds must be between 0 and 3600')
    if not math.isfinite(interval) or not 0 < interval <= 60:
        raise ValueError('retry interval must be positive and at most 60 seconds')
    deadline = time.monotonic() + seconds
    previous = None
    while True:
        try:
            return acquire(cfg, conn, task, name, unity_workload=unity_workload)
        except ResourceWait as error:
            remaining = max(0, deadline - time.monotonic())
            reason = {**error.reason, 'resource': name, 'retryable': True,
                      'retry_after_seconds': min(interval, remaining)}
            # Retain first/changed reason and timeout, without growing the event
            # log every ten seconds while the same constraint persists.
            key = (reason['kind'], reason.get('detail') if reason['kind'] == 'resource_busy' else None)
            if previous != key or not remaining:
                db.event(conn, task['id'], 'resource_wait', reason)
                previous = key
            if notify:
                notify(reason)
            if not remaining:
                raise
            time.sleep(min(interval, remaining))


def release(cfg, conn, task, name, reconciled=False):
    conn.execute('BEGIN IMMEDIATE')
    try:
        task = db.get(conn, task['id'])
        if name == 'main_project' and conn.execute(
                "SELECT 1 FROM asset_integrations WHERE root_task=? AND state IN ('applying','needs_reconciliation')",
                (db.root_of(conn, task)['id'],)).fetchone():
            raise ValueError('resolve the interrupted asset integration before releasing main_project')
        if task['status'] != 'running' or task['hold']:
            if os.environ.get('ECHO_TASK_ID') or not reconciled:
                raise ValueError('stopped/held step: owner must verify processes stopped and use --reconciled')
        conn.execute('UPDATE resource_leases SET released_at=? WHERE task_id=? AND resource=? AND released_at IS NULL',
                     (time.time(), task['id'], name))
        db.event(conn, task['id'], 'resource_released', {'resource': name, 'reconciled': reconciled})
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise


def add_cli(sub):
    parser = sub.add_parser('resources', help='short-lived shared operation leases; never approvals')
    parser.add_argument('operation', choices=['list', 'acquire', 'release'])
    parser.add_argument('resource', nargs='?')
    parser.add_argument('--task', type=int)
    parser.add_argument('--reconciled', action='store_true')
    parser.add_argument('--wait-seconds', type=float, default=0,
                        help='retry transient acquisition waits for up to this many seconds (max 3600)')
    parser.add_argument('--unity-workload', choices=UNITY_WORKLOADS, default='unclassified',
                        help='legacy workload label for diagnostics only; no memory admission effect')
    parser.set_defaults(fn=command)


def command(cfg, conn, args):
    if args.operation == 'list':
        print(json.dumps([dict(r) for r in leases(conn)]))
        return
    tid = args.task or os.environ.get('ECHO_TASK_ID')
    if not tid:
        raise ValueError('needs --task or ECHO_TASK_ID')
    task = actor(conn, tid)
    if args.operation == 'acquire':
        try:
            print(acquire_wait(cfg, conn, task, args.resource, args.wait_seconds,
                               unity_workload=getattr(args, 'unity_workload', 'unclassified'),
                               notify=lambda reason: print(json.dumps(reason), file=sys.stderr, flush=True)))
        except ResourceWait:
            raise SystemExit(75) from None  # temporary failure, no lease granted
    else:
        release(cfg, conn, task, args.resource, args.reconciled)
