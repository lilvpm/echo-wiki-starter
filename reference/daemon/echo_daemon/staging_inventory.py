"""Read-only inventory of Force workstream staging copies and the disk they really hold.

Every fresh coordinated root gets `EchoWorkstreams.private/task-ROOT/Unity`. Its Assets are
APFS clones of the main project (almost no unique blocks), but Unity regenerates Library/
inside each copy (~2.5 GiB of unshared blocks per copy on Dec 15, 2026) and nothing retires
finished copies, so free disk falls with every new root (task #582 audit).

`inventory()`/`report()` only report. `reclaim_libraries()` is the one deletion, under the
owner-approved policy of Dec 15, 2026 (task #587): only the Unity-generated `Library/` of
finished roots, and only where a workspace sets `library_cleanup = true`.

`usage()` asks APFS, not `du`: `du` counts each clone in full. For a set of paths it returns
allocated bytes, `private` bytes (blocks shared with no other file: a lower bound of what
deleting the set frees) and `est_freed` (private bytes plus the shared part of clone
families whose every member is inside the set).
"""
from __future__ import annotations

import collections
import contextlib
import ctypes
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
import uuid
import zlib
from pathlib import Path

from . import db, operations

_PRIVATESIZE, _CLONEID, _CLONE_REFCNT = 0x8, 0x100, 0x1000   # ATTR_CMNEXT_* (sys/attr.h)
_NOFOLLOW_EXTENDED = 0x1 | 0x20                                 # FSOPT_NOFOLLOW | FSOPT_ATTR_CMN_EXTENDED
GIB = 1024 ** 3


class _AttrList(ctypes.Structure):
    _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_ushort),
                ("commonattr", ctypes.c_uint32), ("volattr", ctypes.c_uint32),
                ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32)]


def _clone_reader():
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
    except OSError:
        return None
    request = _AttrList(5, 0, 0, 0, 0, 0, _PRIVATESIZE | _CLONEID | _CLONE_REFCNT)
    buf = ctypes.create_string_buffer(64)

    def read(path):
        if libc.getattrlist(os.fsencode(path), ctypes.byref(request), buf, 64, _NOFOLLOW_EXTENDED):
            return None
        _, private, clone_id, refs = struct.unpack_from("<IqQI", buf.raw)
        return private, clone_id, refs
    return read


def _files(top: Path):
    if top.is_symlink():
        return
    if top.is_file():
        yield top, top.lstat()
        return
    for dirpath, _, names in os.walk(top):
        for name in names:
            p = Path(dirpath, name)
            try:
                st = p.lstat()
            except OSError:
                continue
            if not p.is_symlink():
                yield p, st


def usage(paths) -> dict | None:
    """APFS bytes for deleting all of `paths` together; None where APFS can't be asked."""
    read = _clone_reader()
    if read is None:
        return None
    alloc = private = files = errors = 0
    families = collections.defaultdict(lambda: [0, 0, 0])   # clone id -> members seen, shared bytes, refs
    for top in paths:
        for p, st in _files(Path(top)):
            files += 1
            size = st.st_blocks * 512
            alloc += size
            got = read(p)
            if got is None:
                errors += 1
                continue
            own, clone_id, refs = got
            private += own
            if refs > 1:
                fam = families[clone_id]
                fam[0] += 1
                fam[1] = max(fam[1], size - own)
                fam[2] = refs
    inside = sum(shared for seen, shared, refs in families.values() if seen >= refs)
    return {"alloc": alloc, "private": private, "est_freed": private + inside,
            "files": files, "errors": errors}


ACTIVE = "active"            # some step is queued/running: never touch
WAITING = "waiting_owner"    # newest step stopped for the owner or failed: may be continued
FINISHED = "finished"        # newest step done or cancelled

RECLAIM_PREFIX = ".echo-reclaim-library-"
OP_KIND = "staging_library_reclaim"
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


class Unsafe(Exception):
    """The filesystem is not exactly what was checked (or can't be checked): keep everything."""


def _ident(st):
    return [st.st_dev, st.st_ino, getattr(st, "st_birthtime_ns", None)]


def _pool_parts(cfg, saved):
    """(checkout, relative parts of task-ROOT) for an exact private-pool contract, else (None, why).

    Enforced here, at the deletion boundary, whatever launch validation or doctor said: the
    workspace's staging_root must pass the dedicated relative *.private rule (Config.check),
    and the saved contract must be exactly <staging_root>/task-ROOT/Unity."""
    from .config import staging_root_problems
    ws = cfg.workspace(saved["workspace"])
    if saved["mode"] != "coordinated" or not ws.get("staging_root"):
        return None, "legacy contract"
    if staging_root_problems(ws):
        return None, "invalid staging_root"
    parts = (*Path(ws["staging_root"]).parts, f"task-{saved['root_task']}")
    if Path(saved["staging"]).parts != (*parts, "Unity"):
        return None, "retained or retargeted contract"
    base = ws["path"].resolve()
    if (base.joinpath(*parts, "Unity")).resolve() != base.joinpath(*parts, "Unity"):
        return None, "symlinked stage"
    return (base, parts), None


def _location(base, parts):
    """Stable ownership across changes to workspace configuration and directory replacement."""
    parent = base.joinpath(*parts)
    return dict(folder=str(parent), checkout=_ident(base.stat()), parent=_ident(parent.lstat()),
                project=_ident((parent / "Unity").lstat()))


def enroll(cfg, conn, saved):
    """Only a fresh, exclusively created task folder can opt into automatic cleanup.
    Failure to establish ownership leaves a normal, manually retained contract."""
    where, why = _pool_parts(cfg, saved)
    if why:
        return
    base, parts = where
    try:
        base.joinpath(*parts[:-1]).mkdir(parents=True, exist_ok=True)
        with contextlib.ExitStack() as stack:
            pool = _open_nofollow(base, parts[:-1])
            stack.callback(os.close, pool)
            os.mkdir(parts[-1], dir_fd=pool)
            parent = os.open(parts[-1], _DIR, dir_fd=pool)
            stack.callback(os.close, parent)
            os.mkdir("Unity", dir_fd=parent)
            stage = os.open("Unity", _DIR, dir_fd=parent)
            stack.callback(os.close, stage)
            location = _location(base, parts)
            if (_ident(os.fstat(parent)) != location["parent"] or _ident(os.fstat(stage)) != location["project"]
                    or os.listdir(stage)):
                return
    except OSError:
        return
    db.event(conn, saved["root_task"], "private_stage_reserved", location)


