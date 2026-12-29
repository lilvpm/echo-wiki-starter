"""Daemon-owned Codex configuration for sandboxed profiles (sandbox_bash).

The CLI harness retains authentication; commands it runs cannot read that auth,
change this configuration, use inherited MCP/hooks/rules, or publish work.

Three shapes, the same as Claude's sandbox (adapters.sandbox_settings):
  - workspace-write (wiki_pr, echo_dev): the worktree and temp folders are writable;
  - read-only with sandbox_readonly (read_only): only temp folders and sandbox_write
    caches are writable, so tests and tools that need scratch space still run;
  - an independent review additionally can't read Echo's task store or run logs.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path

from .config import expand

# First installed version tested with named permissions, deny-read, local test
# servers, isolated configuration and resume. Older CLIs must fail closed.
MIN_VERSION = (0, 171, 0)


MARKER = 'echo-home.json'


def homes(cfg):
    return cfg.state_dir / 'codex-homes'


def home_for(cfg, profile, ws, agent, review=False):
    """The daemon-owned Codex home for this work: named after the folder and the whole policy
    a launch there gets (config_text). So a home's configuration never changes: launches that
    share a home write the same bytes, and launches with different policies (another
    profile, a review, another workspace entry for the same folder) can't share one, whatever
    the configuration allows. The name is stable, so follow-ups, retries and continuations
    find their session again; after a policy change, adopt_session brings it along."""
    return _home(cfg, ws, review, config_text(cfg, profile, ws, agent, review))


def _home(cfg, ws, review, text):
    where = '\0'.join((str(Path(ws['path']).resolve()), 'review' if review else '', text))
    return homes(cfg) / hashlib.sha256(where.encode()).hexdigest()[:24]


def temp_folders():
    """Where scratch files go on this Mac: the per-user temp folder and /tmp (both spellings)."""
    return sorted({str(Path(tempfile.gettempdir()).resolve()), tempfile.gettempdir(), '/tmp', '/private/tmp'})


def settings(cfg, profile, ws, review=False):
    prof = cfg.profile(profile)
    fs = {str(p): 'deny' for p in cfg.protected_reads(profile)}
    fs[str(homes(cfg))] = 'deny'
    # Read-only owner paths matter even if a test state/repository lives in /tmp.
    for raw in cfg.profile(profile).get('protected_paths', []):
        path = str(expand(raw))
        if path.endswith('/**'):
            path = path[:-3]
        if any(c in path for c in '*?['):
            path = str(Path(path.split('*', 1)[0].split('?', 1)[0].split('[', 1)[0]).parent)
        fs.setdefault(path, 'read')
    fs[str(Path(ws['path']) / '.git')] = 'read'
    if ws.get('repo_path'):
        fs[str(Path(ws['repo_path']) / '.git')] = 'read'
    # Scratch space and caches, as in Claude's sandbox: a read-only profile can still run
    # tests and search tools; nothing in the project or the owner's folders is writable.
    for path in (temp_folders() if prof.get('sandbox_readonly') else []) + [str(p) for p in cfg.sandbox_writes(profile)]:
        fs[path] = 'write'
    if prof.get('sandbox_readonly'):
        # ... wherever those live. A temp folder is writable as a whole, so a project, the
        # owner's checkout or Echo's state placed inside one (as the tests do) would inherit
        # that: name them read-only themselves, in both spellings of the path.
        for folder in (ws['path'], ws.get('repo_path'), cfg.state_dir):
            for path in ({str(folder), str(Path(folder).resolve())} if folder else ()):
                fs[path] = 'read'
        fs[str(homes(cfg))] = 'deny'
    if review:   # the author's conversation and self-assessment (config.review_read_denies)
        fs.update({str(p): 'deny' for p in cfg.review_read_denies()})
    image_dir = cfg.state_dir / 'images'
    denied_roots = cfg.protected_reads(profile) + (cfg.review_read_denies() if review else [])
    # The read-only store rule must not open a subtree of an explicit read denial.
    fs[str(image_dir)] = ('deny' if any(p == image_dir or p in image_dir.parents for p in denied_roots)
                          else 'read')
    # Preserve deny-read when a protected-write path names the same credential.
    fs.update({str(p): 'deny' for p in cfg.protected_reads(profile)})
    return {
        'default_permissions': 'echo_dev',
        'approval_policy': 'never',
        # Codex's own web search (search, open_page, find_in_page) runs on OpenAI's servers,
        # not in the command sandbox, whose network stays local-only. Only web_tools profiles
        # (web_research) get it, live; an independent review never does.
        'web_search': 'live' if prof.get('web_tools') and prof.get('sandbox_readonly') and not review else 'disabled',
        'features': {'network_proxy': True, 'apps': False, 'plugins': False,
                     'hooks': False, 'multi_agent_v2': False},
        'agents': {'enabled': False},
        'permissions': {'echo_dev': {
            'extends': ':workspace' if cfg.profile(profile).get('codex_sandbox') == 'workspace-write' else ':read-only',
            'filesystem': fs,
            'network': {'enabled': True, 'mode': 'limited', 'allow_local_binding': True,
                        'domains': {'localhost': 'allow', '127.0.0.1': 'allow', '::1': 'allow'}}}},
        # Project configuration is not trusted. An agent must not widen its next
        # run by writing a .codex/config.toml in its checkout or parent directory.
        'projects': {str(Path(ws['path']).resolve()): {'trust_level': 'untrusted'}},
    }


def _toml_table(value):
    return '{' + ', '.join(json.dumps(str(k)) + ' = ' + _toml(v) for k, v in value.items()) + '}'


def _toml(value):
    if isinstance(value, dict):
        return _toml_table(value)
    return json.dumps(value)


def config_text(cfg, profile, ws, agent, review=False):
    """The whole Codex configuration of a launch, as written to its home."""
    data = settings(cfg, profile, ws, review)
    if review:   # as the unsandboxed review launch pins them: no memory in or out
        data['memories'] = {'use_memories': False, 'generate_memories': False}
    data['permissions']['echo_dev']['filesystem'][str(expand(agent.get('auth_home', '~/.codex')))] = 'deny'
    return ''.join(f'{k} = {_toml(v)}\n' for k, v in data.items())


def _publish(path, text):
    """Whole or not at all: never a half-written file under a CLI that is reading it."""
    staged = path.with_name(f'{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    staged.write_text(text)
    os.replace(staged, path)


def prepare(cfg, profile, ws, agent, review=False):
    text = config_text(cfg, profile, ws, agent, review)
    home = _home(cfg, ws, review, text)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Tasks without a worktree of their own (read-only tasks in the Force project) share
    # this home and may launch at the same moment. They all write these same bytes (the
    # home is named after them), so the policy a CLI reads is never another launch's.
    _publish(home / 'config.toml', text)
    _publish(home / MARKER, json.dumps({'folder': str(Path(ws['path']).resolve()), 'review': bool(review)}))
    # No credential copies: the harness follows the owner auth file while the
    # command sandbox denies both the isolated home and the original Codex home.
    auth = expand(agent.get('auth_home', '~/.codex')) / 'auth.json'
    link = home / 'auth.json'
    if not link.is_symlink() and not link.exists() and auth.exists():
        try:
            link.symlink_to(auth)
        except FileExistsError:
            pass   # another launch made it first
    return home


def session_files(root, session):
    """A session's rollout files under a Codex sessions folder (ids are checked: never a glob)."""
    if not isinstance(session, str) or not re.fullmatch(r'[a-zA-Z0-9-]+', session):
        return []
    return sorted(Path(root).glob(f'*/*/*/rollout-*-{session}.jsonl'))


