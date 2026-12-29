"""Explicit validation manifests for reusable evidence, without running builds.

Callers enumerate the relevant dependency closure, including uncommitted and
generated inputs. An unknown closure is never considered reusable. Artifact and
test manifests have distinct required context so a fixture change can invalidate
tests without invalidating a player. No source, artifact or old candidate is deleted.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

CONTEXT = {
    'artifact': {'toolchain', 'target', 'defines', 'settings', 'builder', 'packages'},
    'test': {'tested_fingerprint', 'harness', 'fixtures', 'configuration', 'environment', 'external_state'},
}


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def inputs(kind, root, paths, context, *, complete):
    if not isinstance(complete, bool):
        raise ValueError('dependency completeness must be explicit true or false')
    if kind not in CONTEXT or not CONTEXT[kind].issubset(context):
        raise ValueError('manifest lacks required validation context')
    root = Path(root).resolve()
    files = {}
    for value in paths:
        path = Path(value)
        if path.is_absolute() or '..' in path.parts or not (root / path).resolve().is_relative_to(root):
            raise ValueError('input path must stay inside its declared root')
        files[path.as_posix()] = digest(root / path)
    material = {'kind': kind, 'files': files, 'context': context, 'complete': bool(complete)}
    material['fingerprint'] = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    return material


def result(manifest, outputs, *, run_id, coverage, success, limitations=(), now=None):
    return {'inputs': manifest, 'run_id': run_id, 'coverage': list(coverage),
            'success': bool(success), 'completed_at': time.time() if now is None else now,
            'outputs': {str(Path(p).resolve()): digest(p) for p in outputs},
            'limitations': list(limitations)}


def reusable(evidence, current, *, required_coverage=(), max_age=None, now=None):
    if not evidence.get('success') or not current.get('complete') or not evidence.get('inputs', {}).get('complete'):
        return False, 'incomplete validation or dependency closure'
    for manifest in (evidence['inputs'], current):
        material = {k: v for k, v in manifest.items() if k != 'fingerprint'}
        if hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest() != manifest.get('fingerprint'):
            return False, 'manifest fingerprint does not match its contents'
    if evidence['inputs']['fingerprint'] != current['fingerprint']:
        return False, 'relevant inputs changed'
    if not set(required_coverage).issubset(evidence.get('coverage', [])):
        return False, 'required coverage missing'
    if max_age is not None and (time.time() if now is None else now) - evidence['completed_at'] > max_age:
        return False, 'external evidence freshness expired'
    try:
        if any(digest(path) != value for path, value in evidence.get('outputs', {}).items()):
            return False, 'output artifact changed'
    except OSError:
        return False, 'output artifact missing'
    if current['kind'] == 'artifact' and not evidence.get('outputs'):
        return False, 'artifact manifest has no output'
    return True, 'matching inputs, coverage and intact outputs'


def retain_candidate(directory, evidence):
    """Write a new immutable manifest; failed runs cannot replace a completed one."""
    okay, why = reusable(evidence, evidence['inputs'])
    if not okay:
        raise ValueError(why)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    value = json.dumps(evidence, sort_keys=True, indent=2)
    name = hashlib.sha256(value.encode()).hexdigest() + '.json'
    path = directory / name
    try:
        with path.open('x') as stream:
            stream.write(value)
    except FileExistsError:
        if path.read_text() != value:
            raise ValueError('candidate manifest collision')
    return path


def _write_new(path, value):
    with Path(path).open('x') as stream:
        json.dump(value, stream, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def prepare_candidate(store, run_id, manifest, *, reason, repeat_reason=None):
    """Reserve a new output directory or reuse intact matching evidence.

    A caller must already own its staging/output roots. This helper does not
    acquire claims, launch Unity, delete output or grant publishing permission.
    A repeated full build with valid inputs requires an explicit experiment or
    required handoff check; a changed test fixture alone does not invalidate a player.
    """
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', run_id or ''):
        raise ValueError('run_id must be a simple unique directory name')
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('an explicit validation/build reason is required')
    store = Path(store)
    if store.is_symlink():
        raise ValueError('candidate store must not be a symlink')
    store.mkdir(parents=True, exist_ok=True)
    for saved in sorted(store.glob('*/complete.json'), reverse=True):
        if saved.is_symlink() or saved.parent.is_symlink():
            continue
        try:
            evidence = json.loads(saved.read_text())
            valid, _ = reusable(evidence, manifest)
        except (OSError, ValueError, KeyError, TypeError):
            valid = False
        if valid and not repeat_reason:
            return {'action': 'reuse', 'directory': str(saved.parent), 'evidence': str(saved)}
    directory = store / run_id
    directory.mkdir()  # exclusive; never reuse a partial or completed directory
    (directory / 'output').mkdir()
    _write_new(directory / 'request.json', {'run_id': run_id, 'inputs': manifest, 'reason': reason,
                                           'repeat_reason': repeat_reason, 'created_at': time.time()})
    return {'action': 'validate', 'directory': str(directory), 'output': str(directory/'output')}


def complete_candidate(directory, current_inputs, *, coverage, success, logs=(), metrics=None, limitations=()):
    """Publish a successful local manifest; failures leave every prior candidate intact.

    Outputs must be regular files inside this candidate's output directory. The
    caller supplies freshly recomputed inputs after the operation, so edits during
    a build cannot label its result with a different source fingerprint.
    """
    directory = Path(directory)
    if directory.is_symlink() or (directory/'request.json').is_symlink():
        raise ValueError('candidate metadata must not be a symlink')
    request = json.loads((directory / 'request.json').read_text())
    if (directory/'failed.json').exists() or (directory/'complete.json').exists():
        raise ValueError('candidate is already terminal; create a new output directory')
    if not success:
        _write_new(directory / 'failed.json', {'run_id': request['run_id'], 'logs': list(logs),
                                              'limitations': list(limitations), 'completed_at': time.time()})
        return None
    if request['inputs'] != current_inputs:
        raise ValueError('inputs changed during validation; result cannot be reused')
    output = directory/'output'
    if output.is_symlink():
        raise ValueError('candidate output must not be a symlink')
    paths = []
    for path in output.rglob('*'):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError('candidate outputs must be regular files or directories')
        if path.is_file():
            paths.append(path)
    evidence = result(current_inputs, paths, run_id=request['run_id'], coverage=coverage,
                      success=True, limitations=limitations)
    valid, why = reusable(evidence, current_inputs)
    if not valid:
        raise ValueError(why)
    evidence['logs'] = list(logs)
    metrics = metrics or {}
    allowed = {'editor_launches', 'imports_reloads', 'player_builds', 'editor_seconds',
               'build_seconds', 'test_seconds', 'queue_seconds', 'external_wait_seconds'}
    if any(k not in allowed or isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0
           for k, v in metrics.items()):
        raise ValueError('unknown or invalid operation metric')
    evidence['metrics'] = metrics
    evidence['timing_note'] = 'Independent spans may overlap; do not sum them into model computation time'
    _write_new(directory / 'complete.json', evidence)
    return directory / 'complete.json'


def main(argv=None):
    """Explicit local workflow interface; no build, test or publish commands run."""
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    fingerprint = commands.add_parser('fingerprint')
    fingerprint.add_argument('--spec', required=True, help='JSON: kind, root, paths, context, complete')
    plan = commands.add_parser('plan')
    for key in ('manifest', 'store', 'run-id', 'reason'):
        plan.add_argument('--'+key, required=True)
    plan.add_argument('--repeat-reason')
    complete = commands.add_parser('complete')
    complete.add_argument('--directory', required=True)
    complete.add_argument('--manifest', required=True)
    complete.add_argument('--coverage', nargs='*', default=[])
    complete.add_argument('--logs', nargs='*', default=[])
    complete.add_argument('--metrics', default='{}')
    complete.add_argument('--failed', action='store_true')
    check = commands.add_parser('check')
    check.add_argument('--evidence', required=True)
    check.add_argument('--manifest', required=True)
    check.add_argument('--coverage', nargs='*', default=[])
    check.add_argument('--max-age', type=float)
    args = parser.parse_args(argv)
    read = lambda path: json.loads(Path(path).read_text())
    if args.command == 'fingerprint':
        spec = read(args.spec)
        answer = inputs(spec['kind'], spec['root'], spec['paths'], spec['context'], complete=spec['complete'])
    elif args.command == 'plan':
        answer = prepare_candidate(args.store, args.run_id, read(args.manifest), reason=args.reason,
                                   repeat_reason=args.repeat_reason)
    elif args.command == 'complete':
        path = complete_candidate(args.directory, read(args.manifest), coverage=args.coverage,
                                  success=not args.failed, logs=args.logs, metrics=json.loads(args.metrics))
        answer = {'evidence': str(path) if path else None, 'success': bool(path)}
    else:
        okay, reason = reusable(read(args.evidence), read(args.manifest), required_coverage=args.coverage,
                                max_age=args.max_age)
        answer = {'reusable': okay, 'reason': reason}
    print(json.dumps(answer, sort_keys=True))
    return 1 if args.command == 'check' and not answer['reusable'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