def _reserved(conn, saved, where):
    row = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='private_stage_reserved' "
                       "ORDER BY id DESC LIMIT 1", (saved["root_task"],)).fetchone()
    try:
        location = json.loads(row[0]) if row else None
        return location if location and location == _location(*where) else None
    except (OSError, ValueError, TypeError):
        return None


class Ambiguous(Unsafe):
    """A recorded move or target no longer matches its identity: keep it for the owner."""


def _copy_key(staging: str):
    """The physical copy a contract points at: device and inode (aliases, symlinks and case
    variants on case-insensitive APFS all map to one key). None when it can't be identified."""
    try:
        st = os.stat(staging)
    except FileNotFoundError:
        return ("missing", os.path.realpath(staging).casefold())
    except OSError:
        return None
    return ("inode", *_ident(st))


# Unity 6000.3 staging outputs. Keep unknown entries (including editor recovery
# files and manually saved evidence) for inspection instead of guessing.
_CACHE_NAMES = frozenset("""
APIUpdater AnnotationManager ArtifactDB ArtifactDB-lock Artifacts Bee BuildInstructions
BuildPlayer.prefs BuildPlayerData BuildProfileContext.asset BuildProfiles BuildSettings.asset
BurstCache EditorOnlyScriptingSettings.json EditorOnlyVirtualTextureState.json
EditorUserBuildSettings.asset InputSystem InspectorExpandedItems.asset
LastSceneManagerSetup.txt MonoManager.asset PackageCache PackageManager PlayerDataCache
PreviousActionData.bin PreviousActionStack.bin SceneVisibilityState.asset ScriptAssemblies
ScriptMapper ShaderCache ShaderCache.db SourceAssetDB SourceAssetDB-lock SplashScreenCache
SpriteAtlasDatabase.asset StreamedContent Style.catalog TempArtifacts UndoData.bin UndoStack.bin
ilpp.pid
""".split())


_CACHE_DIRS = frozenset("""
APIUpdater Artifacts Bee BuildInstructions BuildPlayerData BuildProfiles BurstCache InputSystem
PackageCache PackageManager PlayerDataCache ScriptAssemblies ShaderCache SplashScreenCache
StreamedContent TempArtifacts
""".split())


def _cache_entries(fd, *, top=True):
    entries = {}
    dev = os.fstat(fd).st_dev
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        directory = stat.S_ISDIR(st.st_mode)
        key = name.casefold()
        if (key.startswith("integration-") or key.endswith(".buildreport")
                or key in {"editorinstance.json", "unitylockfile", "__backupscenes"}):
            raise Ambiguous("evidence or editor state inside cache")
        if (st.st_dev != dev or (top and (name not in _CACHE_NAMES or directory != (name in _CACHE_DIRS)))
                or not (directory or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1))):
            raise Ambiguous("unrecognized entry in Library")
        entries[name] = _ident(st)
    return entries


def _manifest(fd, *, top=True, guard=None, path=None):
    """Record every relative name, its identity and file metadata before detachment.
    Directory timestamps change during partial removal, so only files bind them."""
    result = {}
    if guard is not None:
        guard.observe(path, guard.stamp(os.fstat(fd)))
    for name, identity in _cache_entries(fd, top=top).items():
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if _ident(st) != identity:
            raise Ambiguous("entry changed during inventory")
        if stat.S_ISDIR(st.st_mode):
            child = os.open(name, _DIR, dir_fd=fd)
            try:
                if _ident(os.fstat(child)) != identity:
                    raise Ambiguous("directory changed during inventory")
                result[name] = [identity, _manifest(child, top=False, guard=guard,
                                                    path=os.path.join(path, name) if path else None)]
            finally:
                os.close(child)
        else:
            result[name] = [identity, [st.st_size, st.st_mtime_ns, st.st_ctime_ns]]
    return result


def _stage_manifest(stage_fd, identity, *, guard=None, path=None):
    fd = os.open("Library", _DIR, dir_fd=stage_fd)
    try:
        if _ident(os.fstat(fd)) != identity:
            raise Ambiguous("Library changed before inventory")
        return _manifest(fd, guard=guard, path=path)
    finally:
        os.close(fd)


def _verify_remaining(current, expected):
    """Missing entries can reflect a partial removal. Additions and replacements cannot."""
    for name, (identity, value) in current.items():
        if name not in expected or expected[name][0] != identity:
            raise Ambiguous("cache entry added or replaced")
        original = expected[name][1]
        if isinstance(value, dict) and isinstance(original, dict):
            _verify_remaining(value, original)
        elif value != original:
            raise Ambiguous("cache file changed")


class _Editors(set):
    def __init__(self):
        super().__init__()
        self.paths = set()


def _mac_arguments(data):
    """KERN_PROCARGS2 has argc, executable path, padding, then NUL-delimited
    arguments. Stop at argc. Never search environment strings for options."""
    if len(data) < 5:
        raise ValueError("missing argument count")
    count, = struct.unpack_from("=i", data)
    if not 1 <= count <= len(data):
        raise ValueError("invalid argument count")
    pos = data.index(b"\0", 4)
    while pos < len(data) and data[pos] == 0:
        pos += 1
    args = []
    for _ in range(count):
        end = data.index(b"\0", pos)
        args.append(os.fsdecode(data[pos:end]))
        pos = end + 1
    return args


def _editor_argv(pid):
    if sys.platform == "darwin":
        # sys/sysctl.h: CTL_KERN, KERN_PROCARGS2. Read only Unity processes.
        mib = (ctypes.c_int * 3)(1, 49, pid)
        size = ctypes.c_size_t(os.sysconf("SC_ARG_MAX"))
        buf = ctypes.create_string_buffer(size.value)
        if ctypes.CDLL(None, use_errno=True).sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
            raise OSError(ctypes.get_errno(), "editor arguments unavailable")
        return _mac_arguments(buf[:size.value])
    data = Path(f"/proc/{pid}/cmdline").read_bytes()
    if not data.endswith(b"\0"):
        raise ValueError("missing editor arguments")
    return [os.fsdecode(arg) for arg in data[:-1].split(b"\0")]


def _project_argument(args):
    if not args or os.path.basename(args[0]) != "Unity":
        return None
    paths = []
    for i, arg in enumerate(args):
        flag, sep, value = arg.partition("=")
        if flag.casefold() == "-projectpath":
            paths.append(value if sep else (args[i+1] if i+1 < len(args) else ""))
    return paths[0] if len(paths) == 1 and os.path.isabs(paths[0]) else None


