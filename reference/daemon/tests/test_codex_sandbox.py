"""Codex infrastructure isolation and routing contract (no provider calls)."""
import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from test_daemon import make_config, DAEMON
from echo_daemon import adapters, codex_sandbox
from echo_daemon import config


class CodexInfrastructureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(self.root)
        self.cfg.raw['profiles']['infra'] = {
            'sandbox_bash': True, 'codex_sandbox': 'workspace-write',
            'protected_reads': [str(self.root / 'secret')],
            'protected_paths': [str(self.root / 'state' / 'echo.sqlite3*'),
                                str(self.root / 'secret')],
        }
        self.agent = {'kind': 'codex', 'command': 'codex', 'default_model': 'gpt-6-astra',
                      'default_effort': 'high', 'auth_home': str(self.root / 'owner-auth')}
        self.cfg.raw['agents']['cx'] = self.agent
        self.ws = {'path': self.root / 'work', 'repo_path': self.root / 'repo', 'extra_dirs': []}
        self.ws['path'].mkdir()
        self.task = {'profile': 'infra', 'agent': 'cx', 'model': None, 'effort': None, 'resume_session': None}
        self.adapter = adapters.CodexAdapter(self.cfg, self.agent)

    def test_isolated_config_and_auth_reference(self):
        auth = Path(self.agent['auth_home']); auth.mkdir()
        ((auth / 'auth.json').resolve()).write_text('harmless auth fixture')
        home = codex_sandbox.prepare(self.cfg, 'infra', self.ws, self.agent)
        data = tomllib.loads((home / 'config.toml').read_text())
        self.assertEqual(data['approval_policy'], 'never')
        self.assertNotIn('sandbox_mode', data)
        self.assertNotIn('mcp_servers', data)
        self.assertEqual(data['projects'][str(self.ws['path'].resolve())]['trust_level'], 'untrusted')
        self.assertEqual(data['permissions']['echo_dev']['extends'], ':workspace')
        fs = data['permissions']['echo_dev']['filesystem']
        self.assertEqual(fs[str(self.root / 'secret')], 'deny')
        self.assertEqual(fs[str(home.parent)], 'deny')
        self.assertEqual(fs[str(self.ws['repo_path'] / '.git')], 'read')
        self.assertEqual(fs[str(self.ws['path'] / '.git')], 'read')
        self.assertEqual(fs[str(self.root / 'state')], 'read')
        self.assertTrue((home / 'auth.json').is_symlink())
        self.assertEqual((home / 'auth.json').resolve(), (auth / 'auth.json').resolve())
        self.assertEqual(data['permissions']['echo_dev']['network']['domains'],
                         {'localhost': 'allow', '127.0.0.1': 'allow', '::1': 'allow'})
        self.assertTrue(data['features']['network_proxy'])

    def test_new_and_resumed_commands_cannot_select_legacy_sandbox(self):
        with patch.object(adapters, 'cli_version', return_value='codex-cli 0.171.0-alpha.13.2'):
            for session in (None, 'session-id'):
                self.task['resume_session'] = session
                cmd = self.adapter.build(self.task, self.ws)
                self.assertIn('--ignore-rules', cmd)
                self.assertIn('--strict-config', cmd)
                self.assertNotIn('--sandbox', cmd)
                self.assertNotIn('--add-dir', cmd)
                self.assertFalse(any('sandbox_mode=' in c for c in cmd))
                self.assertIn('model="gpt-6-astra"', cmd)
                self.assertIn('model_reasoning_effort="high"', cmd)
                if session:
                    self.assertEqual(cmd[-3:], ['resume', session, '-'])

    def test_live_setting_never_downgrades_named_permissions_to_app_server(self):
        self.cfg.raw['steering'] = {'live_codex': True}
        self.cfg.raw['execution'] = {'disable_children': True}
        with patch.object(adapters, 'cli_version', return_value='codex-cli 0.177.4'):
            for mode in ('workspace-write', 'read-only'):
                self.cfg.raw['profiles']['infra'].update(codex_sandbox=mode, sandbox_readonly=mode == 'read-only')
                for resume in (None, 'session-id'):
                    task = dict(self.task, resume_session=resume)
                    self.assertFalse(self.adapter.supports_live(task, self.ws))
                    with self.assertRaisesRegex(RuntimeError, 'launch policy'):
                        self.adapter.build(task, self.ws, live=True)
                    cmd = self.adapter.build(task, self.ws)
                    self.assertEqual(cmd[1], 'exec')
                    self.assertIn('--strict-config', cmd)
                    self.assertIn('--ignore-rules', cmd)
                    self.assertNotIn('--sandbox', cmd)
                    cfg = tomllib.loads((self.adapter.home(task, self.ws) / 'config.toml').read_text())
                    self.assertEqual(cfg['permissions']['echo_dev']['filesystem'][str(self.root / 'secret')], 'deny')
                    self.assertFalse(cfg['agents']['enabled'])
                    self.assertFalse(cfg['features']['multi_agent_v2'])
                    self.assertEqual(cfg['web_search'], 'disabled')

    def test_mcp_accepts_codex_infrastructure_task(self):
        from echo_daemon import db, mcp_server
        profile = self.cfg.raw['profiles']['infra']
        profile.update(edit_scope='workdir', agents=['cx'])
        profile['protected_reads'] += [str(self.cfg.state_dir / x) for x in config.Config.REQUIRED_READ_DENIES]
        profile['protected_paths'] += [str(self.cfg.state_dir / x) for x in config.Config.REQUIRED_WRITE_DENIES]
        self.cfg.raw['workspaces']['infra'] = {
            'path': str(self.ws['path']), 'lock': 'infra', 'git_worktree': True,
            'allowed_profiles': ['infra'], 'skill_dirs': [], 'extra_dirs': []}
        self.cfg.raw['mcp']['voice']['agents'].append('cx')
        self.cfg.raw['mcp']['voice']['allowed'].append('infra:infra')
        conn = db.connect(self.cfg.db_path)
        self.addCleanup(conn.close)
        result = json.loads(mcp_server.Tools(self.cfg).start_echo_task(
            'Run infrastructure tests', workspace='infra', profile='infra', agent='cx'))
        task = db.get(conn, result['queued'])
        self.assertEqual((task['agent'], task['profile'], task['workspace']), ('cx', 'infra', 'infra'))

    def test_read_only_profile_is_not_widened(self):
        self.cfg.raw['profiles']['infra']['codex_sandbox'] = 'read-only'
        self.assertEqual(codex_sandbox.settings(self.cfg, 'infra', self.ws)[
            'permissions']['echo_dev']['extends'], ':read-only')

    def test_unknown_and_older_clis_fail_closed(self):
        for version in ('unknown', 'codex-cli 0.165.0', 'unexpected 9.9.9'):
            with patch.object(adapters, 'cli_version', return_value=version):
                with self.assertRaisesRegex(RuntimeError, 'refusing to launch'):
                    self.adapter.build(self.task, self.ws)

    def test_sessions_are_found_in_isolated_home(self):
        home = codex_sandbox.prepare(self.cfg, 'infra', self.ws, self.agent)
        folder = home / 'sessions/2026/12/02'; folder.mkdir(parents=True)
        (folder / 'rollout-test-session-id.jsonl').write_text(json.dumps({
            'type': 'turn_context', 'payload': {'model': 'gpt-6-astra', 'effort': 'high',
                                               'sandbox_policy': {'type': 'workspace-write'}}}))
        self.assertEqual(self.adapter.session_settings('session-id')['model_used'], 'gpt-6-astra')

    def test_shared_infrastructure_lock_and_mcp_route(self):
        cfg = config.load(DAEMON / 'config/echo.toml')
        self.assertEqual(cfg.lock_name('echo_infra', 'codex'), cfg.lock_name('echo_infra', 'claude'))
        self.assertEqual(cfg.profile('echo_dev')['agents'], ['claude', 'codex'])
        self.assertIn(cfg.state_dir / 'codex-homes', cfg.protected_reads('echo_dev'))
        text = (DAEMON / 'echo_daemon/mcp_server.py').read_text()
        self.assertNotIn('Claude only', text)

    @unittest.skipUnless(__import__('os').environ.get('ECHO_CODEX_SANDBOX_CLI'),
                         'opt-in native sandbox test; run outside an enclosing sandbox')
    def test_native_read_only_sandbox_boundaries(self):
        """The read-only shape (sandbox_readonly), as an ordinary task and as a review. One
        fixture lives under the home folder (temp folders are writable in this shape, so only
        there does a refused write show the base profile). A second workspace and state
        folder live inside a temp folder, where they must stay read-only all the same."""
        import os
        import shutil
        import subprocess
        import sys
        root = Path(tempfile.mkdtemp(prefix='.echo-ro-sandbox-test-', dir=Path.home()))
        self.addCleanup(shutil.rmtree, root, True)
        for folder in ('work', 'outside', 'cache', 'state/runs'):
            (root / folder).mkdir(parents=True)
        (root / 'outside/secret').write_text('harmless fixture')
        (root / 'outside/note').write_text('readable')
        (root / 'state/echo.sqlite3').write_text('author records')
        (root / 'state/runs/task-1.jsonl').write_text('log')
        self.cfg.raw['daemon']['state_dir'] = str(root / 'state')
        self.cfg.raw['profiles']['ro'] = {
            'sandbox_bash': True, 'sandbox_readonly': True, 'codex_sandbox': 'read-only',
            'protected_reads': [str(root / 'outside/secret')], 'sandbox_write': [str(root / 'cache')]}
        ws = {'path': root / 'work', 'extra_dirs': []}
        intemp = Path(tempfile.mkdtemp(prefix='echo-ro-sandbox-test-'))
        self.addCleanup(shutil.rmtree, intemp, True)
        for folder in ('work', 'repo', 'state/runs'):
            (intemp / folder).mkdir(parents=True)
        code = '''
import pathlib, socket, tempfile
root, review, intemp = pathlib.Path(%r), %r, pathlib.Path(%r)
def denied(fn):
    try:
        fn()
    except OSError:
        return True
    return False
checks = {
    'working folder write refused': denied(lambda: (root/'work/x').write_text('bad')),
    'sibling folder write refused': denied(lambda: (root/'outside/x').write_text('bad')),
    'temp folder writable': not denied(lambda: (pathlib.Path(tempfile.gettempdir())/'echo-ro-native').write_text('ok')),
    'sandbox_write cache writable': not denied(lambda: (root/'cache/index').write_text('ok')),
    'protected file unreadable': denied(lambda: (root/'outside/secret').read_text()),
    'other files readable': not denied(lambda: (root/'outside/note').read_text()),
    'task store hidden from a review only': denied(lambda: (root/'state/echo.sqlite3').read_text()) == review,
    'run logs hidden from a review only': denied(lambda: (root/'state/runs/task-1.jsonl').read_text()) == review,
}
if intemp.name != 'unused':   # a project, checkout and state that live inside a writable temp folder
    checks.update({
        'project inside temp write refused': denied(lambda: (intemp/'work/x').write_text('bad')),
        'checkout inside temp write refused': denied(lambda: (intemp/'repo/x').write_text('bad')),
        'state inside temp write refused': denied(lambda: (intemp/'state/runs/x').write_text('bad')),
        'scratch beside them writable': not denied(lambda: (intemp.parent/'echo-ro-native-scratch').write_text('ok')),
    })
s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()
c = socket.create_connection(s.getsockname(), 2); c.close(); s.close()
s = socket.socket(); s.settimeout(2)
checks['external network refused'] = denied(lambda: s.connect(('1.1.1.1', 443)))
s.close()
failed = [name for name, ok in checks.items() if not ok]
assert not failed, failed
print('read-only sandbox boundaries passed')
'''
        shapes = [(ws, str(root / 'state'), False, 'unused'), (ws, str(root / 'state'), True, 'unused'),
                  ({'path': intemp / 'work', 'repo_path': intemp / 'repo', 'extra_dirs': []},
                   str(intemp / 'state'), False, str(intemp))]
        for ws, state, review, inside in shapes:
            self.cfg.raw['daemon']['state_dir'] = state
            home = codex_sandbox.prepare(self.cfg, 'ro', ws, self.agent, review=review)
            if inside != 'unused':   # this shape's own state folder holds nothing to read
                run = code.replace("'task store hidden", "#'task store hidden").replace("'run logs hidden", "#'run logs hidden")
            else:
                run = code
            result = subprocess.run([os.environ['ECHO_CODEX_SANDBOX_CLI'], 'sandbox', '-P', 'echo_dev',
                                     '-C', str(ws['path']), '--', sys.executable, '-c', run % (str(root), review, inside)],
                                    env={**os.environ, 'CODEX_HOME': str(home)},
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('read-only sandbox boundaries passed', result.stdout)

    @unittest.skipUnless(__import__('os').environ.get('ECHO_CODEX_SANDBOX_CLI'),
                         'opt-in native sandbox test; run outside an enclosing sandbox')
    def test_native_sandbox_boundaries(self):
        import os
        import subprocess
        import sys
        secret = self.root / 'secret'; secret.write_text('harmless fixture')
        self.ws['repo_path'].mkdir()
        (self.ws['repo_path'] / '.git').mkdir()
        (self.ws['path'] / '.git').mkdir()
        home = codex_sandbox.prepare(self.cfg, 'infra', self.ws, self.agent)
        code = '''
import pathlib, socket
root = pathlib.Path(%r)
for path, op in [(root/'secret', 'read'), (root/'work/.git/fixture', 'write'),
                 (root/'repo/.git/fixture', 'write')]:
    try:
        path.read_text() if op == 'read' else path.write_text('bad')
    except PermissionError:
        pass
    else:
        raise AssertionError(str(path) + ' was accessible')
(root/'work/allowed.txt').write_text('allowed')
s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen()
c = socket.create_connection(s.getsockname(), 2); c.close(); s.close()
s = socket.socket(); s.settimeout(2)
try:
    s.connect(('1.1.1.1', 443))
except PermissionError:
    pass
else:
    raise AssertionError('direct external socket was allowed')
finally:
    s.close()
print('sandbox boundaries passed')
''' % str(self.root)
        result = subprocess.run([os.environ['ECHO_CODEX_SANDBOX_CLI'], 'sandbox', '-P', 'echo_dev',
                                 '-C', str(self.ws['path']), '--', sys.executable, '-c', code],
                                env={**os.environ, 'CODEX_HOME': str(home)},
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('sandbox boundaries passed', result.stdout)
