"""Execution admission, distinct from submission and from authorization.

Owner request sources are written by the CLI/authenticated voice front doors,
never taken from an agent report. Automatic continuations, reviews, fixes and
managed children deliberately do not inherit the owner's count exemption.
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import db

OWNER_SOURCES = frozenset(('cli', 'cli-answer', 'cli-steer', 'voice', 'voice-reply', 'voice-steer', 'voice-consult',
                           'approval-cli', 'approval-voice', 'approval-mac-dialog'))


def enabled(cfg):
    return bool(cfg.raw.get('execution', {}).get('owner_task_admission', False))


def owner_task(task):
    return task['source'] in OWNER_SOURCES


def owner_directed(conn, task):
    """Owner work: a front-door owner request, or an automatic budget continuation of one.

    Provenance comes from the stored root row, never from an agent report. Reviews,
    fix rounds, managed children and autonomous roots stay autonomous.
    """
    if owner_task(task):
        return True
    if conn is None or task['source'] not in db.AUTO_SOURCES:
        return False
    return db.root_of(conn, task)['source'] in OWNER_SOURCES


def lock_for(cfg, conn, task):
    profile = cfg.profile(task['profile'])
    if not profile.get('exclusive', True):
        return None
    ws = cfg.workspace(task['workspace'])
    if ws.get('lock_per_workstream'):
        # validate_task enforces worktree + sandbox + daemon publication before
        # admission; never use a task-supplied file/path list to waive a lock.
        return f"{ws['lock']}:workstream:{db.root_of(conn, task)['id']}"
    return cfg.lock_name(task['workspace'], task['agent'])


def count_wait(cfg, task, active, conn=None):
    """active is {task_id: (stored task, held lock)}; callers deduplicate jobs/PIDs.

    Fixed counts bound autonomous work only (owner decision, Dec 4 and Dec 10, 2026).
    Owner-directed work is neither limited nor counted: it waits only for real
    conflicts (locks, claims, dependencies, leases), never for an arbitrary slot.
    """
    if owner_directed(conn, task) or (enabled(cfg) and owner_task(task)):
        return None
    counted = [value for value in active.values()
               if not owner_directed(conn, value[0]) and not (enabled(cfg) and owner_task(value[0]))]
    limit = cfg.daemon.get('max_concurrent', 1)
    if len(counted) >= limit:
        return {'kind': 'capacity', 'detail': f'all {limit} autonomous execution slots are reserved'}
    cap = min(limit, cfg.daemon.get('max_concurrent_writers', limit))
    if cfg.profile(task['profile']).get('exclusive', True) and sum(bool(lock) for _, lock in counted) >= cap:
        return {'kind': 'writer_capacity', 'detail': f'all {cap} autonomous writer slots are reserved'}
    return None


def preparing_limit(cfg):
    # These are short-lived setup workers, not running agents. Agents release
    # their setup worker immediately after spawn. Four control lanes are separate.
    return max(1, os.cpu_count() or 1) if enabled(cfg) else cfg.daemon.get('max_concurrent', 1)


def parse_vm_stat(text):
    page = re.search(r'page size of (\d+) bytes', text)
    counts = dict(re.findall(r'^(Pages (?:free|inactive|speculative)):\s+(\d+)\.', text, re.M))
    if not page or len(counts) != 3:
        raise ValueError('incomplete vm_stat counters')
    # Reclaimable estimate, not a guarantee that every inactive page is clean.
    return int(page[1]) * sum(int(n) for n in counts.values()) / (1024 * 1024)


def memory_pressure():
    """macOS VM pressure state, not memory_pressure -Q's free percentage.

    Query only: never invoke memory_pressure's allocation/stress modes. Unknown
    or denied telemetry must not be interpreted as a healthy machine.
    """
    if sys.platform != 'darwin':
        raise ValueError('memory pressure observation currently requires macOS')
    result = subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.memorystatus_vm_pressure_level'],
                            capture_output=True, text=True, timeout=2, check=True)
    states = {'1': 'normal', '2': 'warning', '4': 'critical'}
    try:
        return states[result.stdout.strip()]
    except KeyError:
        raise ValueError('unrecognized macOS VM pressure level') from None


def vm_counters(text):
    """Diagnostic counters only; overlapping page categories are never added."""
    page = re.search(r'page size of (\d+) bytes', text)
    counts = dict(re.findall(r'^([^:\n]+):\s+(\d+)\.', text, re.M))
    if not page:
        raise ValueError('vm_stat page size is missing')
    scale = int(page[1]) / (1024 * 1024)
    return {key: int(counts[name]) * scale for key, name in (
        ('compressor_mb', 'Pages occupied by compressor'),
        ('swapouts_mb', 'Swapouts'), ('pageouts_mb', 'Pageouts')) if name in counts}


def sample(cfg, *, pressure=False):
    """Bounded observation; memory probe failures do not hide CPU/disk readings."""
    snapshot = {}
    try:
        snapshot.update(load_5m=os.getloadavg()[1], cpus=max(1, os.cpu_count() or 1),
                        state_disk_free_mb=shutil.disk_usage(cfg.state_dir).free / (1024 * 1024))
    except OSError as error:
        snapshot.update(error=f'host resource observation unavailable: {type(error).__name__}',
                        error_retryable=False)
    try:
        if sys.platform == 'darwin':
            result = subprocess.run(['/usr/bin/vm_stat'], capture_output=True, text=True, timeout=2, check=True)
            available = parse_vm_stat(result.stdout)
            counters = vm_counters(result.stdout) if pressure else {}
        elif sys.platform.startswith('linux'):
            match = re.search(r'^MemAvailable:\s+(\d+) kB', Path('/proc/meminfo').read_text(), re.M)
            if not match:
                raise ValueError('MemAvailable is missing')
            available = int(match[1]) / 1024
            counters = {}
        else:
            raise ValueError('host memory observation is unsupported')
        snapshot['available_memory_mb'] = round(available, 1)
        snapshot.update(counters)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        snapshot.update(memory_error=f'host memory observation unavailable: {type(error).__name__}',
                        memory_retryable=isinstance(error, subprocess.TimeoutExpired))
    if pressure:
        try:
            snapshot['memory_pressure'] = memory_pressure()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            snapshot['pressure_error'] = f'memory pressure unavailable: {type(error).__name__}'
            if getattr(error, 'stderr', None):
                detail = error.stderr
                if isinstance(detail, bytes):
                    detail = detail.decode('utf-8', errors='replace')
                snapshot['pressure_error'] += ': ' + detail.strip()[:200]
            # Used by the optional observer to stop on unavailable telemetry,
            # never to refuse or retry Unity admission.
            snapshot['pressure_retryable'] = isinstance(error, subprocess.TimeoutExpired)
    return snapshot


def resource_wait(cfg, task, snapshot, preparing=0, *, check_memory=True):
    if not enabled(cfg):
        return None
    if not snapshot or snapshot.get('error'):
        return {'kind': 'resource_unknown', 'detail': (snapshot or {}).get('error', 'host resources not sampled')}
    conf = cfg.raw.get('execution', {})
    if check_memory:
        if snapshot.get('memory_error') or snapshot.get('available_memory_mb') is None:
            return {'kind': 'resource_unknown', 'detail': snapshot.get('memory_error', 'host memory not sampled'),
                    'resources': snapshot}
        reserve = conf.get('launch_memory_mb', 256)
        floor = conf.get('min_available_memory_mb', 1024)
        need = floor + reserve * (preparing + 1)
        if snapshot['available_memory_mb'] < need:
            return {'kind': 'memory', 'detail': f"{snapshot['available_memory_mb']:.0f} MiB estimated reclaimable memory; "
                    f'{need:.0f} MiB needed including headroom and launch reservations', 'resources': snapshot}
    threshold = snapshot['cpus'] * conf.get('max_load_per_cpu', 2)
    if snapshot['load_5m'] > threshold:
        return {'kind': 'cpu', 'detail': f"5-minute CPU load {snapshot['load_5m']:.2f} exceeds {threshold:.2f} "
                f"for {snapshot['cpus']} CPUs", 'resources': snapshot}
    try:
        disk = min(snapshot['state_disk_free_mb'],
                   shutil.disk_usage(cfg.workspace(task['workspace'])['path']).free / (1024 * 1024))
    except OSError:
        return {'kind': 'resource_unknown', 'detail': 'workspace free disk space unavailable'}
    disk_floor = conf.get('min_free_disk_mb', 1024)
    if disk < disk_floor:
        return {'kind': 'disk', 'detail': f'{disk:.0f} MiB free disk; {disk_floor} MiB headroom required',
                'resources': snapshot}
    return None