def _unity_projects():
    """Only retain project locations and identities. An unknown editor blocks cleanup."""
    try:
        raw = subprocess.check_output(['/bin/ps', '-Aww', '-o', 'pid=,ucomm='],
                                      stderr=subprocess.DEVNULL, timeout=3)
        if not raw.strip():
            return None
        projects = _Editors()
        for line in os.fsdecode(raw).splitlines():
            fields = line.split(None, 1)
            if len(fields) != 2 or not fields[0].isdigit():
                return None
            if fields[1].strip() != "Unity":
                continue
            path = _project_argument(_editor_argv(int(fields[0])))
            if not path:
                return None
            projects.paths.add(Path(path))
            projects.add(tuple(_ident(os.stat(path))))
            # An editor outside the task pool can still share a Library via a link.
            try:
                projects.add(tuple(_ident(os.stat(os.path.join(path, "Library")))))
            except FileNotFoundError:
                # Detaching an aliased Library makes the link dangling while
                # an editor can still hold the moved directory open.
                if os.path.islink(os.path.join(path, "Library")):
                    return None
        return projects
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _editor_reason(stage_fd, projects):
    if projects is None:
        return "Unity process inspection unavailable"
    if tuple(_ident(os.fstat(stage_fd))) in projects:
        return "active Unity project"
    if _locked_at(stage_fd):
        return "Unity editor lock"
    return None


def _move(src, dst, source, destination):
    """Atomic no-replace, including when a new *empty* Library wins the race."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin':
        rename, flag = libc.renameatx_np, 4  # RENAME_EXCL
    elif sys.platform.startswith('linux'):
        rename, flag = libc.renameat2, 1    # RENAME_NOREPLACE
    else:
        raise Unsafe("exclusive rename unavailable")
    if rename(source, os.fsencode(src), destination, os.fsencode(dst), flag):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _fs_reason(where, projects, deep):
    """The sweep's own no-follow filesystem check, for the report: None or why it would refuse."""
    try:
        root_fd, stage_fd, identity, _ = _verified_stage(where)
    except Unsafe as error:
        return str(error)
    except OSError as error:
        return f"stage unreadable or redirected: {error.strerror or error}"
    try:
        reason = _editor_reason(stage_fd, projects)
        if not reason and deep:
            _stage_manifest(stage_fd, identity)
        return reason
    except (Unsafe, OSError) as error:
        return str(error)
    finally:
        os.close(stage_fd)
        os.close(root_fd)


def _row(cfg, conn, saved) -> dict:
    base = cfg.workspace(saved["workspace"])["path"]
    stage = base / saved["staging"]
    root_dir = stage.parent if saved["mode"] == "coordinated" else stage
    tree = db.workstream(conn, saved["root_task"])
    newest = tree[-1] if tree else None
    if any(t["status"] not in db.TERMINAL or t["pid"] for t in tree):
        state = ACTIVE
    elif (newest is not None and newest["status"] in ("done", "cancelled")
          and not any(t["hold"] for t in tree)):
        state = FINISHED
    else:
        state = WAITING
    root = saved["root_task"]
    claims = conn.execute("SELECT COUNT(*) FROM claims WHERE root_task=? AND released_at IS NULL",
                          (root,)).fetchone()[0]
    leases = [r[0] for r in conn.execute(
        "SELECT resource FROM resource_leases WHERE root_task=? AND released_at IS NULL", (root,))]
    integrations = collections.Counter(r[0] for r in conn.execute(
        "SELECT state FROM asset_integrations WHERE root_task=?", (root,)))
    library = stage / "Library"
    has_library = library.is_dir() and not library.is_symlink()
    return {
        "root": root, "workspace": saved["workspace"], "mode": saved["mode"], "staging": str(stage),
        "folder": str(root_dir), "exists": stage.is_dir(), "state": state,
        "newest_task": newest["id"] if newest else root,
        "steps": [f"{t['id']}:{t['status']}" for t in tree],
        "holds": [t["hold"] for t in tree if t["hold"]],
        "open_claims": claims, "open_leases": leases, "integrations": dict(integrations),
        "library": str(library) if has_library else None,
        "_reservation": None,
        "_saved": dict(saved),
    }


def checkout_identity(cfg, saved):
    base = cfg.workspace(saved["workspace"])["path"].resolve()
    return dict(path=str(base), checkout=_ident(base.stat()), staging=saved["staging"])


def record_location(cfg, conn, saved, *, created=False):
    """Location evidence never enrolls a copy for deletion. Capture a late
    Unity directory at lease admission without replacing an earlier identity."""
    root = saved["root_task"]
    if created:
        db.event(conn, root, 'staging_checkout', checkout_identity(cfg, saved))
    if conn.execute("SELECT 1 FROM resource_leases WHERE root_task=? AND resource='unity_batch' "
                    "AND released_at IS NULL", (root,)).fetchone():
        return  # a location observed during a lease cannot describe its original project
    if conn.execute("SELECT 1 FROM events WHERE task_id=? AND kind='staging_project'", (root,)).fetchone():
        return
    key = _copy_key(cfg.workspace(saved["workspace"])["path"] / saved["staging"])
    if key and key[0] == "inode":
        db.event(conn, root, 'staging_project', list(key))


def _busy_location_known(cfg, conn, r):
    saved = r["_saved"]
    checkout = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='staging_checkout' "
                            "ORDER BY id DESC LIMIT 1", (r["root"],)).fetchone()
    try:
        if checkout:
            if json.loads(checkout[0]) != checkout_identity(cfg, saved):
                return False
        elif r["state"] == ACTIVE or r["open_leases"]:
            return False  # a pre-upgrade running writer has no verified original checkout
        project = conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='staging_project' "
                               "ORDER BY id LIMIT 1", (r["root"],)).fetchone()
        if project:
            if tuple(json.loads(project[0])) != _copy_key(r["staging"]):
                return False
        elif r["state"] == ACTIVE or r["open_leases"]:
            return False
        if conn.execute("SELECT 1 FROM events WHERE task_id=? AND kind='private_stage_reserved'",
                        (r["root"],)).fetchone():
            where, _ = _pool_parts(cfg, saved)
            return bool(where and _reserved(conn, saved, where))
        return True
    except (OSError, ValueError):
        return False