def homes_of(cfg, folder, review=False):
    """Every daemon home that holds this folder's sessions of this kind. A policy change
    renames the home (home_for), so there can be several over time. Each records its folder
    and kind in a marker; the one home from before that (named after the folder alone)
    never held reviews. A home whose marker can't be read belongs to nobody."""
    resolved = str(Path(folder).resolve())
    first = homes(cfg) / hashlib.sha256(resolved.encode()).hexdigest()[:24]
    out = []
    for home in sorted(homes(cfg).iterdir()) if homes(cfg).is_dir() else ():
        try:
            marker = json.loads((home / MARKER).read_text())
            mine = (marker['folder'], bool(marker['review'])) == (resolved, bool(review))
        except FileNotFoundError:
            mine = home == first and not review
        except (OSError, ValueError, KeyError, TypeError):
            mine = False
        if mine and home.is_dir():
            out.append(home)
    return out


def sessions_of(cfg, folder, session, review=False):
    """That session's files in this folder's daemon homes, the newest record last."""
    found = [f for home in homes_of(cfg, folder, review) for f in session_files(home / 'sessions', session)]
    return sorted(found, key=lambda f: (f.stat().st_mtime, str(f)))


def adopt_session(cfg, profile, ws, agent, session, review=False):
    """A follow-up, retry or continuation resumes a session whose latest record may be
    somewhere else: in the owner's Codex home (before the profile was sandboxed), or in
    another daemon home of this folder (a policy change renames the home, and changing the
    policy back returns to a home whose copy has since been continued elsewhere). The newest
    record of that one session is the conversation: unless this home already holds it, copy
    it in, over any older copy. Only the transcript moves: the resumed run gets this home's
    permission profile, like any other run here. A review's sessions stay among reviews'
    homes, and nothing else's reach them."""
    home = home_for(cfg, profile, ws, agent, review)
    legacy = expand(agent.get('sessions_dir', '~/.codex/sessions'))
    found = [(f, legacy) for f in session_files(legacy, session)]
    found += [(f, next(h for h in f.parents if h.parent == homes(cfg)) / 'sessions')
              for f in sessions_of(cfg, ws['path'], session, review)]
    found += [(f, home / 'sessions') for f in session_files(home / 'sessions', session)]   # whatever its marker says
    for source, root in sorted(found, key=lambda x: (x[0].stat().st_mtime_ns, x[1] == home / 'sessions'))[-1:]:
        if root == home / 'sessions':
            return                                   # this home's own record is the newest
        target = home / 'sessions' / source.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(f'{target.name}.{os.getpid()}.{threading.get_ident()}.tmp')
        shutil.copyfile(source, staged)
        os.replace(staged, target)
