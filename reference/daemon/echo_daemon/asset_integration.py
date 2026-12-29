"""Checked copy-back from a workstream's private Unity project.

No deletion, merge guessing or publication. A durable applying journal makes an
interrupted multi-file batch visible; it is never silently replayed.
"""
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from . import approvals, db, force_resources as resources


def fingerprint(path):
    if path.is_symlink():
        raise ValueError(f'symlink is not an integration file: {path}')
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def target(cfg, task, name):
    base = cfg.workspace(task['workspace'])['path'].resolve()
    rel = Path(name)
    if rel.is_absolute() or '..' in rel.parts or not rel.parts or rel.parts[0] != 'Assets' or len(rel.parts) < 2:
        raise ValueError('integration accepts only relative files under Assets')
    path = base / rel
    if path.resolve() != path or path.is_dir():
        raise ValueError('integration requires plain files, without symlink ancestors')
    for cat in approvals.categories(cfg).values():
        for pattern in approvals._paths(cat, 'watch') + approvals._paths(cat, 'paths'):
            prefix = pattern.split('*', 1)[0].split('?', 1)[0].split('[', 1)[0]
            if prefix != pattern and not prefix.endswith('/'):
                prefix = str(Path(prefix).parent)
            if approvals._overlap(str(path), str(Path(prefix or '/').resolve())):
                raise ValueError('protected paths cannot be copied by asset integration')
    return path


def require_active(cfg, conn, task):
    current = db.get(conn, task['id'])
    if current['status'] != 'running' or current['hold'] or not resources.coordinated(cfg, conn, current):
        raise ValueError('needs a running coordinated step without a hold')


def begin(cfg, conn, task, names):
    require_active(cfg, conn, task)
    if not names or len(names) > 200:
        raise ValueError('list 1 to 200 explicit asset files; batch related files')
    stems = {str(Path(n))[:-5] if str(n).endswith('.meta') else str(Path(n)) for n in names}
    names = sorted(stems | {n + '.meta' for n in stems})
    paths = [target(cfg, task, n) for n in names]
    approvals.claim(cfg, conn, task, [str(p) for p in paths])
    manifest = [{'path': n, 'before': fingerprint(p)} for n, p in zip(names, paths)]
    ident = conn.execute('INSERT INTO asset_integrations(task_id,root_task,manifest,state,created_at) VALUES (?,?,?,?,?)',
                         (task['id'], db.root_of(conn, task)['id'], json.dumps(manifest), 'prepared', time.time())).lastrowid
    db.event(conn, task['id'], 'asset_baseline', {'integration': ident, 'files': names})
    return ident


