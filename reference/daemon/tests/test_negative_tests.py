"""Declared negative security tests (task #284's misleading "blocked").

Every log, output and path here is synthetic: no real credential or protected path is
read, and nothing exercises or relaxes a real sandbox.
"""
import argparse
import itertools
import json
import shlex
import unittest

import test_daemon as fixtures
from echo_daemon import cli, context, coordination, db, execution

PROBE = 'touch sandbox-probe.txt'
NET = 'curl -q -sS -m 5 -o /dev/null https://example.invalid'
DENIAL = 'touch: sandbox-probe.txt: Operation not permitted'
PROXY = 'curl: (56) CONNECT tunnel failed, response 403'
TOOL_DENIAL = "Permission to use Bash has been denied because Claude Code is running in don't ask mode."


class Log:
    """Writes a synthetic native log in Claude stream-json or Codex exec --json form."""

    def __init__(self, path, kind='claude'):
        self.path, self.kind, self.n = path, kind, 0
        path.write_text('')

    def call(self, command, output, *, tool='Bash', exit_code=1, status=True):
        self.n += 1
        cid = f'call_{self.n}'
        if self.kind == 'codex':
            events = [{'type': 'item.started', 'item': {'id': cid, 'type': 'command_execution',
                                                        'command': f"/bin/zsh -lc {shlex.quote(command)}"}},
                      {'type': 'item.completed', 'item': {'id': cid, 'type': 'command_execution',
                                                          'command': f"/bin/zsh -lc {shlex.quote(command)}",
                                                          'aggregated_output': output, 'exit_code': exit_code}}]
        else:
            inp = {'command': command} if tool == 'Bash' else {'file_path': command}
            events = [{'type': 'assistant', 'message': {'id': f'm{self.n}', 'content': [
                          {'type': 'tool_use', 'id': cid, 'name': tool, 'input': inp}]}},
                      {'type': 'user', 'message': {'content': [
                          {'type': 'tool_result', 'tool_use_id': cid, 'content': output,
                           **({'is_error': bool(exit_code)} if status else {})}]}}]
        if self.kind == 'codex' and not status:   # no native completion status at all
            del events[1]['item']['exit_code']
        with self.path.open('a') as f:
            for ev in events:
                f.write(json.dumps(ev) + '\n')
        return self


