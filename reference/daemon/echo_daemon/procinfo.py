"""Process start identity without executing ``ps``.

Echo tells a reused PID from the process it launched by its start time. The
original implementation shelled out to ``ps -o lstart=``. ``/bin/ps`` is a
privileged helper on macOS, and agent sandboxes (Codex's seatbelt profile in
particular) refuse to exec it: ``operation not permitted: ps``. That made native
qualification impossible even for processes the sandboxed agent started itself.

This module asks the kernel directly through libproc's ``proc_pidinfo``
(``PROC_PIDTBSDINFO``), the supported, unprivileged interface ``ps`` itself uses.
It needs no extra sandbox permission and grants none: the kernel still only
answers for processes the caller may inspect (under a sandbox, its own
descendants), which is exactly the set Echo attributes to a task. ``ps`` stays
as a fallback for platforms without libproc.

Identities are formatted exactly like ``ps -o lstart=`` (local time, day padded
with a space) so rows already recorded by the running daemon keep matching.
A missing identity always means "unknown", never "dead".

``python3 -m echo_daemon.procinfo`` prints a JSON preflight that agents and the
daemon use to route work that needs process inspection (see README, "Process
inspection preflight").
"""
from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import subprocess
import sys
import time

PROC_PIDTBSDINFO = 3
SZOMB = 5
_STATUS = {1: 'I', 2: 'R', 3: 'S', 4: 'T', 5: 'Z'}


class _BSDInfo(ctypes.Structure):
    # struct proc_bsdinfo, <sys/proc_info.h>; stable since 10.5.
    _fields_ = [
        ('pbi_flags', ctypes.c_uint32), ('pbi_status', ctypes.c_uint32),
        ('pbi_xstatus', ctypes.c_uint32), ('pbi_pid', ctypes.c_uint32),
        ('pbi_ppid', ctypes.c_uint32), ('pbi_uid', ctypes.c_uint32),
        ('pbi_gid', ctypes.c_uint32), ('pbi_ruid', ctypes.c_uint32),
        ('pbi_rgid', ctypes.c_uint32), ('pbi_svuid', ctypes.c_uint32),
        ('pbi_svgid', ctypes.c_uint32), ('rfu_1', ctypes.c_uint32),
        ('pbi_comm', ctypes.c_char * 16), ('pbi_name', ctypes.c_char * 32),
        ('pbi_nfiles', ctypes.c_uint32), ('pbi_pgid', ctypes.c_uint32),
        ('pbi_pjobc', ctypes.c_uint32), ('e_tdev', ctypes.c_uint32),
        ('e_tpgid', ctypes.c_uint32), ('pbi_nice', ctypes.c_int32),
        ('pbi_start_tvsec', ctypes.c_uint64), ('pbi_start_tvusec', ctypes.c_uint64),
    ]


class _TaskInfo(ctypes.Structure):
    # struct proc_taskinfo, PROC_PIDTASKINFO (4), <sys/proc_info.h>.
    _fields_ = [(name, ctypes.c_uint64) for name in (
        'virtual_size', 'resident_size', 'total_user', 'total_system', 'threads_user', 'threads_system')]
    _fields_ += [(name, ctypes.c_int32) for name in (
        'policy', 'faults', 'pageins', 'cow_faults', 'messages_sent', 'messages_received',
        'syscalls_mach', 'syscalls_unix', 'csw', 'threadnum', 'numrunning', 'priority')]