class _TreeGuard:
    """Directory names can change after a recursive visitor has passed.
    Retain directory identities and mutation timestamps, including absences.
    Recheck them outside SQLite write transactions before trusting a scan."""
    def __init__(self, moving=None):
        self.moving = moving
        self.stamps = {}
        self.coverage = None
        self.changed = False

    def observe(self, path, stamp):
        # The same path may be listed by an editor, a workspace and multiple
        # contracts. A later visit must never overwrite the first observation.
        if self.stamps.setdefault(path, stamp) != stamp:
            self.changed = True

    def covers(self, projects, editors):
        if editors is None:
            return False
        current = (frozenset(editors), frozenset(getattr(editors, "paths", ())),
                   frozenset((root, str(path), _copy_key(path)) for root, path in projects))
        if self.coverage is None:
            self.coverage = current
        if current != self.coverage:
            self.changed = True
        return not self.changed

    @staticmethod
    def stamp(st):
        return (*_ident(st), st.st_mtime_ns, st.st_ctime_ns)

    def stable(self):
        if self.changed:
            return False
        try:
            for path, expected in self.stamps.items():
                try:
                    now = self.stamp(os.lstat(path))
                except FileNotFoundError:
                    now = None
                if now != expected:
                    return False
        except OSError:
            return False
        return True


def _plain_tree(fd, path, guard):
    """A redirect anywhere below another project's Library can share a
    subtree of the cache. Inspect names only, never follow links. This
    runs outside the writer lock, before detach and again before removal."""
    before = os.fstat(fd)
    device = before.st_dev
    guard.observe(path, guard.stamp(before))
    with os.scandir(fd) as entries:
        for item in entries:
            if item.is_symlink():
                return False
            if item.is_dir(follow_symlinks=False):
                child = os.open(item.name, _DIR, dir_fd=fd)
                try:
                    if os.fstat(child).st_dev != device or not _plain_tree(child, os.path.join(path, item.name), guard):
                        return False
                finally:
                    os.close(child)
    return True


def _library_owners(cfg, conn, *, guard=None, editors=(), scan=False):
    """Account for canonical, configured legacy and persisted project paths.
    A Library redirect can turn into a dangling link or point to a new inode
    across rename. Never use that change as proof the old cache is private.
    """
    paths = set(getattr(editors, "paths", ()))
    for name in cfg.raw.get("workspaces", {}):
        ws = cfg.workspace(name)
        paths.add(ws["path"])
        paths.update(ws["path"] / folder for folder in ws["staging"].values() if folder)
    projects = [(None, path) for path in paths]
    for root, workspace, staging in conn.execute("SELECT root_task,workspace,staging FROM writer_workstreams"):
        if workspace in cfg.raw["workspaces"]:
            projects.append((root, cfg.workspace(workspace)["path"] / staging))
    if guard and not guard.covers(projects, editors):
        return None
    owners = collections.defaultdict(set)
    inspected = set()
    for root, project in projects:
        path = str(project / "Library")
        watch = scan and (root is None or root != guard.moving)
        try:
            owners[("inode", *_ident(project.stat()))].add(root)
            st = os.lstat(path)
        except FileNotFoundError:
            if watch:
                guard.observe(path, None)
            continue
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
        key = ("inode", *_ident(st))
        if watch:
            guard.observe(path, guard.stamp(st))
        if watch and key not in inspected:
            try:
                fd = os.open(project / "Library", _DIR)
                try:
                    if _ident(os.fstat(fd)) != _ident(st) or not _plain_tree(fd, path, guard):
                        return None
                finally:
                    os.close(fd)
            except OSError:
                return None
            inspected.add(key)
        owners[key].add(root)
    return owners


def _decide(cfg, conn, rows, deep, missing_busy, detached, guard):
    """Flags from every contract that shares a physical copy (legacy roots can share one)."""
    copies = collections.defaultdict(list)
    for r in rows:
        key = _copy_key(r["staging"])
        r["_unidentified"] = key is None
        copies[key if key is not None else ("unidentified", r["root"])].append(r)
    # An unreadable alias could point at any candidate, even across workspace names.
    unknown = missing_busy or any(r["_unidentified"] and (
        r["state"] != FINISHED or r["open_leases"] or r["open_claims"] or r["_open_op"]
        or r["integrations"].get("prepared")
        or cfg.workspace(r["workspace"]).get("library_cleanup") is not True) for r in rows)
    projects = _unity_projects() if rows else set()
    libraries = _library_owners(cfg, conn, editors=projects, guard=guard)
    if libraries is None:
        unknown = True
        libraries = collections.defaultdict(set)
    # A changed checkout must not make a busy reservation disappear. Legacy
    # contracts without a reservation still contribute their configured paths.
    for r in rows:
        if (r["state"] == FINISHED and not r["open_leases"] and not r["open_claims"]
                and not r["_open_op"] and not r["integrations"].get("prepared")):
            continue
        if not _busy_location_known(cfg, conn, r):
            unknown = True
    for key, group in copies.items():
        # An unidentifiable copy fails closed: treat it as busy.
        busy = unknown or (any(g["state"] == ACTIVE or g["open_leases"] or g["_unidentified"] for g in group)
                or (key[0] == "inode" and (projects is None or key[1:] in projects)))
        pending = busy or any(g["state"] != FINISHED or g["open_claims"] or g["integrations"].get("prepared")
                              for g in group)
        for r in group:
            if len(group) > 1:
                r["shared_with"] = [g["root"] for g in group if g is not r]
            # Library is Unity's regenerable import cache: removable when no step on this copy
            # runs and no Unity lease is open (a continuation re-imports it).
            r["library_reclaimable"] = bool(r["library"]) and not busy
            # The whole copy (keeping integration backups) only when every contract on it is
            # finished and nothing is pending: claims released, no lease, no prepared copy-back.
            r["retire_candidate"] = r["exists"] and not pending
            # Exactly what the owner-approved sweep (Dec 15, 2026, task #587) would remove now.
            where, why = None, None
            if cfg.workspace(r["workspace"]).get("library_cleanup") is not True:
                why = "cleanup disabled"
            else:
                where, why = _pool_parts(cfg, r["_saved"])
            if not why:
                r["_reservation"] = _reserved(conn, r["_saved"], where)
                if not r["_reservation"]:
                    why = "unverified or retained staging copy"
            if not why:
                identity = (("inode", *detached[r["root"]]) if r["root"] in detached
                            else _copy_key(os.path.join(r["staging"], "Library")))
                if identity is None:
                    why = "Library identity unavailable"
                elif (libraries[identity] - (set() if r["root"] in detached else {r["root"]})
                      or (projects and identity[1:] in projects)):
                    why = "shared or active Library"
                    r["library_reclaimable"] = r["retire_candidate"] = False
            if not why and (unknown or r["_unidentified"]):
                why = "copy identity unavailable"
            if not why and len(group) > 1 and any(
                    cfg.workspace(g["workspace"]).get("library_cleanup") is not True for g in group):
                why = "cleanup disabled on a shared copy"
            r["_cleanup_enabled"] = not why
            if not why and r["_open_op"]:
                why = "earlier cleanup operation still open"
            if not why and projects is None:
                why = "Unity process inspection unavailable"
            if not why and key[0] == "inode" and key[1:] in projects:
                why = "active Unity project"
            if not why and pending:
                why = "not finished or still pending" + (" on a shared copy" if len(group) > 1 else "")
            if not why:
                why = _fs_reason(where, projects, deep)
                if why:
                    r["library_reclaimable"] = r["retire_candidate"] = False
            r["auto_reclaim"] = why is None
            r["auto_reclaim_blocked"] = why
    return rows


