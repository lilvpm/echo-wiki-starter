"""Process start identity through libproc, with ps only as a fallback."""
import os
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_daemon  # noqa: F401  (puts daemon/ on sys.path, like the other suites)
from echo_daemon import procinfo, runner


class ProcInfoTests(unittest.TestCase):
    def child(self):
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=5)))
        return proc

    def test_lstart_format_matches_ps(self):
        # ps pads single-digit days with a space: "Wed Dec  2 18:01:23 2026".
        stamp = time.mktime((2026, 12, 2, 18, 1, 23, 0, 0, -1))
        self.assertEqual(procinfo.format_lstart(stamp), 'Wed Dec  2 18:01:23 2026')
        stamp = time.mktime((2026, 12, 12, 8, 1, 3, 0, 0, -1))
        self.assertEqual(procinfo.format_lstart(stamp), 'Sat Dec 12 08:01:03 2026')

    @unittest.skipUnless(sys.platform == 'darwin', 'libproc is macOS-only')
    def test_libproc_reads_self_and_own_child_without_ps(self):
        proc = self.child()
        with patch.object(procinfo.subprocess, 'run', side_effect=PermissionError('operation not permitted: ps')):
            own, child = procinfo.started(os.getpid()), procinfo.started(proc.pid)
            snap = procinfo.snapshot()
        self.assertIsNotNone(own)
        self.assertIsNotNone(child)
        self.assertIn(proc.pid, snap)
        self.assertEqual(snap[proc.pid]['parent'], os.getpid())
        self.assertEqual(snap[proc.pid]['identity'], ' '.join(child.split()))
        self.assertNotIn('Z', snap[proc.pid]['state'])

    @unittest.skipUnless(sys.platform == 'darwin', 'libproc is macOS-only')
    def test_identity_agrees_with_ps_where_ps_is_permitted(self):
        proc = self.child()
        theirs = procinfo._ps_lstart(proc.pid)
        if theirs is None:
            self.skipTest('ps is not permitted here; libproc result checked elsewhere')
        self.assertEqual(procinfo.started(proc.pid), theirs)

    def test_exited_pid_is_unknown_not_reused(self):
        proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        proc.wait(timeout=10)
        self.assertIsNone(procinfo.bsdinfo(proc.pid))
        self.assertFalse(runner.agent_alive(proc.pid, 'Thu Jan  1 00:00:00 1970'))

    def test_falls_back_to_ps_without_libproc(self):
        fake = subprocess.CompletedProcess([], 0, stdout='Wed Dec  2 18:01:23 2026\n', stderr='')
        with patch.object(procinfo, '_lib', return_value=None), \
                patch.object(procinfo.subprocess, 'run', return_value=fake):
            # Kept verbatim so identities already recorded by older daemons still match.
            self.assertEqual(procinfo.started(123), 'Wed Dec  2 18:01:23 2026')

    def test_nothing_works_means_unknown(self):
        with patch.object(procinfo, '_lib', return_value=None), \
                patch.object(procinfo.subprocess, 'run', side_effect=PermissionError):
            self.assertIsNone(procinfo.started(os.getpid()))
            self.assertIsNone(procinfo.snapshot())
            self.assertEqual(procinfo.preflight()['process_identity'], 'unavailable')

    @unittest.skipUnless(sys.platform == 'darwin', 'libproc is macOS-only')
    def test_preflight_reports_libproc(self):
        result = procinfo.preflight()
        print('PROCINFO_PREFLIGHT', result, flush=True)
        self.assertEqual(result['process_identity'], 'libproc')
        self.assertTrue(result['self'] and result['child'])

    def test_runner_pid_started_uses_procinfo(self):
        with patch.object(procinfo, 'started', return_value='X') as started:
            self.assertEqual(runner.pid_started(42), 'X')
        started.assert_called_once_with(42)

    def test_partial_snapshot_never_reports_unreadable_process_dead(self):
        snap = procinfo.ProcessSnapshot()
        with patch.object(procinfo.os, 'kill', side_effect=PermissionError):
            self.assertEqual(snap.missing_state(123), 'unknown')
        with patch.object(procinfo.os, 'kill', return_value=None):
            self.assertEqual(snap.missing_state(123), 'unknown')
        with patch.object(procinfo.os, 'kill', side_effect=ProcessLookupError):
            self.assertEqual(snap.missing_state(123), 'gone')


if __name__ == '__main__':
    unittest.main()
