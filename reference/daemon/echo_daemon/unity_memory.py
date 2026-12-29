"""Read-only, bounded observation of an already authorized Unity batch tree.

This does not launch Unity, acquire/release leases, kill processes, or select a
memory admission policy. Use separate output directories for cold import
and validation. A sampled RSS sum is not an exact physical-footprint high water
mark: shared pages may be counted twice and brief children/peaks can be missed.
"""
import argparse
import json
import math
import time
from pathlib import Path

from . import capacity, procinfo
from .config import Config


class ProcessTree:
    def __init__(self, pid, identity):
        self.root = pid
        self.known = {pid: identity}

    def sample(self, rows):
        if rows is None:
            return {'error': 'process inspection unavailable', 'processes': [], 'rss_mb': None}
        members = {pid for pid, identity in self.known.items()
                   if pid in rows and rows[pid]['identity'] == identity}
        while True:
            children = {pid for pid, row in rows.items() if row['parent'] in members}
            if children <= members:
                break
            members |= children
        processes, unknown = [], []
        for pid in sorted(members):
            row = rows[pid]
            self.known[pid] = row['identity']
            if 'Z' in row['state']:
                continue
            rss = procinfo.resident_bytes(pid)
            # Guard against PID reuse during the RSS read as well as between
            # samples. Previously seen children remain attributed if reparented.
            identity = procinfo.started(pid)
            if rss is None or not identity or ' '.join(identity.split()) != row['identity']:
                if getattr(rows, 'missing_state', lambda _: 'unknown')(pid) == 'gone':
                    continue  # exited/reaped between enumeration and RSS read
                unknown.append(pid)
                continue
            processes.append({'pid': pid, 'parent': row['parent'], 'identity': row['identity'],
                              'rss_mb': rss / (1024 * 1024)})
        missing = [pid for pid, identity in self.known.items() if pid not in rows and
                   getattr(rows, 'missing_state', lambda _: 'unknown')(pid) != 'gone']
        return {'processes': processes, 'unknown_pids': sorted(set(unknown + missing)),
                'rss_mb': None if unknown or missing else sum(p['rss_mb'] for p in processes),
                'live_count': len(processes), 'seen_count': len(self.known)}


def summarize(samples, phase, pid, ended):
    trees = [s['tree'] for s in samples]
    hosts = [s['host'] for s in samples]
    rss = [s['rss_mb'] for s in trees if s.get('rss_mb') is not None]
    available = [h['available_memory_mb'] for h in hosts if 'available_memory_mb' in h]
    pressures = [h.get('memory_pressure', 'unknown') for h in hosts]
    telemetry_ok = all(t.get('rss_mb') is not None for t in trees) and all(
        not h.get('error') and not h.get('memory_error') and h.get('available_memory_mb') is not None
        and h.get('memory_pressure') in ('normal', 'warning', 'critical') for h in hosts)
    result = {'phase': phase, 'root_pid': pid, 'samples': len(samples), 'process_tree_exited': ended,
              'telemetry_complete': bool(samples) and telemetry_ok,
              'unknown_tree_samples': sum(t.get('rss_mb') is None for t in trees),
              'sampled_tree_peak_rss_mb': max(rss, default=None),
              'min_available_memory_mb': min(available, default=None),
              'pressure_states': sorted(set(pressures)),
              'max_seen_processes': max((t.get('seen_count', 0) for t in trees), default=0),
              'limitations': 'Sampled RSS sum, not exact physical footprint/peak; shared pages may overlap; '
                             'processes and peaks between samples or before attachment may be missed. '
                             'Process exit is not proof of successful Unity validation. Retain Unity logs/exit status.'}
    for key in ('swapouts_mb', 'pageouts_mb'):
        values = [h[key] for h in hosts if key in h]
        result[key.replace('_mb', '_delta_mb')] = values[-1] - values[0] if len(values) > 1 else None
    result['peak_compressor_mb'] = max((h['compressor_mb'] for h in hosts if 'compressor_mb' in h), default=None)
    return result


def observe(pid, output, *, phase, seconds=600, interval=1):
    if pid <= 0 or not math.isfinite(seconds) or not 0 < seconds <= 3600:
        raise ValueError('positive PID and observation duration up to 3600 seconds required')
    if not math.isfinite(interval) or not .1 <= interval <= 10:
        raise ValueError('sample interval must be between 0.1 and 10 seconds')
    identity = procinfo.started(pid)
    if not identity:
        raise ValueError('root process start identity unavailable')
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)  # never overwrite a prior candidate
    cfg = Config({'daemon': {'state_dir': str(output)}}, output / 'observer-only.toml')
    tree = ProcessTree(pid, ' '.join(identity.split()))
    start, samples, ended = time.monotonic(), [], False
    # Flush each observation so interrupted/failed runs retain honest partial evidence.
    with (output / 'samples.jsonl').open('x') as stream:
        while True:
            sample = {'at': time.time(), 'elapsed_seconds': time.monotonic() - start,
                      'tree': tree.sample(procinfo.snapshot()), 'host': capacity.sample(cfg, pressure=True)}
            samples.append(sample)
            stream.write(json.dumps(sample) + '\n')
            stream.flush()
            ended = sample['tree'].get('rss_mb') == 0 and sample['tree'].get('live_count') == 0
            # Task375 exposed a racing compiler-child read during a healthy
            # import. Keep that sample unknown, but retain subsequent peaks.
            # A missing whole process view or denied host probe still stops.
            unavailable = (bool(sample['tree'].get('error')) or
                           sample['host'].get('pressure_retryable') is False or
                           sample['host'].get('memory_retryable') is False or
                           sample['host'].get('error_retryable') is False)
            if ended or unavailable or time.monotonic() - start >= seconds:
                break
            time.sleep(min(interval, max(0, seconds - (time.monotonic() - start))))
    result = summarize(samples, phase, pid, ended)
    (output / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--phase', choices=('cold-import', 'validation'), required=True)
    parser.add_argument('--seconds', type=float, default=600)
    parser.add_argument('--interval', type=float, default=1)
    args = parser.parse_args()
    result = observe(args.pid, args.output, phase=args.phase, seconds=args.seconds, interval=args.interval)
    print(json.dumps(result, indent=2))
    return 0 if result['telemetry_complete'] and result['process_tree_exited'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