def inventory(cfg, conn, ignore_op=None, *, deep=True, guard=None) -> list[dict]:
    """One row per persisted Force staging contract, with the evidence a retirement needs."""
    rows, missing_busy = [], False
    # Take the potentially slow recursive pass before reading task states,
    # leases and editor locks. Recheck the cheap root identities afterwards.
    initial = deep or (guard is not None and guard.coverage is None)
    if initial and conn.execute(
            "SELECT 1 FROM events WHERE kind='private_stage_reserved' LIMIT 1").fetchone():
        guard = guard or _TreeGuard()
        editors = _unity_projects()
        missing_busy = editors is None or _library_owners(
            cfg, conn, guard=guard, editors=editors, scan=True) is None
    for saved in conn.execute("SELECT * FROM writer_workstreams ORDER BY root_task").fetchall():
        if saved["workspace"] in cfg.raw.get("workspaces", {}):
            rows.append(_row(cfg, conn, saved))
        else:
            # The workspace path is unavailable. Keep its tasks and resources
            # in the safety decision without inventing a filesystem location.
            root = saved["root_task"]
            tree = db.workstream(conn, root)
            if (not tree or tree[-1]["status"] not in ("done", "cancelled")
                    or any(t["status"] not in db.TERMINAL or t["pid"] or t["hold"] for t in tree)
                    or conn.execute("SELECT 1 FROM resource_leases WHERE root_task=? AND released_at IS NULL", (root,)).fetchone()
                    or conn.execute("SELECT 1 FROM claims WHERE root_task=? AND released_at IS NULL", (root,)).fetchone()
                    or conn.execute("SELECT 1 FROM asset_integrations WHERE root_task=? AND state IN "
                                    "('prepared','applying','needs_reconciliation')", (root,)).fetchone()):
                missing_busy = True
    # A root with an open (interrupted or ambiguous) cleanup operation gets no new one: recovery
    # or the owner closes it first.
    open_ops = {}
    for op, detail in conn.execute(
            "SELECT id, detail FROM operations WHERE kind=? AND state IN ('running','unresolved')", (OP_KIND,)):
        if op != ignore_op:
            record = json.loads(detail)
            open_ops[record.get("root")] = record.get("library_ident") or []
    if open_ops.keys() - {r["root"] for r in rows}:
        missing_busy = True
    for r in rows:
        r["_open_op"] = r["root"] in open_ops
    result = _decide(cfg, conn, rows, deep, missing_busy, open_ops, guard)
    if initial and guard is not None and not guard.stable():
        for r in result:
            r["auto_reclaim"] = r["retire_candidate"] = r["library_reclaimable"] = False
            r["auto_reclaim_blocked"] = "protected Library changed during inspection"
    return result


def _open_nofollow(base: Path, parts) -> int:
    """A directory fd for base/parts, refusing any symlink component (ELOOP/ENOTDIR -> OSError)."""
    fd = os.open(base, _DIR)
    try:
        for part in parts:
            nxt = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _lstat_at(name, fd):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _locked_at(stage_fd) -> bool:
    temp = _lstat_at("Temp", stage_fd)
    if temp is None:
        return False
    if not stat.S_ISDIR(temp.st_mode):
        raise Unsafe("stage Temp is not a plain directory")
    fd = os.open("Temp", _DIR, dir_fd=stage_fd)
    try:
        return any(_lstat_at(n, fd) is not None for n in ("UnityLockfile", "__Backupscenes"))
    finally:
        os.close(fd)


def _verified_stage(where):
    """(task-ROOT fd, Unity fd, Library identity, entry identities) after checking, with no-follow operations, that
    the exact private stage is still the directory at its path, unlocked, with a plain Library."""
    base, parts = where
    root_fd = _open_nofollow(base, parts)
    try:
        stage_fd = os.open("Unity", _DIR, dir_fd=root_fd)
    except BaseException:
        os.close(root_fd)
        raise
    try:
        if _ident(os.fstat(stage_fd)) != _ident(os.lstat(base.joinpath(*parts, "Unity"))):
            raise Unsafe("stage moved while it was checked")
        if _locked_at(stage_fd):
            raise Unsafe("Unity editor lock")
        lib = _lstat_at("Library", stage_fd)
        if lib is None or not stat.S_ISDIR(lib.st_mode):
            raise Unsafe("Library missing or not a plain directory")
        cache_fd = os.open("Library", _DIR, dir_fd=stage_fd)
        try:
            if lib.st_dev != os.fstat(stage_fd).st_dev or _ident(os.fstat(cache_fd)) != _ident(lib):
                raise Unsafe("Library identity changed or mounted")
            marker = _lstat_at("ArtifactDB", cache_fd)
            if not marker or not stat.S_ISREG(marker.st_mode):
                raise Unsafe("Unity cache marker missing")
            entries = _cache_entries(cache_fd)
            if entries.get("ArtifactDB") != _ident(marker):
                raise Unsafe("Unity cache marker changed")
        finally:
            os.close(cache_fd)
        return root_fd, stage_fd, _ident(lib), entries
    except BaseException:
        os.close(stage_fd)
        os.close(root_fd)
        raise


def _set_op(conn, op, state, detail):
    conn.execute("UPDATE operations SET state=?, updated_at=?, detail=? WHERE id=?",
                 (state, time.time(), json.dumps(detail), op))
    if state == "done":
        conn.execute("DELETE FROM staging_manifests WHERE operation=?", (op,))


