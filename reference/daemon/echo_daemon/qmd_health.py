"""Durable, daemon-owned QMD generations. No agent execution or submission gate."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

from .config import expand


def run(command, *, timeout, **kwargs):
    """Bound the entire QMD launcher group, including its Node child."""
    kwargs.pop('capture_output', None)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True, **kwargs) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def root(cfg):
    return cfg.state_dir / 'qmd'


def health(cfg):
    try:
        state = json.loads((root(cfg) / 'health.json').read_text())
        if not isinstance(state, dict):
            raise ValueError('Invalid health record')
        return state
    except (OSError, ValueError):
        return {'status': 'unknown', 'error': 'Index has not been independently validated'}


def save(cfg, state):
    directory = root(cfg)
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=directory, prefix='.health-')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, directory / 'health.json')
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def search_env(cfg, state=None, keyword=False):
    env = cfg.child_env()
    state = health(cfg) if state is None else state
    if keyword:
        env.pop('INDEX_PATH', None)
        env.pop('QMD_CONFIG_DIR', None)
        return env
    if state.get('generation'):
        directory = root(cfg) / state['generation']
        env.update(INDEX_PATH=str(directory / 'index.sqlite'), QMD_CONFIG_DIR=str(directory))
    return env


def manifest(directory):
    result = {}
    if any(p.is_symlink() for p in directory.rglob('*')):
        raise ValueError('Linked wiki entries require manual qualification')
    for p in sorted(directory.rglob('*.md')):
        if p.is_symlink():
            raise ValueError(f'Linked wiki file: {p}')
        if p.relative_to(directory).as_posix() in ('index.md', 'log.md', 'inbox.md'):
            continue
        result[p.relative_to(directory).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def sync_tree(directory):
    for path in directory.rglob('*'):
        if path.is_file():
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
    directories = [p for p in directory.rglob('*') if p.is_dir()] + [directory]
    for path in directories:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def helper(cfg, *args):
    qmd = expand(cfg.raw['context']['qmd']).resolve()
    package = qmd.parent.parent
    out = run(['node', str(Path(__file__).with_name('qmd_verify.mjs')),
                          str(package), *map(str, args)], capture_output=True, text=True,
                         timeout=900, env=cfg.child_env())
    if out.returncode:
        raise RuntimeError(f'QMD verification failed: {(out.stderr or out.stdout)[-1000:]}')
    return json.loads(out.stdout)


def refresh_default(cfg, revision, force=False):
    """Keep the public CLI index current even when private validation cannot run."""
    state = health(cfg)
    now = time.time()
    if not force and state.get('default_desired_revision') == revision:
        if state.get('default_embed_revision') == revision or now < state.get('default_retry', 0):
            return
    state.pop('default_embed_revision', None)
    state.update(default_desired_revision=revision, default_retry=now + 120)
    save(cfg, state)
    try:
        commands = ['embed'] if state.get('default_text_revision') == revision and not force else ['update', 'embed']
        for command in commands:
            out = run([str(expand(cfg.raw['context']['qmd'])), command],
                      capture_output=True, text=True, timeout=900,
                      env=search_env(cfg, state, keyword=True))
            if out.returncode:
                raise RuntimeError(f'default qmd {command}: {(out.stderr or out.stdout)[-500:]}')
            if command == 'update':
                state['default_text_revision'] = revision
                save(cfg, state)  # text success survives a failed/interrupted embed
        # This is command completion, not independently certified vector coverage.
        state.update(default_embed_revision=revision, default_error=None, default_retry=0)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        state.update(default_error=str(exc)[-1000:], default_retry=time.time() + 120)
    save(cfg, state)


def reindex(cfg, revision, force=False):
    """A failed or interrupted generation never replaces the last complete one."""
    refresh_default(cfg, revision, force)
    state = health(cfg)
    now = time.time()
    source = expand(cfg.raw['context']['wiki_dir'])
    # Probe/setup failures also get durable state and bounded retries.
    if (not force and state.get('desired_revision') == revision
            and now < state.get('next_retry', 0)):
        return
    try:
        desired = manifest(source)
        identity = helper(cfg, 'identity')
    except Exception as exc:
        state.update(status='degraded', desired_revision=revision,
                     error=str(exc)[-1500:], next_retry=now + 120, last_attempt=now)
        save(cfg, state)
        raise
    key = hashlib.sha256(json.dumps([revision, desired, identity], sort_keys=True).encode()).hexdigest()
    if not force and state.get('desired_key') == key:
        if state.get('status') == 'healthy':
            if now < state.get('next_audit', 0):
                return
            try:
                coverage = helper(cfg, 'verify', root(cfg) / state['generation'],
                                  cfg.raw['context']['collection'])
                if coverage['ok']:
                    state.update(coverage=coverage, next_audit=now + 3600)
                    save(cfg, state)
                    return
            except Exception:
                pass  # rebuild in isolation; never repair the serving generation
        if now < state.get('next_retry', 0):
            return
    attempts = state.get('attempts', 0) + 1 if state.get('desired_key') == key else 1
    state.update(status='indexing', desired_revision=revision, desired_key=key,
                 attempts=attempts, last_attempt=now, next_retry=now + 120,
                 identity=identity, candidate_coverage=None)
    save(cfg, state)  # durable intent before any index work
    try:
        candidate = Path(tempfile.mkdtemp(prefix='generation-', dir=root(cfg)))
        state['candidate'] = candidate.name
        save(cfg, state)
        snapshot = candidate / 'wiki'
        shutil.copytree(source, snapshot, symlinks=True)
        if manifest(snapshot) != desired:
            raise RuntimeError('Wiki changed during snapshot')
        (candidate / 'manifest.json').write_text(json.dumps(desired))
        helper(cfg, 'prepare', candidate, cfg.raw['context']['collection'])
        env = cfg.child_env()
        env.update(INDEX_PATH=str(candidate / 'index.sqlite'), QMD_CONFIG_DIR=str(candidate))
        for command in ('update', 'embed'):
            out = run([str(expand(cfg.raw['context']['qmd'])), command],
                                 capture_output=True, text=True, timeout=900, env=env, cwd=candidate)
            if out.returncode:
                raise RuntimeError(f'qmd {command}: {(out.stderr or out.stdout)[-500:]}')
        coverage = helper(cfg, 'verify', candidate, cfg.raw['context']['collection'])
        state['candidate_coverage'] = coverage
        if not coverage['ok']:
            raise RuntimeError(f'Incomplete vector coverage: {coverage}')
        if manifest(source) != desired or helper(cfg, 'identity') != identity:
            raise RuntimeError('Wiki or QMD identity changed during indexing')
        sync_tree(candidate)
        state.update(status='healthy', generation=candidate.name, completed_revision=revision,
                     completed_identity=identity, coverage=coverage, error=None,
                     next_retry=0, next_audit=time.time() + 3600, completed_at=time.time())
        save(cfg, state)
    except Exception as exc:
        state.update(status='degraded', error=str(exc)[-1500:],
                     next_retry=time.time() + min(3600, 30 * 2 ** min(attempts - 1, 7)))
        save(cfg, state)
        raise
