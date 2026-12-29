"""Memory telemetry is separate from Unity execution/validation evidence."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_daemon  # adds daemon to sys.path
from echo_daemon import capacity, procinfo, unity_memory
from echo_daemon.config import Config


VM = '''Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free: 100.
Pages inactive: 200.
Pages speculative: 300.
Pages purgeable: 9999.
File-backed pages: 9999.
Pages occupied by compressor: 400.
Swapouts: 500.
Pageouts: 600.
'''


class UnityMemoryTests(unittest.TestCase):
    def test_pressure_states_unknown_and_denial(self):
        with patch.object(capacity.sys, 'platform', 'darwin'):
            for raw, expected in (('1\n', 'normal'), ('2', 'warning'), ('4', 'critical')):
                with patch.object(capacity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, raw)) as run:
                    self.assertEqual(capacity.memory_pressure(), expected)
                    self.assertEqual(run.call_args.args[0], ['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'])
            with patch.object(capacity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '0')):
                with self.assertRaisesRegex(ValueError, 'unrecognized'):
                    capacity.memory_pressure()
            with patch.object(capacity.subprocess, 'run', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    capacity.memory_pressure()
        with patch.object(capacity.sys, 'platform', 'unsupported'):
            with self.assertRaisesRegex(ValueError, 'requires macOS'):
                capacity.memory_pressure()

    def test_diagnostic_counters_do_not_inflate_available_memory(self):
        self.assertEqual(capacity.parse_vm_stat(VM), 600 / 64)
        self.assertEqual(capacity.vm_counters(VM), {'compressor_mb': 400 / 64, 'swapouts_mb': 500 / 64,
                                                  'pageouts_mb': 600 / 64})
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config({'daemon': {'state_dir': directory}}, Path(directory) / 'config')
            with patch.object(capacity.sys, 'platform', 'darwin'), \
                    patch.object(capacity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, VM)), \
                    patch.object(capacity, 'memory_pressure', side_effect=PermissionError):
                snapshot = capacity.sample(cfg, pressure=True)
            self.assertNotIn('memory_pressure', snapshot)
            self.assertIn('PermissionError', snapshot['pressure_error'])
            self.assertFalse(snapshot['pressure_retryable'])
            self.assertEqual(snapshot['compressor_mb'], 6.25)
            self.assertEqual(snapshot['available_memory_mb'], 9.4)
            with patch.object(capacity.sys, 'platform', 'darwin'), \
                    patch.object(capacity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, VM)), \
                    patch.object(capacity, 'memory_pressure', side_effect=subprocess.TimeoutExpired('sysctl', 2, stderr=b'timeout')):
                snapshot = capacity.sample(cfg, pressure=True)
            self.assertTrue(snapshot['pressure_retryable'])
            self.assertIn('timeout', snapshot['pressure_error'])

    def rows(self, *processes):
        return {pid: {'pid': pid, 'parent': parent, 'identity': identity, 'state': 'S'}
                for pid, parent, identity in processes}

    def test_sampler_keeps_cpu_disk_when_memory_is_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config({'daemon': {'state_dir': directory}}, Path(directory) / 'config')
            for platform, probe in (('darwin', PermissionError('denied')),
                                    ('darwin', subprocess.TimeoutExpired('vm_stat', 2)),
                                    ('darwin', subprocess.CompletedProcess([], 0, 'malformed')),
                                    ('unsupported', None)):
                with self.subTest(platform=platform, probe=probe), \
                        patch.object(capacity.sys, 'platform', platform), \
                        patch.object(capacity.subprocess, 'run', side_effect=probe if isinstance(probe, Exception) else None,
                                     return_value=probe), \
                        patch.object(capacity, 'memory_pressure', return_value='critical'), \
                        patch.object(capacity.os, 'getloadavg', return_value=(1, 2, 3)):
                    snapshot = capacity.sample(cfg, pressure=True)
                self.assertNotIn('error', snapshot)
                self.assertNotIn('available_memory_mb', snapshot)
                self.assertIn('memory_error', snapshot)
                self.assertEqual(snapshot['memory_pressure'], 'critical')
                self.assertEqual(snapshot['load_5m'], 2)
                self.assertGreater(snapshot['state_disk_free_mb'], 0)

    def test_nonmemory_observation_failure_stays_an_admission_error(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config({'daemon': {'state_dir': directory}}, Path(directory) / 'config')
            with patch.object(capacity.sys, 'platform', 'darwin'), \
                    patch.object(capacity.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, VM)), \
                    patch.object(capacity.shutil, 'disk_usage', side_effect=OSError('disk unavailable')):
                snapshot = capacity.sample(cfg)
            self.assertIn('error', snapshot)
            self.assertFalse(snapshot['error_retryable'])
            self.assertEqual(snapshot['available_memory_mb'], 9.4)

    def test_general_agent_memory_reservations_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config({'daemon': {'state_dir': directory}, 'execution': {'owner_task_admission': True},
                          'workspaces': {'other': {'path': directory}}}, Path(directory) / 'config')
            task = {'workspace': 'other'}
            snapshot = {'available_memory_mb': 1536, 'load_5m': 0, 'cpus': 8, 'state_disk_free_mb': 50000}
            self.assertIsNone(capacity.resource_wait(cfg, task, snapshot, preparing=1))
            self.assertEqual(capacity.resource_wait(cfg, task, snapshot, preparing=2)['kind'], 'memory')
            self.assertIsNone(capacity.resource_wait(cfg, task, snapshot, preparing=2, check_memory=False))

    def test_missing_memory_is_incomplete_telemetry_not_validation_failure(self):
        samples = [{'tree': {'rss_mb': 0, 'live_count': 0}, 'host': {
            'memory_error': 'probe unavailable', 'memory_pressure': 'normal'}}]
        result = unity_memory.summarize(samples, 'validation', 10, True)
        self.assertFalse(result['telemetry_complete'])
        self.assertTrue(result['process_tree_exited'])
        self.assertIsNone(result['min_available_memory_mb'])
        self.assertIn('not proof of successful Unity validation', result['limitations'])

    def test_memory_probe_denial_stops_only_the_observer(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(procinfo, 'started', return_value='identity'), \
                patch.object(procinfo, 'snapshot', return_value={}), \
                patch.object(unity_memory.ProcessTree, 'sample', return_value={'rss_mb': 123, 'live_count': 1}), \
                patch.object(capacity, 'sample', return_value={
                    'memory_error': 'denied', 'memory_retryable': False, 'memory_pressure': 'normal'}), \
                patch.object(unity_memory.time, 'sleep') as sleep:
            result = unity_memory.observe(10, Path(directory) / 'partial', phase='validation')
        self.assertFalse(result['telemetry_complete'])
        self.assertFalse(result['process_tree_exited'])
        self.assertEqual(result['samples'], 1)
        sleep.assert_not_called()

    def test_children_grandchildren_reparenting_and_pid_reuse(self):
        tree = unity_memory.ProcessTree(10, 'root')
        rows = self.rows((10, 1, 'root'), (11, 10, 'child'), (12, 11, 'grandchild'), (20, 1, 'owner'))
        with patch.object(procinfo, 'resident_bytes', return_value=1024 * 1024), \
                patch.object(procinfo, 'started', side_effect=lambda pid: rows[pid]['identity']):
            sample = tree.sample(rows)
            self.assertEqual(sample['rss_mb'], 3)
            self.assertEqual([p['pid'] for p in sample['processes']], [10, 11, 12])
            rows = self.rows((10, 1, 'root'), (11, 1, 'child'), (12, 1, 'replacement'))
            sample = tree.sample(rows)
            self.assertEqual(sample['rss_mb'], 2)
            self.assertEqual([p['pid'] for p in sample['processes']], [10, 11])

    def test_inaccessible_or_unobserved_processes_are_not_zero(self):
        tree = unity_memory.ProcessTree(10, 'root')
        rows = self.rows((10, 1, 'root'))
        self.assertIsNone(tree.sample(None)['rss_mb'])
        with patch.object(procinfo, 'resident_bytes', return_value=None), patch.object(procinfo, 'started', return_value='root'):
            self.assertIsNone(tree.sample(rows)['rss_mb'])
        self.assertIsNone(tree.sample({})['rss_mb'])  # partial snapshot cannot prove exit

    def test_verified_exit_between_enumeration_and_rss_read_is_not_unknown(self):
        tree = unity_memory.ProcessTree(10, 'root')
        rows = procinfo.ProcessSnapshot(self.rows((10, 1, 'root')))
        with patch.object(procinfo, 'resident_bytes', return_value=None), \
                patch.object(procinfo, 'started', return_value=None), \
                patch.object(procinfo.ProcessSnapshot, 'missing_state', return_value='gone'):
            self.assertEqual(tree.sample(rows)['rss_mb'], 0)
            self.assertEqual(tree.sample(procinfo.ProcessSnapshot())['rss_mb'], 0)

    def test_summary_retains_pressure_and_swap_deltas_without_claiming_pass(self):
        samples = [{'tree': {'rss_mb': rss, 'seen_count': 3}, 'host': {
            'available_memory_mb': memory, 'memory_pressure': pressure, 'swapouts_mb': swap,
            'pageouts_mb': swap, 'compressor_mb': 1000}} for rss, memory, pressure, swap in (
                (1000, 5000, 'normal', 500), (3000, 3000, 'warning', 550), (0, 4000, 'normal', 550))]
        result = unity_memory.summarize(samples, 'cold-import', 10, True)
        self.assertEqual(result['sampled_tree_peak_rss_mb'], 3000)
        self.assertEqual(result['min_available_memory_mb'], 3000)
        self.assertEqual(result['swapouts_delta_mb'], 50)
        self.assertEqual(result['pressure_states'], ['normal', 'warning'])
        self.assertTrue(result['telemetry_complete'])
        samples[1]['host'].pop('memory_pressure')
        self.assertFalse(unity_memory.summarize(samples, 'validation', 10, False)['telemetry_complete'])
        self.assertFalse(unity_memory.summarize([], 'validation', 10, False)['telemetry_complete'])

    def test_observer_output_never_replaces_prior_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'cold'
            tree_sample = {'rss_mb': 0, 'processes': [], 'live_count': 0, 'seen_count': 1}
            with patch.object(procinfo, 'started', return_value='identity'), \
                    patch.object(procinfo, 'snapshot', return_value={}), \
                    patch.object(unity_memory.ProcessTree, 'sample', return_value=tree_sample), \
                    patch.object(capacity, 'sample', return_value={'memory_pressure': 'normal', 'available_memory_mb': 5000}):
                result = unity_memory.observe(10, output, phase='cold-import')
                self.assertEqual(json.loads((output / 'summary.json').read_text()), result)
                self.assertEqual(len((output / 'samples.jsonl').read_text().splitlines()), 1)
                with self.assertRaises(FileExistsError):
                    unity_memory.observe(10, output, phase='validation')

    def test_observer_stops_on_denied_telemetry_and_retains_partial_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'denied'
            with patch.object(procinfo, 'started', return_value='identity'), \
                    patch.object(procinfo, 'snapshot', return_value={}), \
                    patch.object(unity_memory.ProcessTree, 'sample', return_value={'rss_mb': 123, 'live_count': 1}), \
                    patch.object(capacity, 'sample', return_value={'pressure_error': 'denied', 'pressure_retryable': False}), \
                    patch.object(unity_memory.time, 'sleep') as sleep:
                result = unity_memory.observe(10, output, phase='validation')
                self.assertFalse(result['telemetry_complete'])
                self.assertFalse(result['process_tree_exited'])
                sleep.assert_not_called()
                self.assertTrue((output / 'samples.jsonl').is_file())

    def test_375_transient_child_unknown_retains_later_peak_and_incomplete_coverage(self):
        # Port of Tools/MemoryCalibration375/test_observe.py's real-run regression.
        host = {'memory_pressure': 'normal', 'available_memory_mb': 5000}
        trees = [
            {'rss_mb': 100, 'live_count': 1, 'seen_count': 1},
            {'rss_mb': None, 'unknown_pids': [123], 'live_count': 1, 'seen_count': 2},
            {'rss_mb': 1500, 'live_count': 1, 'seen_count': 2},
            {'rss_mb': 0, 'live_count': 0, 'seen_count': 2}]
        with tempfile.TemporaryDirectory() as directory, patch.object(procinfo, 'started', return_value='identity'), \
                patch.object(procinfo, 'snapshot', return_value={}), \
                patch.object(unity_memory.ProcessTree, 'sample', side_effect=trees), \
                patch.object(capacity, 'sample', return_value=host), patch.object(unity_memory.time, 'sleep'):
            result = unity_memory.observe(10, Path(directory)/'evidence', phase='cold-import')
            rows = [json.loads(line) for line in (Path(directory)/'evidence/samples.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows), 4)
        self.assertIsNone(rows[1]['tree']['rss_mb'])
        self.assertEqual(result['sampled_tree_peak_rss_mb'], 1500)
        self.assertEqual(result['unknown_tree_samples'], 1)
        self.assertTrue(result['process_tree_exited'])
        self.assertFalse(result['telemetry_complete'])

    def test_whole_process_inspection_failure_stops_without_retry(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(procinfo, 'started', return_value='identity'), \
                patch.object(procinfo, 'snapshot', return_value=None), \
                patch.object(capacity, 'sample', return_value={'memory_pressure': 'normal'}), \
                patch.object(unity_memory.time, 'sleep') as sleep:
            result = unity_memory.observe(10, Path(directory)/'evidence', phase='cold-import')
        self.assertFalse(result['telemetry_complete'])
        self.assertFalse(result['process_tree_exited'])
        self.assertEqual(result['samples'], 1)
        sleep.assert_not_called()

    def test_persistent_unknown_is_bounded_and_never_proves_exit(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(procinfo, 'started', return_value='identity'), \
                patch.object(procinfo, 'snapshot', return_value={}), \
                patch.object(unity_memory.ProcessTree, 'sample', return_value={'rss_mb': None, 'live_count': 0}), \
                patch.object(capacity, 'sample', return_value={'memory_pressure': 'normal'}), \
                patch.object(unity_memory.time, 'monotonic', side_effect=[0, 0, 1, 1, 2, 5]), \
                patch.object(unity_memory.time, 'sleep') as sleep:
            result = unity_memory.observe(10, Path(directory)/'evidence', phase='cold-import', seconds=5)
        self.assertEqual(result['samples'], 2)
        self.assertEqual(result['unknown_tree_samples'], 2)
        self.assertFalse(result['process_tree_exited'])
        self.assertFalse(result['telemetry_complete'])
        sleep.assert_called_once()

    @unittest.skipUnless(sys.platform == 'darwin', 'native process tree fixture uses macOS libproc')
    def test_observer_counts_real_child_tree_during_bounded_observation(self):
        code = ('import subprocess,sys,time\n'
                'p=subprocess.Popen([sys.executable,"-c","import time; x=bytearray(8*1024*1024); time.sleep(2)"])\n'
                'print("ready",flush=True)\n'
                'p.wait()\n'
                'time.sleep(.2)\n')
        child = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            with tempfile.TemporaryDirectory() as directory, patch.object(capacity, 'sample', return_value={
                    'memory_pressure': 'normal', 'available_memory_mb': 5000}):
                result = unity_memory.observe(child.pid, Path(directory) / 'native', phase='validation', seconds=.1, interval=.1)
                self.assertTrue(result['telemetry_complete'], result)
                self.assertFalse(result['process_tree_exited'], result)
                self.assertEqual(result['max_seen_processes'], 2)
                self.assertGreater(result['sampled_tree_peak_rss_mb'], 0)
        finally:
            child.wait(timeout=5)
            child.stdout.close()

    @unittest.skipUnless(sys.platform == 'darwin', 'native RSS uses macOS libproc')
    def test_real_self_and_child_rss(self):
        child = subprocess.Popen([sys.executable, '-c', 'import time; x=bytearray(8*1024*1024); time.sleep(10)'])
        try:
            self.assertGreater(procinfo.resident_bytes(os.getpid()), 0)
            self.assertGreater(procinfo.resident_bytes(child.pid), 0)
        finally:
            child.terminate()
            child.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