def _empty_dir(fd, expected):
    """Remove everything inside the directory open at fd, never following a symlink: each
    subdirectory is opened relative to its verified parent with O_NOFOLLOW."""
    with os.scandir(fd) as entries:
        names = [(e.name, e.stat(follow_symlinks=False)) for e in entries]
    if any(n not in expected or expected[n][0] != _ident(st) for n, st in names):
        raise Ambiguous("cache entries changed after recording")
    dev = os.fstat(fd).st_dev
    for name, before in names:
        if before.st_dev != dev or name.casefold().startswith("integration-"):
            raise Ambiguous("mount or backup inside cache")
        if stat.S_ISDIR(before.st_mode):
            child = os.open(name, _DIR, dir_fd=fd)
            try:
                if _ident(os.fstat(child)) != _ident(before):
                    raise Ambiguous("nested directory changed")
                _empty_dir(child, expected[name][1])
            finally:
                os.close(child)
            if _ident(os.stat(name, dir_fd=fd, follow_symlinks=False)) != _ident(before):
                raise Ambiguous("nested directory moved")
            os.rmdir(name, dir_fd=fd)
        else:
            now = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(now.st_mode) or now.st_nlink != 1 or _ident(now) != _ident(before)
                    or [now.st_size, now.st_mtime_ns, now.st_ctime_ns] != expected[name][1]):
                raise Ambiguous("unexpected file or link in cache")
            os.unlink(name, dir_fd=fd)


def _check_record(saved, detail):
    if (not saved or detail.get("workspace") != saved["workspace"]
            or detail.get("root") != saved["root_task"]
            or detail.get("policy") != "library_cleanup"
            or detail.get("phase") not in ("recorded", "renamed")
            or not re.fullmatch(re.escape(RECLAIM_PREFIX) + "[0-9a-f]{32}", detail.get("target", ""))
            or not detail.get("entries", {}).get("ArtifactDB")
            or not set(detail["entries"]).issubset(_CACHE_NAMES)):
        raise Ambiguous("invalid or unverified cleanup record")


def _detached_ready(cfg, conn, detail, root_fd):
    """Recheck the detached copy after measurement, including on restart.
    Later continuations always use Unity/Library, never the detached name."""
    saved = conn.execute("SELECT * FROM writer_workstreams WHERE root_task=?", (detail["root"],)).fetchone()
    _check_record(saved, detail)
    where, why = _pool_parts(cfg, saved)
    if why or str(where[0].joinpath(*where[1])) != detail["folder"]:
        raise Ambiguous("private pool changed")
    with contextlib.ExitStack() as stack:
        parent = _open_nofollow(*where)
        stack.callback(os.close, parent)
        stage = os.open("Unity", _DIR, dir_fd=parent)
        stack.callback(os.close, stage)
        if (_ident(os.fstat(parent)) != detail["parent_ident"]
                or _ident(os.fstat(root_fd)) != detail["parent_ident"]
                or _ident(os.fstat(stage)) != detail["stage_ident"]):
            raise Ambiguous("workspace identity changed")
        if cfg.workspace(saved["workspace"]).get("library_cleanup") is not True:
            return False
        editors = _unity_projects()
        if _editor_reason(stage, editors):
            return False
        # No recursive work under a database write lock. The isolation boundary
        # is the committed rename. New Unity work gets a different directory.
        guard = _TreeGuard()
        row = next((r for r in inventory(cfg, conn, deep=False, guard=guard) if r["root"] == detail["root"]), None)
        return bool(row and row["retire_candidate"] and row["_cleanup_enabled"] and row["_open_op"]
                    and _library_owners(cfg, conn, guard=guard, editors=editors) is not None
                    and _library_owners(cfg, conn, guard=guard, editors=_unity_projects()) is not None
                    and not _locked_at(stage) and guard.stable())


def _remove_renamed(cfg, conn, op, detail, root_fd, outcome):
    """Delete the recorded folder only if it is still the very directory Echo renamed. The
    measurement comes first; deletion then walks a no-follow fd verified against the recorded
    device/inode, so a replacement made during measurement is never selected. The final rmdir
    re-checks the name's identity and can only ever remove an empty directory."""
    measured = usage([Path(detail["folder"]) / detail["target"]])
    try:
        fd = os.open(detail["target"], _DIR, dir_fd=root_fd)
    except FileNotFoundError:
        raise Ambiguous("renamed Library is missing") from None
    except OSError as error:
        raise Ambiguous(f"renamed Library is not a plain directory: {error.strerror}") from None
    try:
        if _ident(os.fstat(fd)) != detail["library_ident"]:
            raise Ambiguous("renamed Library was replaced by another directory")
        receipt = conn.execute("SELECT inventory FROM staging_manifests WHERE operation=?", (op,)).fetchone()
        if not receipt or detail["phase"] != "renamed":
            raise Ambiguous("no committed, verified detachment")
        expected = json.loads(zlib.decompress(receipt[0]))
        _verify_remaining(_manifest(fd), expected)
        if not _detached_ready(cfg, conn, detail, root_fd):
            return dict(detail, outcome="deferred")
        if _ident(os.stat(detail["target"], dir_fd=root_fd, follow_symlinks=False)) != detail["library_ident"]:
            raise Ambiguous("detached cache moved")
        _empty_dir(fd, expected)
    finally:
        os.close(fd)
    found = _lstat_at(detail["target"], root_fd)
    if found is None or _ident(found) != detail["library_ident"]:
        raise Ambiguous("renamed Library was replaced before its final removal")
    os.rmdir(detail["target"], dir_fd=root_fd)
    done = dict(detail, phase="removed", outcome=outcome, freed_bytes=measured and measured["est_freed"])
    _complete(conn, op, done)
    return done