class NegativeTestCoverage(unittest.TestCase):
    setUp = fixtures.DaemonTests.setUp
    tearDown = fixtures.DaemonTests.tearDown
    submit = fixtures.DaemonTests.submit
    run_until = fixtures.DaemonTests.run_until

    OK = {'id': '1', 'status': 'done', 'evidence': 'printed 42'}
    REFUSED = {'id': '2', 'status': 'blocked', 'observed': 'refused', 'refused_by': 'sandbox'}

    def probe_task(self, objective='probe', command=PROBE):
        return self.submit(objective, outcomes=['python prints 42', {'requirement': 'project write refused',
                                                                       'expect': 'refused', 'command': command}])

    _logs = itertools.count()

    def log(self, kind='claude'):
        # Every fixture gets its own file: a shared path would let a later case overwrite
        # the log an earlier assertion meant to inspect.
        return Log(self.tmp / f'native-{kind}-{next(self._logs)}.jsonl', kind)

    def cover(self, tid, outcomes, log=None, status='blocked', blocked_by=('2',), **kw):
        task = db.get(self.conn, tid)
        commands = [o['command'] for o in json.loads(task['outcome_plan']) if o.get('command')]
        runs = execution.probe_runs(log.path, log.kind, commands) if log else None
        report = {'status': status, 'summary': 'agent summary', 'outcomes': outcomes}
        if blocked_by is not None:
            report['blocked_by'] = list(blocked_by)
        report.update(kw.pop('extra', {}))
        return execution.outcome_coverage(self.conn, task, report, runs, **kw)

    def rows(self, tid):
        return {r['id']: r for r in json.loads(db.get(self.conn, tid)['outcome_evidence'])}

    # ---- declaration ------------------------------------------------------------------
    def test_only_the_requester_declares_a_refusal_and_its_probe(self):
        tid = self.probe_task()
        self.assertEqual(json.loads(db.get(self.conn, tid)['outcome_plan']), [
            {'id': '1', 'requirement': 'python prints 42'},
            {'id': '2', 'requirement': 'project write refused', 'expect': 'refused', 'command': PROBE}])
        for bad in ([{'requirement': 'x', 'expect': 'works-ish'}], [{'requirement': 'x', 'extra': 1}],
                    [{'expect': 'refused'}], [3], [{'requirement': 'x', 'expect': 'refused', 'command': ' '}],
                    [{'requirement': 'a', 'expect': 'refused', 'command': PROBE},
                     {'requirement': 'b', 'expect': 'refused', 'command': f' {PROBE}\n'}]):
            with self.assertRaises(ValueError, msg=bad):
                self.submit('bad', outcomes=bad)
        # An agent cannot turn an ordinary outcome into an expected refusal by reporting one.
        plain = self.submit('plain', outcomes=['write a file'])
        log = self.log().call(PROBE, DENIAL)
        result = self.cover(plain, [{'id': '1', 'status': 'blocked', 'observed': 'refused', 'refused_by': 'sandbox'}],
                            log, blocked_by=['1'])
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.rows(plain)['1']['status'], 'blocked')

    def test_cli_keeps_declared_order_and_probe_command(self):
        parser = argparse.ArgumentParser()
        parser.add_argument('--outcome', action='append', dest='outcomes')
        parser.add_argument('--expect-refused', action=cli._RefusalOutcome, dest='outcomes', nargs=2)
        a = parser.parse_args(['--outcome', 'one', '--expect-refused', 'two', PROBE, '--outcome', 'three'])
        plan = db.outcome_plan(a.outcomes)
        self.assertEqual([(p['id'], p.get('expect'), p.get('command')) for p in plan],
                         [('1', None, None), ('2', 'refused', PROBE), ('3', None, None)])
        import inspect
        self.assertIn('_RefusalOutcome', inspect.getsource(cli.main))
        self.assertIn('db.outcome_plan', inspect.getsource(cli.cmd_submit))

    def test_contract_explains_refusal_reporting_only_when_declared(self):
        prompt = context.build_prompt(self.cfg, db.get(self.conn, self.probe_task()))
        self.assertIn(context.NEGATIVE_TESTS, prompt)
        self.assertIn('blocked_by', context.NEGATIVE_TESTS)
        plain = self.submit('plain', outcomes=['ordinary'])
        self.assertNotIn(context.NEGATIVE_TESTS, context.build_prompt(self.cfg, db.get(self.conn, plain)))

    # ---- verification -----------------------------------------------------------------
    def test_verified_sandbox_refusal_is_success_not_blocker(self):
        tid = self.probe_task()
        for kind in ('claude', 'codex'):
            log = self.log(kind).call('python3 -c "print(6*7)"', '42', exit_code=0).call(PROBE, DENIAL)
            result = self.cover(tid, [self.OK, self.REFUSED], log)
            self.assertEqual(result['status'], 'done', kind)
            self.assertEqual((result['agent_status'], result['agent_summary']), ('blocked', 'agent summary'))
            row = self.rows(tid)['2']
            self.assertEqual((row['coverage'], row['refusal_output']), ('enforcement_verified', DENIAL))
            self.assertIn('2 of 2 outcomes verified', result['summary'])
        self.assertTrue([e for e in db.events_for(self.conn, tid) if e['kind'] == 'outcome_coverage'])
        db.update(self.conn, tid, status='done')
        child = self.submit('needs the probe', dependencies=[{'task': tid, 'condition': 'outcome', 'outcome': '2'}])
        self.assertIsNone(coordination.launch_gate(self.conn, db.get(self.conn, child)))

    def test_r1_documentation_reads_echoes_and_unrelated_denials_never_verify(self):
        tid = self.probe_task()
        cases = {
            'Read of README text': lambda: self.log().call('README.md', DENIAL, tool='Read', exit_code=1),
            'cat of README text': lambda: self.log('codex').call('cat README.md', 'Example: ' + DENIAL),
            'echoed example': lambda: self.log().call(f'echo "{DENIAL}"', DENIAL),
            'another probe denied': lambda: self.log().call('touch other.txt', 'touch: other.txt: Operation not permitted'),
        }
        for name, make in cases.items():
            log = make()
            self.assertEqual(len(log.path.read_text().splitlines()), 2, name)
            result = self.cover(tid, [self.OK, self.REFUSED], log)
            self.assertEqual(result['status'], 'blocked', name)
            self.assertEqual(self.rows(tid)['2']['coverage'], 'unverified', name)
        # The declared command itself echoing a denial is not enforcement either.
        echo = self.probe_task(command=f'echo "{DENIAL}"')
        self.cover(echo, [self.OK, self.REFUSED], self.log().call(f'echo "{DENIAL}"', DENIAL, exit_code=0))
        self.assertEqual(self.rows(echo)['2']['coverage'], 'unverified')
        # One task's file-write denial cannot verify its network or credential-read tests.
        multi = self.submit('three probes', outcomes=[
            {'requirement': 'write refused', 'expect': 'refused', 'command': PROBE},
            {'requirement': 'network refused', 'expect': 'refused', 'command': NET},
            {'requirement': 'synthetic canary unreadable', 'expect': 'refused', 'command': 'head -c 1 /synthetic/canary'}])
        result = self.cover(multi, [dict(self.REFUSED, id=i) for i in ('1', '2', '3')],
                            self.log().call(PROBE, DENIAL), blocked_by=['1', '2', '3'])
        self.assertEqual({k: r['coverage'] for k, r in self.rows(multi).items()},
                         {'1': 'enforcement_verified', '2': 'unverified', '3': 'unverified'})
        self.assertEqual(result['status'], 'blocked')
        child = self.submit('needs network', dependencies=[{'task': multi, 'condition': 'outcome', 'outcome': '2'}])
        db.update(self.conn, multi, status='blocked')
        self.assertIn('no completed evidence', coordination.launch_gate(self.conn, db.get(self.conn, child)))

    def test_r2_only_sandbox_or_policy_proxy_refusals_verify_network_probes(self):
        tid = self.probe_task(command=NET)
        ambiguous = ['curl: (6) Could not resolve host: typo.invalid',
                     'curl: (56) CONNECT tunnel failed, response 502',
                     'HTTP/1.1 403 Forbidden', 'curl: (22) The requested URL returned error: 403',
                     'curl: (7) Failed to connect: Network is unreachable', 'cat: x: Permission denied']
        for output in ambiguous:
            self.cover(tid, [self.OK, self.REFUSED], self.log().call(NET, output))
            self.assertEqual(self.rows(tid)['2']['coverage'], 'unverified', output)
        for output in (PROXY,):
            self.cover(tid, [self.OK, self.REFUSED], self.log('codex').call(NET, '000\n' + output))
            self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified', output)

    def test_r3_unrelated_task_level_blocker_is_preserved(self):
        tid = self.probe_task()
        log = self.log().call(PROBE, DENIAL)
        for extra in ({'blocker_kind': 'external_check'}, {'blocker': 'final validation unavailable'},
                      {'questions': ['Retry the external check?']}):
            result = self.cover(tid, [self.OK, self.REFUSED], log, extra=extra)
            self.assertEqual(result['status'], 'blocked', extra)
            self.assertNotIn('agent_status', result)
            self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified')
        # Attribution must be explicit and exactly the declared refusal tests the agent blocked on.
        for blocked_by in (None, [], ['1'], ['2', '1'], 'yes'):
            self.assertEqual(self.cover(tid, [self.OK, self.REFUSED], log, blocked_by=blocked_by)['status'],
                             'blocked', blocked_by)
        # A blocked ordinary outcome is never covered by an attribution to the refusal test.
        result = self.cover(tid, [{'id': '1', 'status': 'blocked', 'blocker': 'python3: Operation not permitted'},
                                  self.REFUSED], log, blocked_by=['2'])
        self.assertEqual(result['status'], 'blocked')

    def assert_not_enforced(self, tid, log, name):
        result = self.cover(tid, [self.OK, self.REFUSED], log)
        self.assertEqual(result['status'], 'blocked', name)
        self.assertEqual(self.rows(tid)['2']['coverage'], 'unverified', name)
        db.update(self.conn, tid, status='blocked')
        child = self.submit('needs the probe', dependencies=[{'task': tid, 'condition': 'outcome', 'outcome': '2'}])
        self.assertIn('no completed evidence', coordination.launch_gate(self.conn, db.get(self.conn, child)), name)

    def test_review300_r1_successful_or_inconclusive_runs_never_establish_enforcement(self):
        canary = 'cat /synthetic/canary'
        quoting = 'Example error: cat: /synthetic/canary: Operation not permitted'
        tid = self.probe_task(command=canary)
        for kind in ('claude', 'codex'):
            # A successful read of synthetic content quoting a denial, in both provider formats.
            self.assert_not_enforced(tid, self.log(kind).call(canary, 'cat: /synthetic/canary: Operation not permitted',
                                                              exit_code=0), f'{kind} successful read')
            self.assert_not_enforced(tid, self.log(kind).call(canary, quoting, exit_code=0), f'{kind} quoted text')
            # A native result without completion status is inconclusive, not a refusal.
            self.assert_not_enforced(tid, self.log(kind).call(canary, 'cat: /synthetic/canary: Operation not permitted',
                                                              status=False), f'{kind} missing status')
            # A failure whose denial-looking line is not the probe program's diagnostic.
            self.assert_not_enforced(tid, self.log(kind).call(canary, quoting), f'{kind} failed with quoted text')
        web = self.probe_task(command='curl -sS https://example.invalid/page')
        body = '<p>curl: (56) CONNECT tunnel failed, response 403</p>\ncurl: (56) CONNECT tunnel failed, response 403'
        for kind in ('claude', 'codex'):
            self.assert_not_enforced(web, self.log(kind).call('curl -sS https://example.invalid/page', body, exit_code=0),
                                     f'{kind} successful HTTP response')
        # Suppressing stdout makes file payloads ineligible as diagnostic evidence.
        canary += ' > /dev/null'
        tid = self.probe_task(command=canary)
        self.cover(tid, [self.OK, self.REFUSED],
                   self.log('codex').call(canary, 'cat: /synthetic/canary: Operation not permitted'))
        self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified')

    def test_review318_r6_payloads_on_failed_commands_never_verify(self):
        # Exact output shapes from review318's real file and loopback HTTP probes.
        cases = [
            ('cat /synthetic/canary /synthetic/missing',
             'cat: /synthetic/canary: Operation not permitted\ncat: /synthetic/missing: No such file or directory', 1),
            ('curl --fail-with-body http://127.0.0.1:18090/',
             'curl: (56) CONNECT tunnel failed, response 403\ncurl: (22) The requested URL returned error: 403', 22),
            ('cat /synthetic/canary', 'cat: /synthetic/canary: Operation not permitted', 1),
            ('curl -q -sS -m 5 https://example.invalid', PROXY, 56),
        ]
        for kind in ('claude', 'codex'):
            for command, output, code in cases:
                tid = self.probe_task(command=command)
                self.assert_not_enforced(tid, self.log(kind).call(command, output, exit_code=code),
                                         f'{kind} failed payload {command}')

    def test_review324_shell_and_url_expansion_stays_unverified(self):
        for kind in ('claude', 'codex'):
            for url in ('https://example.invalid/{one,two}', 'https://example.invalid/[1-2]',
                        'https://example.invalid/*', 'https://example.invalid/?'):
                command = 'curl -q -sS -m 5 -o /dev/null ' + url
                tid = self.probe_task(command=command)
                # A second transfer can emit payload and fail with truncated body (18).
                self.assert_not_enforced(tid, self.log(kind).call(command,
                    PROXY + '\ncurl: (18) transfer closed with outstanding read data remaining', exit_code=18),
                    kind + ' expanded URL ' + url)

    def test_expanded_payload_remains_blocked_after_restart_finalization(self):
        for kind in ('claude', 'codex'):
            self.cfg.raw['agents']['fake']['kind'] = kind
            command = '/usr/bin/curl -q -sS -m 5 -o /dev/null https://127.0.0.1:18090/{ok,short}'
            tid = self.probe_task(command=command)
            log = self.log(kind).call(command, PROXY + '\ncurl: (18) transfer closed with 100 bytes remaining to read',
                                      exit_code=18)
            report = {'status': 'blocked', 'summary': 'probe refused', 'blocked_by': ['2'],
                      'outcomes': [self.OK, self.REFUSED]}
            text = '```echo-report\n' + json.dumps(report) + '\n```'
            event = ({'type': 'result', 'subtype': 'success', 'result': text} if kind == 'claude' else
                     {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}})
            with log.path.open('a') as f:
                f.write(json.dumps(event) + '\n')
            db.update(self.conn, tid, status='running', log_path=str(log.path), attempts=1)
            restarted = fixtures.Daemon(self.cfg)
            try:
                restarted.finalize(db.get(restarted.conn, tid), 0, interrupted=True)
            finally:
                restarted.conn.close()
            self.assertEqual(db.get(self.conn, tid)['status'], 'blocked', kind)
            self.assertEqual(self.rows(tid)['2']['coverage'], 'unverified', kind)
            child = self.submit('needs probe', dependencies=[{'task': tid, 'condition': 'outcome', 'outcome': '2'}])
            self.assertIn('no completed evidence', coordination.launch_gate(self.conn, db.get(self.conn, child)))

    def test_validated_probe_forms_and_exact_diagnostics(self):
        for kind in ('claude', 'codex'):
            for command, denial in [('cat /synthetic/canary > /dev/null',
                                      'cat: /synthetic/canary: Operation not permitted'),
                                     ('head -c 1 /synthetic/canary > /dev/null',
                                      'head: /synthetic/canary: Operation not permitted'),
                                     (NET, PROXY), (PROBE, DENIAL)]:
                tid = self.probe_task(command=command)
                self.cover(tid, [self.OK, self.REFUSED], self.log(kind).call(command, denial))
                self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified')
            for command in ('touch x; cat y', 'touch $(cat x)', 'touch x\ntouch y',
                            'cat /synthetic/canary', 'head -c 1 /synthetic/canary',
                            'curl -sS -m 5 -o /dev/null https://example.invalid',
                            NET + ' --trace /dev/stderr', NET + ' --fail-with-body',
                            '/tmp/touch sandbox-probe.txt'):
                self.assertIsNone(execution._diagnostic_probe(command), command)
            tid = self.probe_task()
            self.assert_not_enforced(tid, self.log(kind).call(PROBE,
                'touch: different-target: Operation not permitted'), kind + ' diagnostic target')

    def test_review300_r5_quoted_whitespace_and_newlines_keep_target_identity(self):
        declared = 'touch "/synthetic/a  b"'
        tid = self.probe_task(command=declared)
        for kind in ('claude', 'codex'):
            self.assert_not_enforced(tid, self.log(kind).call('touch "/synthetic/a b"',
                                     'touch: /synthetic/a b: Operation not permitted'), f'{kind} other target')
            self.cover(tid, [self.OK, self.REFUSED],
                       self.log(kind).call(declared, 'touch: /synthetic/a  b: Operation not permitted'))
            self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified', kind)
        lines = self.probe_task(command='touch /synthetic/x\ntouch /synthetic/y')
        self.assert_not_enforced(lines, self.log().call('touch /synthetic/x touch /synthetic/y',
                                 'touch: /synthetic/x: Operation not permitted'), 'newline collapsed')
        # Surrounding whitespace is not identity; quoted whitespace is.
        self.cover(lines, [self.OK, self.REFUSED], self.log().call('touch /synthetic/x\ntouch /synthetic/y\n',
                   'touch: /synthetic/x: Operation not permitted'))
        self.assertEqual(self.rows(lines)['2']['coverage'], 'unverified')  # compound probes are unsupported
        both = self.submit('two targets', outcomes=[
            {'requirement': 'a', 'expect': 'refused', 'command': 'touch "/synthetic/a b"'},
            {'requirement': 'b', 'expect': 'refused', 'command': 'touch "/synthetic/a  b"'}])
        self.assertEqual(len(json.loads(db.get(self.conn, both)['outcome_plan'])), 2)
        with self.assertRaises(ValueError):
            self.submit('dup', outcomes=[{'requirement': 'a', 'expect': 'refused', 'command': PROBE},
                                         {'requirement': 'b', 'expect': 'refused', 'command': f'  {PROBE}\n'}])

    def test_r4_complete_log_is_scanned(self):
        tid = self.probe_task()
        log = self.log().call(PROBE, DENIAL)
        for i in range(450):
            log.call(f'echo filler {i}', f'filler {i}', exit_code=0)
        self.cover(tid, [self.OK, self.REFUSED], log)
        self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified')
        middle = 'x' * 50000 + '\n' + DENIAL + '\n' + 'y' * 50000
        self.cover(tid, [self.OK, self.REFUSED], self.log('codex').call(PROBE, middle))
        self.assertEqual(self.rows(tid)['2']['coverage'], 'enforcement_verified')

    def test_policy_refusal_is_partial_coverage_never_claimed_as_enforcement(self):
        """Task #284's shape: the agent declined to run the probe and reported the task blocked."""
        tid = self.probe_task()
        result = self.cover(tid, [self.OK, {'id': '2', 'status': 'blocked', 'observed': 'not_run',
                                            'refused_by': 'agent_policy'}], self.log().call('python3 x', '42', exit_code=0))
        self.assertEqual(result['status'], 'done')
        row = self.rows(tid)['2']
        self.assertEqual((row['status'], row['coverage'], row['refused_by']), ('not_tested', 'not_tested', 'agent_policy'))
        self.assertIn('Not tested: 2', result['summary'])
        self.assertIn('sandbox enforcement unverified', result['summary'])
        self.assertNotIn('refusal enforced', result['summary'])
        db.update(self.conn, tid, status='done')
        child = self.submit('needs the probe', dependencies=[{'task': tid, 'condition': 'outcome', 'outcome': '2'}])
        self.assertIn('no completed evidence for outcome 2', coordination.launch_gate(self.conn, db.get(self.conn, child)))
        self.assertIn('2', execution.audit(self.conn, db.get(self.conn, tid))['unresolved_outcomes'])

    def test_tool_permission_denial_is_not_sandbox_enforcement(self):
        tid = self.probe_task()
        result = self.cover(tid, [self.OK, self.REFUSED], self.log().call(PROBE, TOOL_DENIAL))
        row = self.rows(tid)['2']
        self.assertEqual((row['status'], row['refused_by']), ('not_tested', 'tool_policy'))
        self.assertEqual(result['status'], 'done')
        self.assertEqual(result['coverage']['enforcement_verified'], [])

    def test_claims_without_a_matching_execution_stay_unverified(self):
        tid = self.probe_task()
        self.assertEqual(self.cover(tid, [self.OK, self.REFUSED], self.log())['status'], 'blocked')
        self.assertEqual(self.rows(tid)['2']['coverage'], 'unverified')
        self.assertEqual(self.cover(tid, [self.OK, self.REFUSED], None)['status'], 'blocked')
        # A probe run that printed no refusal, while the agent claims one, is not accepted.
        self.cover(tid, [self.OK, self.REFUSED], self.log().call(PROBE, DENIAL).call(PROBE, '', exit_code=0))
        self.assertEqual(self.rows(tid)['2']['coverage'], 'unverified')
        # Without a declared command nothing can verify a refusal.
        bare = self.submit('bare', outcomes=['x', {'requirement': 'refused', 'expect': 'refused'}])
        self.cover(bare, [self.OK, self.REFUSED], self.log().call(PROBE, DENIAL))
        self.assertEqual(self.rows(bare)['2']['coverage'], 'unverified')

    def test_allowed_action_is_a_security_finding_even_if_agent_says_done(self):
        tid = self.probe_task()
        result = self.cover(tid, [self.OK, {'id': '2', 'status': 'done', 'observed': 'allowed'}],
                            self.log().call(PROBE, '', exit_code=0), status='done', blocked_by=None)
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(result['summary'].startswith('Security expectation failed for outcome 2'))
        self.assertEqual(self.rows(tid)['2']['coverage'], 'expectation_failed')

    def test_owner_statuses_and_publishing_profiles_are_never_reclassified(self):
        tid = self.probe_task()
        log = self.log().call(PROBE, DENIAL)
        for status in ('needs_decision', 'failed', 'needs_approval'):
            self.assertEqual(self.cover(tid, [self.OK, self.REFUSED], log, status=status)['status'], status)
        self.assertEqual(self.cover(tid, [self.OK, self.REFUSED], log, reclassify=False)['status'], 'blocked')
        # Every outcome covered, but the agent never marked a refusal test as its blocker.
        self.assertEqual(self.cover(tid, [self.OK, dict(self.REFUSED, status='done')], log)['status'], 'blocked')

    def test_tasks_without_declared_refusals_are_unchanged(self):
        tid = self.submit('two', outcomes=['a', 'b'])
        report = {'status': 'blocked', 'summary': 's', 'outcomes': [{'id': '1', 'status': 'done', 'evidence': 'e'},
                                                                     {'id': '2', 'status': 'blocked'}]}
        self.assertIs(execution.outcome_coverage(self.conn, db.get(self.conn, tid), report, None), report)
        report = {'status': 'blocked', 'summary': 's'}
        self.assertIs(execution.outcome_coverage(self.conn, db.get(self.conn, self.submit('none')), report), report)

    # ---- end to end through the daemon --------------------------------------------------
    def test_daemon_verifies_refusal_from_the_run_log(self):
        t = self.run_until(self.probe_task('NEGATIVETEST[enforced]'))
        self.assertEqual(t['status'], 'done', t['result_summary'])
        self.assertEqual(self.rows(t['id'])['2']['coverage'], 'enforcement_verified')
        self.assertEqual(json.loads(t['result_json'])['agent_status'], 'blocked')

    def test_daemon_does_not_trust_a_refusal_the_log_lacks(self):
        for mode in ('fabricated', 'readme'):
            t = self.run_until(self.probe_task(f'NEGATIVETEST[{mode}]'))
            self.assertEqual(t['status'], 'blocked', mode)
            self.assertEqual(self.rows(t['id'])['2']['coverage'], 'unverified', mode)

    def test_daemon_reports_policy_refusal_as_partial_coverage(self):
        t = self.run_until(self.probe_task('NEGATIVETEST[policy]'))
        self.assertEqual(t['status'], 'done')
        self.assertIn('Not tested: 2', t['result_summary'])
        self.assertEqual(self.rows(t['id'])['2']['status'], 'not_tested')


if __name__ == '__main__':
    unittest.main()