def resident_bytes(pid: int):
    """Current RSS for one inspectable PID; None means unknown, never zero."""
    lib = _lib()
    if lib is not None:
        info = _TaskInfo()
        size = lib.proc_pidinfo(int(pid), 4, 0, ctypes.byref(info), ctypes.sizeof(info))
        return int(info.resident_size) if size == ctypes.sizeof(info) else None
    if sys.platform.startswith('linux'):
        from pathlib import Path
        try:
            return int(Path(f'/proc/{pid}/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError, IndexError):
            return None
    return None


_libproc = None


class ProcessSnapshot(dict):
    """A partial kernel view cannot establish death by omission alone."""

    def missing_state(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return 'gone'
        except PermissionError:
            return 'unknown'
        return 'unknown'


def _lib():
    global _libproc
    if _libproc is None:
        _libproc = False
        if sys.platform == 'darwin':
            try:
                lib = ctypes.CDLL(ctypes.util.find_library('proc') or '/usr/lib/libproc.dylib', use_errno=True)
                lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
                lib.proc_pidinfo.restype = ctypes.c_int
                lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
                lib.proc_listallpids.restype = ctypes.c_int
                _libproc = lib
            except (OSError, AttributeError):
                _libproc = False
    return _libproc or None


def format_lstart(seconds: float) -> str:
    """The ``ps -o lstart=`` rendering of a start time, in local time."""
    t = time.localtime(seconds)
    return time.strftime('%a %b ', t) + f'{t.tm_mday:2d}' + time.strftime(' %H:%M:%S %Y', t)


def bsdinfo(pid: int):
    """The kernel's record for ``pid``, or None when absent or not inspectable."""
    lib = _lib()
    if lib is None or not pid or pid < 0:
        return None
    info = _BSDInfo()
    size = lib.proc_pidinfo(int(pid), PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
    if size != ctypes.sizeof(info) or info.pbi_pid != pid:
        return None
    return info


def _ps_lstart(pid: int) -> str | None:
    try:
        out = subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode:
        return None
    return out.stdout.strip() or None


def started(pid: int) -> str | None:
    """Start identity of ``pid`` in ``ps -o lstart`` form, or None when unknown."""
    info = bsdinfo(pid)
    if info is not None:
        return format_lstart(info.pbi_start_tvsec)
    if _lib() is not None:
        # libproc answered "absent, exited (zombies included) or not inspectable
        # by us". Every process Echo attributes is the same user's, so a setuid
        # ps would add nothing Echo may rely on, and inside a sandbox it is denied.
        return None
    return _ps_lstart(pid)


def snapshot():
    """``{pid: {pid,parent,group,identity,state}}`` for inspectable processes.

    Uses libproc when present (only processes the caller may inspect appear;
    unreadable ones are simply omitted), otherwise ``ps -axo``. Returns None
    when no inspection mechanism works at all, so callers keep "unknown".
    """
    lib = _lib()
    if lib is None:
        return _ps_snapshot()
    pids = []
    count = lib.proc_listallpids(None, 0)
    if count > 0:
        buf = (ctypes.c_int * (count + 64))()
        count = lib.proc_listallpids(buf, ctypes.sizeof(buf))
        pids = list(buf[:max(count, 0)])
    rows = ProcessSnapshot()
    for pid in set(pids) | {os.getpid()}:
        info = bsdinfo(pid)
        if info is not None:
            rows[pid] = dict(pid=pid, parent=info.pbi_ppid, group=info.pbi_pgid,
                             identity=' '.join(format_lstart(info.pbi_start_tvsec).split()),
                             state=_STATUS.get(info.pbi_status, '?'))
    if os.getpid() not in rows:
        # The kernel would not even describe us: inspection is unavailable,
        # which must stay "unknown" rather than an empty (all-dead) snapshot.
        return None
    return rows


def _ps_snapshot():
    try:
        result = subprocess.run(['ps', '-axo', 'pid=,ppid=,pgid=,lstart=,stat='],
                                capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    rows = ProcessSnapshot()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 9:
            continue
        try:
            pid, parent, group = map(int, fields[:3])
        except ValueError:
            continue
        rows[pid] = dict(pid=pid, parent=parent, group=group,
                         identity=' '.join(fields[3:8]), state=fields[8])
    return rows


def preflight() -> dict:
    """Can this environment establish process start identity, and how?

    Checks the caller itself and a short-lived child it starts, the only
    processes Echo ever needs to attribute. Never widens permissions.
    """
    mechanism = 'libproc' if _lib() is not None else 'ps'
    own = started(os.getpid())
    child_identity = None
    try:
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        child = None
    if child is not None:
        try:
            child_identity = started(child.pid)
        finally:
            child.kill()
            child.wait(timeout=5)
    ok = bool(own and child_identity)
    return {
        'process_identity': mechanism if ok else 'unavailable',
        'self': bool(own),
        'child': bool(child_identity),
        'sandbox_change_needed': False if ok else None,
        'detail': ('start identity of self and own child readable' if ok else
                   'neither libproc nor ps could read start identity; route to an environment '
                   'where the agent may inspect its own descendants'),
    }


if __name__ == '__main__':
    result = preflight()
    print(json.dumps(result, sort_keys=True))
    sys.exit(0 if result['process_identity'] != 'unavailable' else 3)