def _complete(conn, op, done):
    """A lost event must also roll back the completion, leaving a recoverable operation."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        _set_op(conn, op, "done", done)
        db.event(conn, done["task"], "staging_library_reclaimed", done)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _keep_ambiguous(conn, op, detail, error):
    kept = dict(detail, phase="ambiguous", reason=str(error)[:300])
    _set_op(conn, op, "unresolved", kept)
    db.event(conn, detail["task"], "staging_library_reclaim_ambiguous", kept)
    return dict(kept, outcome="ambiguous")


def _verify_restored(conn, op, detail, root_fd):
    """The original intent bars admission until this check finishes. The same
    full inventory must survive both rollback and a lost rollback commit."""
    receipt = conn.execute("SELECT inventory FROM staging_manifests WHERE operation=?", (op,)).fetchone()
    if not receipt or _ident(os.fstat(root_fd)) != detail["parent_ident"]:
        raise Ambiguous("restoration evidence unavailable")
    stage = os.open("Unity", _DIR, dir_fd=root_fd)
    try:
        guard = _TreeGuard()
        restored = _stage_manifest(stage, detail["library_ident"], guard=guard, path=detail["library"])
        if (_ident(os.fstat(stage)) != detail["stage_ident"]
                or restored != json.loads(zlib.decompress(receipt[0]))
                or _ident(os.stat("Library", dir_fd=stage, follow_symlinks=False)) != detail["library_ident"]
                or _lstat_at(detail["target"], root_fd) is not None or not guard.stable()):
            raise Ambiguous("restored cache changed, inspect before reuse")
    finally:
        os.close(stage)


def _recover(cfg, conn, saved_by_root):
    """Finish or close operations an interrupted sweep left behind, by recorded identity only.
    Directories Echo did not record (any name) are never touched."""
    results = []
    for op in conn.execute("SELECT * FROM operations WHERE kind=? AND state IN ('running','unresolved') "
                           "ORDER BY started_at", (OP_KIND,)).fetchall():
        detail = json.loads(op["detail"])
        if detail.get("phase") == "ambiguous":
            continue            # kept for the owner: never deleted automatically
        saved = saved_by_root.get(detail.get("root"))
        workspace = detail.get("workspace") or (saved["workspace"] if saved else None)
        if workspace not in cfg.raw.get("workspaces", {}) or \
                cfg.workspace(workspace).get("library_cleanup") is not True:
            continue            # that workspace's switch is off: retain the operation and target
        try:
            _check_record(saved, detail)
            where, why = _pool_parts(cfg, saved)
            if where is None or str(where[0].joinpath(*where[1])) != detail.get("folder"):
                raise Unsafe(f"recorded folder no longer matches the private pool ({why})")
            root_fd = _open_nofollow(*where)
            try:
                if _lstat_at(detail["target"], root_fd) is not None:
                    # A rollback (including a failed ambiguity event) may leave only the
                    # pre-move record. Never infer successful validation from the name.
                    if detail["phase"] != "renamed":
                        raise Ambiguous("detachment validation was never committed")
                    results.append(_remove_renamed(cfg, conn, op["id"], detail, root_fd, "recovered"))
                    continue
                lib = _lstat_at(str(where[0].joinpath(*where[1], "Unity", "Library")), None)
                if detail["phase"] == "recorded":
                    try:
                        _verify_restored(conn, op["id"], detail, root_fd)
                    except OSError as error:
                        raise Ambiguous("unverified restoration after interruption") from error
                outcome = ("not_renamed" if lib is not None and _ident(lib) == detail["library_ident"]
                           else "already_removed")
            finally:
                os.close(root_fd)
            closed = dict(detail, phase="closed", outcome=outcome)
            _complete(conn, op["id"], closed)
            results.append(closed)
        except Ambiguous as error:
            try:
                results.append(_keep_ambiguous(conn, op["id"], detail, error))
            except Exception as failure:
                results.append(dict(detail, outcome="failed", error=str(failure)[:300]))
        except Exception as error:  # noqa: BLE001 - keep the record; try again next sweep
            kept = dict(detail, last_error=str(error)[:300], recovery_attempts=detail.get("recovery_attempts", 0) + 1)
            _set_op(conn, op["id"], "unresolved", kept)
            results.append(dict(kept, outcome="failed"))
    return results


def _after_move(stage_fd, root_fd, detail, editors):
    """None when the moved directory is the recorded Library and no editor lock appeared."""
    moved = _lstat_at(detail["target"], root_fd)
    if moved is None or not stat.S_ISDIR(moved.st_mode) or _ident(moved) != detail["library_ident"]:
        return "another directory was moved"
    try:
        reason = _editor_reason(stage_fd, editors)
        if reason:
            return reason + " during the move"
    except (Unsafe, OSError) as error:
        return f"editor state unreadable after the move: {error}"
    return None


def _undo_move(stage_fd, root_fd, detail, problem):
    """Restore only via atomic no-replace, even if a new Library is still empty."""
    def matches(name, fd):
        st = _lstat_at(name, fd)
        return st and stat.S_ISDIR(st.st_mode) and _ident(st) == detail["library_ident"]

    target = detail["target"]
    if (_lstat_at("Library", stage_fd) is None and problem != "another directory was moved"
            and matches(target, root_fd)):
        try:
            _move(target, "Library", root_fd, stage_fd)
            if matches("Library", stage_fd) and _lstat_at(target, root_fd) is None:
                return dict(detail, phase="closed", outcome="skipped", reason=problem + "; Library restored")
            # A live editor can already be writing into the restored directory.
            # Never detach a directory again. Quarantine only a substituted link.
            installed = _lstat_at("Library", stage_fd)
            if installed and stat.S_ISLNK(installed.st_mode):
                _move("Library", target, stage_fd, root_fd)
        except (OSError, Unsafe):
            pass
    return dict(detail, phase="ambiguous", outcome="ambiguous",
                reason=problem + "; could not verify a safe restore")


def _reclaim_root(cfg, conn, saved):
    root = saved["root_task"]
    where, why = _pool_parts(cfg, saved)
    if where is None:
        return None
    # Remnants without a cache marker need no write transaction or process scan.
    if not (where[0].joinpath(*where[1], "Unity", "Library", "ArtifactDB")).is_file():
        return None
    state = _row(cfg, conn, saved)
    if (state["state"] != FINISHED or state["open_leases"] or state["open_claims"]
            or conn.execute("SELECT 1 FROM operations WHERE kind=? AND state IN ('running','unresolved') "
                            "AND json_extract(detail,'$.root')=?", (OP_KIND, root)).fetchone()):
        return None
    # 1. Take the recursive inventory outside the SQLite writer lock. This is
    # evidence only. The locked second pass below decides whether to detach.
    guard = _TreeGuard(moving=root)
    row = next((r for r in inventory(cfg, conn, deep=False, guard=guard) if r["root"] == root), None)
    if not row or not row["auto_reclaim"]:
        return None
    try:
        root_fd, stage_fd, lib_ident, entries = _verified_stage(where)
        try:
            parent_ident, stage_ident = _ident(os.fstat(root_fd)), _ident(os.fstat(stage_fd))
            if (parent_ident != row["_reservation"]["parent"] or stage_ident != row["_reservation"]["project"]):
                return None
            tree = _stage_manifest(stage_fd, lib_ident)
            if {name: item[0] for name, item in tree.items()} != entries:
                return None
        finally:
            os.close(stage_fd)
            os.close(root_fd)
    except Unsafe:
        return None
    packed = zlib.compress(json.dumps(tree, separators=(",", ":")).encode(), 1)
    detail = {"root": root, "workspace": saved["workspace"], "task": row["newest_task"],
              "folder": str(where[0].joinpath(*where[1])), "library": row["library"],
              "target": f"{RECLAIM_PREFIX}{uuid.uuid4().hex}",
              "parent_ident": parent_ident, "stage_ident": stage_ident, "entries": entries,
              "library_ident": lib_ident, "phase": "recorded", "policy": "library_cleanup"}
    conn.execute("BEGIN IMMEDIATE")
    try:
        op = operations.begin(conn, None, OP_KIND, detail)
        conn.execute("INSERT INTO staging_manifests VALUES (?,?)", (op, packed))
        db.event(conn, row["newest_task"], "staging_library_reclaim", dict(detail, operation=op))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    # 2. Re-check everything inside the write transaction that leases and continuations also
    #    take, re-verify the filesystem with no-follow fds, and rename relative to those fds.
    root_fd = stage_fd = None
    renamed = False
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = next((r for r in inventory(cfg, conn, ignore_op=op, deep=False, guard=guard) if r["root"] == root), None)
        reason = None if row and row["auto_reclaim"] else (row and row["auto_reclaim_blocked"]) or "no longer eligible"
        if reason is None:
            try:
                root_fd, stage_fd, now, current_entries = _verified_stage(where)
                if (now != detail["library_ident"] or _ident(os.fstat(root_fd)) != parent_ident
                        or _ident(os.fstat(stage_fd)) != stage_ident or current_entries != entries
                        or row["_saved"] != dict(saved)):
                    reason = "Library changed since it was recorded"
            except (Unsafe, OSError) as error:   # e.g. ELOOP from a redirected ancestor
                reason = f"stage changed: {error}"
        if reason:
            closed = dict(detail, phase="closed", outcome="skipped", reason=reason)
            _set_op(conn, op, "done", closed)
            conn.execute("COMMIT")
            return closed
        _move("Library", detail["target"], stage_fd, root_fd)
        editors = _unity_projects()
        problem = _after_move(stage_fd, root_fd, detail, editors)
        if not problem:
            owners = _library_owners(cfg, conn, guard=guard, editors=editors)
            if owners is None or owners[("inode", *detail["library_ident"])]:
                problem = "Library sharing changed during the move"
        if problem:
            outcome = _undo_move(stage_fd, root_fd, detail, problem)
            if outcome["phase"] == "ambiguous":
                _set_op(conn, op, "unresolved", outcome)
            conn.execute("COMMIT")
            if outcome["phase"] == "closed":
                # Keep the recorded operation open across this recursive check.
                # A crash here repeats verification, never a speculative removal.
                try:
                    _verify_restored(conn, op, detail, root_fd)
                except (OSError, Unsafe) as error:
                    return _keep_ambiguous(conn, op, detail, error)
                _set_op(conn, op, "done", outcome)
            else:
                # Persist the stop even when recording its explanatory event fails.
                db.event(conn, detail["task"], "staging_library_reclaim_ambiguous", outcome)
            return outcome
        # Keep the original admission guard while validating the protected
        # directories after rename. Any interruption before publication is
        # ambiguous, never a recoverable deletion.
        conn.execute("COMMIT")
        if (not guard.stable()
                or _library_owners(cfg, conn, guard=guard, editors=_unity_projects()) is None):
            return _keep_ambiguous(conn, op, detail, "protected Library changed across detachment")
        detail = dict(detail, phase="renamed")
        _set_op(conn, op, "running", detail)
        renamed = True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        if root_fd is not None and not renamed:
            os.close(root_fd)
    # 3. Delete only the directory with the recorded identity (a failure stays recorded and
    #    is retried by _recover on the next sweep).
    try:
        return _remove_renamed(cfg, conn, op, detail, root_fd, "removed")
    except Ambiguous as error:
        return _keep_ambiguous(conn, op, detail, error)
    finally:
        os.close(root_fd)


def reclaim_libraries(cfg, conn) -> list[dict]:
    """Owner-approved policy (task #587): delete only the Unity-generated `Library/` of finished
    roots in workspaces with `library_cleanup = true`, exactly when `inventory()` marks them
    `auto_reclaim`. Sources, candidates, evidence, outputs and integration-* backups are never
    touched. Each root is independent: a failure is recorded (outcome "failed") and the sweep
    goes on to the next root."""
    rows = conn.execute("SELECT * FROM writer_workstreams ORDER BY root_task").fetchall()
    saved_by_root = {r["root_task"]: r for r in rows if r["workspace"] in cfg.raw.get("workspaces", {})}
    results = _recover(cfg, conn, saved_by_root)
    enrolled = {r[0] for r in conn.execute("SELECT task_id FROM events WHERE kind='private_stage_reserved'")}
    recovered = {r["root"] for r in results}
    for saved in saved_by_root.values():
        if saved["root_task"] not in enrolled or saved["root_task"] in recovered:
            continue  # Skip pre-upgrade copies and new Libraries on the same recovery pass.
        if cfg.workspace(saved["workspace"]).get("library_cleanup") is not True:
            continue
        try:
            done = _reclaim_root(cfg, conn, saved)
        except Exception as error:  # noqa: BLE001 - one root's failure must not stop the others
            done = {"root": saved["root_task"], "outcome": "failed", "error": str(error)[:300]}
        if done:
            results.append(done)
    return results


def _gib(n):
    return f"{n / GIB:.2f}"


def report(cfg, conn, measure=False, out=print) -> list[dict]:
    rows = inventory(cfg, conn)
    for r in rows:
        if measure and r["exists"]:
            whole = usage([r["staging"]])
            lib = usage([r["library"]]) if r["library"] else None
            r["est_freed_gib"] = whole and round(whole["est_freed"] / GIB, 2)
            r["library_est_freed_gib"] = lib and round(lib["est_freed"] / GIB, 2)
    for r in rows:
        r.pop("_saved", None)
        r.pop("_reservation", None)
        r.pop("_cleanup_enabled", None)
        r.pop("_unidentified", None)
        r.pop("_open_op", None)
    out("Force staging copies (report only: nothing is deleted)")
    for r in rows:
        if not r["exists"] and r["state"] != ACTIVE:
            continue
        size = ""
        if measure:
            size = f" | frees ~{r.get('est_freed_gib')} GiB (Library ~{r.get('library_est_freed_gib')} GiB)"
        flags = [k for k in ("auto_reclaim", "retire_candidate", "library_reclaimable") if r[k]]
        out(f"  #{r['root']} {r['state']} claims={r['open_claims']} leases={r['open_leases'] or '-'} "
            f"integrations={r['integrations'] or '-'} {' '.join(flags) or 'keep'}{size}"
            + (f" (auto cleanup: {r['auto_reclaim_blocked']})" if r["auto_reclaim_blocked"] else ""))
        out(f"      {r['staging']}{'' if r['exists'] else ' (missing)'}  steps: {' '.join(r['steps'])}")
    retire = [r for r in rows if r["retire_candidate"]]
    out(f"Retire candidates: {', '.join('#%d' % r['root'] for r in retire) or 'none'}. "
        "Check each copy for files that differ from main before deleting it; keep integration-* backups.")
    return rows