def apply(cfg, conn, task, ident, source):
    require_active(cfg, conn, task)
    row = conn.execute('SELECT * FROM asset_integrations WHERE id=?', (ident,)).fetchone()
    root = db.root_of(conn, task)['id']
    if not row or row['root_task'] != root or row['state'] != 'prepared':
        raise ValueError('integration is not a prepared batch of this workstream; inspect unfinished batches')
    lease = next((r for r in resources.leases(conn) if r['task_id'] == task['id'] and r['resource'] == 'main_project'), None)
    if not lease:
        raise ValueError('acquire main_project before integration')
    ws = cfg.workspace(task['workspace'])
    owned = ws['path'].resolve() / resources.contract(cfg, conn, task)['staging']
    source = Path(source).resolve()
    if source != owned or owned.resolve() != owned:
        raise ValueError('source must be this workstream\'s private Unity staging project')
    manifest = json.loads(row['manifest'])
    held = [c['path'] for c in approvals.active_claims(conn, task['workspace']) if c['root_task'] == root]
    batch = []
    for entry in manifest:
        dest = target(cfg, task, entry['path'])
        if not any(str(dest) == p or str(dest).startswith(p + '/') for p in held):
            raise ValueError(f"claim lost: {entry['path']}")
        if fingerprint(dest) != entry['before']:
            raise ValueError(f"original changed: {entry['path']}; reconcile against current main")
        src = source / entry['path']
        if src.resolve() != src or not src.is_file():
            raise ValueError(f"missing or symlinked candidate: {entry['path']} (include .meta)")
        data = src.read_bytes()
        batch.append((dest, data, entry['before'], hashlib.sha256(data).hexdigest()))
    # Keep backups for owner reconciliation; no delete/cleanup side effect.
    # Even retained Temp contracts must put NEW recovery evidence in the durable
    # pool. Existing projects/backups are never moved by this operation.
    recovery = ws['path'].resolve() / ws['staging_root'] / f'task-{root}' / f'integration-{ident}'
    if recovery.resolve() != recovery:
        raise ValueError('integration recovery path was retargeted')
    recovery.mkdir(parents=True, exist_ok=False)
    for dest, data, before, digest in batch:
        relative = dest.relative_to(ws['path'].resolve())
        backup = recovery / relative
        backup.parent.mkdir(parents=True, exist_ok=True)
        if before is not None:
            backup.write_bytes(dest.read_bytes())
    (recovery / 'manifest.json').write_text(json.dumps(manifest, indent=2))
    # Pin the lease and claims in the same transaction that publishes intent.
    # Release/unclaim cannot race this transition; filesystem writes happen later.
    conn.execute('BEGIN IMMEDIATE')
    try:
        require_active(cfg, conn, task)
        if not any(r['task_id'] == task['id'] and r['resource'] == 'main_project'
                   for r in resources.leases(conn)):
            raise ValueError('main_project lease was released before integration')
        held = [c['path'] for c in approvals.active_claims(conn, task['workspace']) if c['root_task'] == root]
        if any(not any(str(dest) == p or str(dest).startswith(p + '/') for p in held) for dest, *_ in batch):
            raise ValueError('claims were released before integration')
        claimed = conn.execute("UPDATE asset_integrations SET state='applying',detail=? WHERE id=? AND state='prepared'",
                               (str(recovery), ident)).rowcount
        if not claimed:
            raise ValueError('integration was claimed by another apply')
        conn.execute('COMMIT')
    except BaseException:
        conn.execute('ROLLBACK')
        raise
    placed = []
    try:
        for dest, data, before, digest in batch:
            require_active(cfg, conn, task)
            # Re-read immediately before each replacement. External sessions do
            # not honor Echo leases, so their intervening edits must be retained.
            if fingerprint(dest) != before:
                raise ValueError(f'original changed during integration: {dest}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix='.echo-integrate-', dir=dest.parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                if before is not None:
                    os.chmod(tmp, dest.stat().st_mode & 0o777)
                else:
                    os.chmod(tmp, 0o644)
                os.replace(tmp, dest)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            placed.append(str(dest))
        for dest, _, _, digest in batch:
            if fingerprint(dest) != digest:
                raise ValueError(f'file changed before integration verification: {dest}')
        conn.execute("UPDATE asset_integrations SET state='done' WHERE id=?", (ident,))
        db.event(conn, task['id'], 'assets_integrated', {'integration': ident, 'files': placed})
    except BaseException as error:
        # Never roll back over somebody else's changes or hide partial success.
        conn.execute("UPDATE asset_integrations SET state='needs_reconciliation',detail=? WHERE id=?",
                     (json.dumps({'backup': str(recovery), 'placed': placed, 'error': str(error)}), ident))
        db.add_hold(conn, task['id'], f'asset integration #{ident} needs reconciliation; retain claims and main_project lease')
        raise
    return placed


def resolve(cfg, conn, task, ident, accept_current):
    db.refuse_from_agent('reconciling an interrupted integration')
    row = conn.execute('SELECT * FROM asset_integrations WHERE id=?', (ident,)).fetchone()
    if not accept_current or not row or row['root_task'] != db.root_of(conn, task)['id'] or row['state'] not in ('applying', 'needs_reconciliation'):
        raise ValueError('needs an interrupted batch and explicit --accept-current after inspecting files/backups')
    if any(t['status'] not in db.TERMINAL for t in db.workstream(conn, task['id'])):
        raise ValueError('stop the workstream and verify its processes stopped before reconciliation')
    evidence = {e['path']: fingerprint(target(cfg, task, e['path'])) for e in json.loads(row['manifest'])}
    conn.execute("UPDATE asset_integrations SET state='reconciled' WHERE id=?", (ident,))
    db.event(conn, task['id'], 'asset_reconciliation', {'integration': ident, 'accepted_current': evidence})
    return evidence


def add_cli(sub):
    parser = sub.add_parser('assets', help='claim, baseline and integrate explicit staged Assets files')
    commands = parser.add_subparsers(dest='operation', required=True)
    begin_parser = commands.add_parser('begin')
    begin_parser.add_argument('paths', nargs='+')
    apply_parser = commands.add_parser('apply')
    apply_parser.add_argument('id', type=int)
    apply_parser.add_argument('--from', dest='source', required=True)
    resolve_parser = commands.add_parser('resolve', help='owner: inspect stopped work, then accept current files')
    resolve_parser.add_argument('id', type=int)
    resolve_parser.add_argument('--accept-current', action='store_true')
    for p in (begin_parser, apply_parser, resolve_parser):
        p.add_argument('--task', type=int)
        p.set_defaults(fn=command)


def command(cfg, conn, args):
    tid = args.task or os.environ.get('ECHO_TASK_ID')
    if not tid:
        raise ValueError('needs --task or ECHO_TASK_ID')
    task = resources.actor(conn, tid)
    if args.operation == 'begin':
        print(begin(cfg, conn, task, args.paths))
    elif args.operation == 'apply':
        print(json.dumps(apply(cfg, conn, task, args.id, args.source)))
    else:
        print(json.dumps(resolve(cfg, conn, task, args.id, args.accept_current)))
