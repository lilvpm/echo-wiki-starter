"""Restarting the daemon, and updating it to main first, when the owner authorizes it.

Echo reads its code and config once, at start, so a merged change is live only after
the checkout it runs from is updated and the daemon restarts. That used to be done by
hand at the Mac (git pull, launchctl kickstart). This module is the one narrow
mechanism for it, the same for `echoctl restart` and the voice tool restart_echo:

  - a request is a row in `restarts`; nothing else can start one, and Echo tasks can't
    (db.refuse_from_agent). By voice it takes a confirmed request (voice_auth.py);
  - the daemon acts on it from its own loop. No agent runs git, launchctl or a shell
    for this, and the daemon never runs launchctl either: it exits the way it does on
    SIGTERM and launchd (KeepAlive) starts it again. A daemon launchd didn't start
    refuses, since nothing would bring it back;
  - code that would newly run must be main as GitHub merged it, whether an update brings
    it or it is already in the checkout: the checkout clean and on GitHub's main, every
    commit since what runs now a GitHub merge (the same check as the main tripwire), and
    that commit's daemon must import and pass its config check in a throwaway export. An
    update only fast-forwards, on main, to the exact commit the owner was told;
  - agents keep running across the restart and are re-adopted, as always. Steps whose
    approval tripwire watches Echo's code get exactly the files the update changed moved
    into their before-state (approvals.rebaseline), so nothing has to wait for them and
    nobody is blamed for it.

The checkout is checked when the request is made, when the daemon acts, after the start
check and right before the daemon stops. launchd then starts whatever is there: a change
in those last moments isn't prevented, only reported (recover compares the running commit
with the authorized one). Nothing here rolls a failed start back: the start check is the
guard, and the log (~/Library/Logs/Echo/echod.log) says why if launchd keeps restarting it."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import approvals, db
from .config import DAEMON_ROOT, Config, expand
from .wiki_mirror import GIT_LOCK

log = logging.getLogger("echod")
BRANCH = "main"
LAUNCHD_LABEL = "com.example.echo.daemon"   # bin/install-launchd, launchd/*.plist.template
CODE_DIR = "daemon"     # in the checkout: first on the daemon's import path (see the launchd template)
WAIT_SECONDS = 600      # a request that can't be acted on within this is dropped, not kept for later
START_CHECK = ("import json, sys; sys.path.insert(0, sys.argv[1]); "
               "from echo_daemon import cli, config, mcp_server, runner; "
               "problems = config.load(sys.argv[2]).check(); print(json.dumps(problems)); "
               "sys.exit(1 if problems else 0)")


def repo(cfg: Config) -> Path:
    """The checkout the daemon runs from ([daemon].repo overrides where this code is)."""
    return expand(cfg.daemon["repo"]) if cfg.daemon.get("repo") else DAEMON_ROOT.parent


def supervised() -> bool:
    """Was this daemon started by launchd, which starts it again when it exits? (launchd
    sets XPC_SERVICE_NAME to the job's label.) A daemon run by hand must not stop itself:
    nothing would bring Echo, and with it the voice tools, back."""
    return os.environ.get("XPC_SERVICE_NAME") == LAUNCHD_LABEL


def _run_git(cfg: Config, *args, timeout=120, text=True) -> subprocess.CompletedProcess:
    """git in the daemon's checkout, as the daemon's other privileged git runs (runner.git_pinned):
    no hooks (a post-merge hook would run on the update), no fsmonitor program, and none of
    the environment's GIT_* settings."""
    env = {k: v for k, v in cfg.child_env().items() if not k.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(repo(cfg)), "-c", "core.hooksPath=/dev/null",
                           "-c", "core.fsmonitor=false", *args],
                          capture_output=True, text=text, timeout=timeout, env=env)


def _git(cfg: Config, *args, timeout=120) -> str:
    out = _run_git(cfg, *args, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {(out.stderr or out.stdout).strip()[:300]}")
    return out.stdout.strip()


def _runner(cfg: Config):
    """The daemon's git checks (unverified_main_moves) without its loop or database."""
    from .runner import Daemon
    d = Daemon.__new__(Daemon)
    d.cfg = cfg
    return d


# ------------------------------------------------------------------ what runs now
def _state_file(cfg: Config) -> Path:
    return cfg.state_dir / "echod.json"


def started(cfg: Config) -> None:
    """At daemon start: record which commit this process runs."""
    try:
        commit = _git(cfg, "rev-parse", "HEAD", timeout=20)
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        commit = None
    _state_file(cfg).write_text(json.dumps({"pid": os.getpid(), "started_at": time.time(), "commit": commit}))


def running(cfg: Config) -> dict:
    try:
        return json.loads(_state_file(cfg).read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def status(cfg: Config, conn) -> dict:
    """For the briefing and echoctl: what runs, what main is, and the last restart. Local
    refs only (the wiki mirror fetches origin every couple of minutes)."""
    out = {}
    run = running(cfg)
    try:
        head = _git(cfg, "rev-parse", "HEAD", timeout=20)
        main = _git(cfg, "rev-parse", f"refs/remotes/origin/{BRANCH}", timeout=20)
        behind = int(_git(cfg, "rev-list", "--count", f"{head}..{main}", timeout=20))
        out = {"running_commit": (run.get("commit") or "unknown")[:7], "checkout_commit": head[:7],
               "main_commit": main[:7], "commits_behind_main": behind,
               "restart_needed": bool(run.get("commit")) and run["commit"] != head}
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        pass
    last = conn.execute("SELECT * FROM restarts ORDER BY id DESC LIMIT 1").fetchone()
    if last:
        out["last_restart"] = {"state": last["state"], "by": last["source"],
                               "when": time.strftime("%b %d %H:%M", time.localtime(last["updated_at"])),
                               **({"detail": last["detail"][:300]} if last["detail"] else {})}
    return out


# ------------------------------------------------------------------ planning
def uncommitted(cfg: Config, sha: str) -> list[str]:
    """Everything in the checkout that isn't commit `sha` and could matter: changes to tracked
    files anywhere (git status), and every way daemon/ on disk differs from that commit
    (code_differences)."""
    out = _run_git(cfg, "status", "--porcelain", "-z", "--untracked-files=no")
    if out.returncode != 0:
        raise RuntimeError(f"git status failed: {(out.stderr or out.stdout).strip()[:300]}")
    fields, found = out.stdout.split("\0"), set()
    while fields:
        entry = fields.pop(0)
        if len(entry) > 3:
            found.add(entry[3:])
            if entry[0] in "RC" and fields:
                fields.pop(0)                # a rename or copy carries its old path as the next field
    return sorted(found | set(code_differences(cfg, sha)))


def code_differences(cfg: Config, sha: str) -> list[str]:
    """Where daemon/ on disk differs from commit `sha`, compared file by file with an export
    of that commit: a changed, missing or extra file or link. The folder is first on the
    daemon's import path, so an extra daemon/json.py (or loose json.pyc) would be imported
    instead of Python's own. The comparison doesn't go through git's index or ignore rules,
    so a hidden change (skip-worktree, a forged timestamp, an ignored file) shows up too.
    Only __pycache__ folders, which are removed before a restart (clear_bytecode), and
    Finder's .DS_Store files are skipped."""
    def entries(base: Path) -> dict:
        out = {}
        for folder, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in [*files, *(d for d in dirs if (Path(folder) / d).is_symlink())]:
                path = Path(folder) / name
                if name == ".DS_Store" and not path.is_symlink():
                    continue
                if path.is_symlink():
                    value = ("link", os.readlink(path))
                else:
                    value = ("file", bool(path.stat().st_mode & 0o111), path.read_bytes())
                out[str(path.relative_to(base.parent))] = value
            dirs[:] = [d for d in dirs if not (Path(folder) / d).is_symlink()]
        return out
    with tempfile.TemporaryDirectory(prefix="echo-tree-") as tmp:
        archive = _run_git(cfg, "archive", "--format=tar", sha, CODE_DIR, text=False)
        if archive.returncode != 0:
            raise RuntimeError(f"couldn't export {sha[:7]}: {archive.stderr.decode(errors='replace').strip()[:200]}")
        subprocess.run(["tar", "-x", "-C", tmp], input=archive.stdout, check=True, timeout=120)
        want, have = entries(Path(tmp) / CODE_DIR), entries(repo(cfg) / CODE_DIR)
    return sorted(path for path in set(want) | set(have) if want.get(path) != have.get(path))


def clear_bytecode(cfg: Config) -> None:
    """Remove daemon/'s bytecode caches, so the next start compiles the checked-out source
    and nothing stale or planted in a cache runs in its place. Raises if one can't be
    removed: no restart onto bytecode nobody checked."""
    code = repo(cfg) / CODE_DIR
    for cache in list(code.rglob("__pycache__")):
        if cache.is_dir() and not cache.is_symlink():
            shutil.rmtree(cache, ignore_errors=True)
        else:
            cache.unlink(missing_ok=True)
    left = [str(c.relative_to(repo(cfg))) for c in code.rglob("__pycache__")]
    if left:
        raise RuntimeError(f"couldn't remove bytecode caches ({', '.join(left[:3])}); Echo was not restarted")


def still(cfg: Config, head: str, allow_uncommitted: bool, when: str, on_main: bool = False) -> None:
    """The checkout is still at `head` (on main, for an update) with nothing uncommitted
    (unless that was allowed)."""
    now = _git(cfg, "rev-parse", "HEAD")
    if now != head:
        raise ValueError(f"the checkout moved to commit {now[:7]} {when}; Echo was not restarted; ask again")
    branch = _git(cfg, "rev-parse", "--abbrev-ref", "HEAD")
    if on_main and branch != BRANCH:
        raise ValueError(f"the checkout was switched to '{branch}' {when}; Echo only updates {BRANCH} "
                         "and was not restarted; ask again")
    dirty = [] if allow_uncommitted else uncommitted(cfg, head)
    if dirty:
        raise ValueError(f"the checkout got uncommitted changes ({', '.join(dirty[:3])}) {when}; "
                         "Echo was not restarted")


def plan(cfg: Config, update: bool = True, allow_uncommitted: bool = False) -> dict:
    """What a restart would do right now: the commit the daemon would run afterwards
    ('activates'), and what that brings in compared with what it runs now ('running', or the
    checkout when that isn't known). Raises ValueError when it can't be done safely from here.

    Code that would newly run must be main as GitHub merged it: the checkout clean and its
    daemon/ folder identical to the commit (see uncommitted), the commit on GitHub's main, and every commit between what runs now and
    it a GitHub merge. A restart on the same commit only needs the checkout clean;
    `allow_uncommitted` (the owner at the Mac, restart without update) waives that and
    lists the files instead."""
    root, git = repo(cfg), _runner(cfg)._git
    try:
        head = _git(cfg, "rev-parse", "HEAD")
        base = running(cfg).get("commit") or head
        out = {"update": bool(update), "head": head, "running": base, "target": None,
               "activates": head, "commits": [], "uncommitted": []}
        dirty = uncommitted(cfg, head)
        if dirty and (update or not allow_uncommitted):
            raise ValueError("Echo's checkout has uncommitted changes (" + ", ".join(dirty[:3]) + "); "
                             + ("update" if update else "restart") + " it at the Mac")
        out["uncommitted"] = dirty
        if update:
            branch = _git(cfg, "rev-parse", "--abbrev-ref", "HEAD")
            if branch != BRANCH:
                raise ValueError(f"Echo's checkout is on '{branch}', not {BRANCH}; update it at the Mac")
        elif head == base:
            return out                       # the same code again: nothing new to check
        with GIT_LOCK:
            _git(cfg, "fetch", "--quiet", "origin", BRANCH)
        main = _git(cfg, "rev-parse", f"refs/remotes/origin/{BRANCH}^{{commit}}")
        if git(root, "merge-base", "--is-ancestor", head, main).returncode != 0:
            raise ValueError(f"Echo's checkout (commit {head[:7]}) is not on GitHub's main; "
                             + ("update" if update else "restart") + " it at the Mac")
        if update and main != head:
            out["target"] = out["activates"] = main
        if out["activates"] == base:
            return out
        problem = _runner(cfg).unverified_main_moves(root, base, out["activates"])
        if problem:
            raise ValueError(f"Echo can't move from commit {base[:7]} to {out['activates'][:7]}: main moved "
                             f"{problem}; do it at the Mac")
        out["commits"] = _git(cfg, "log", "--first-parent", "--format=%s",
                              f"{base}..{out['activates']}").splitlines()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"couldn't read Echo's checkout: {e}") from e
    return out


def describe(p: dict) -> str:
    """The plan in one spoken sentence or two."""
    tail = ("Running agents keep going and are picked up again; Echo and its voice tools are "
            "away for under a minute.")
    n = len(p["commits"])
    brings = (f"which brings in {n} merged change{'s' if n != 1 else ''} ("
              + "; ".join(p["commits"][:6]) + (f"; and {n - 6} more" if n > 6 else "") + ")")
    if p["target"]:
        return (f"Update Echo from commit {p['running'][:7]} to {p['target'][:7]}, {brings}, then "
                f"restart its daemon. {tail}")
    if p["activates"] != p["running"]:
        return (f"Restart Echo's daemon so it runs the code already in its checkout: commit "
                f"{p['head'][:7]}, {brings} since the commit it is running ({p['running'][:7]}). {tail}")
    extra = (" with the uncommitted changes in its checkout (" + ", ".join(p["uncommitted"][:3]) + ")"
             if p["uncommitted"] else "")
    return f"Restart Echo's daemon on the code it already runs (commit {p['head'][:7]}){extra}. {tail}"


def print_of(p: dict) -> list:
    """What a confirmation of this plan is bound to."""
    return [p["head"], p["target"], p["running"], p["activates"]]


# ------------------------------------------------------------------ requests
def request(cfg: Config, conn, source: str, p: dict) -> int:
    """Queue the restart `p` (from plan) describes. The daemon acts on it within a tick."""
    db.refuse_from_agent("restarting Echo")
    now = time.time()
    conn.execute("BEGIN IMMEDIATE")
    try:
        active = conn.execute("SELECT id FROM restarts WHERE state IN ('pending','restarting')").fetchone()
        if active:
            raise ValueError(f"a restart is already under way (request #{active['id']})")
        rid = conn.execute("INSERT INTO restarts(source, from_sha, to_sha, allow_uncommitted, state, "
                           "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                           (source, p["head"], p["target"], int(bool(p["uncommitted"])), "pending",
                            now, now)).lastrowid
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return rid


def _set(conn, row, state: str, detail: str | None = None) -> None:
    conn.execute("UPDATE restarts SET state=?, detail=?, updated_at=? WHERE id=?",
                 (state, detail and detail[:1000], time.time(), row["id"]))


def _fail(daemon, row, why: str) -> None:
    from .runner import notify
    _set(daemon.conn, row, "failed", why)
    db.add_note(daemon.conn, f"Echo was not restarted (request #{row['id']} by {row['source']}): {why}"[:1500],
                source="echo")
    log.warning("restart #%s: not done (%s)", row["id"], why)
    notify(daemon.cfg, "Echo was not restarted", why)


# ------------------------------------------------------------------ the daemon's side
def recover(daemon) -> None:
    """At daemon start: this process is the restart an earlier one asked for."""
    from .runner import notify
    cfg, conn = daemon.cfg, daemon.conn
    started(cfg)
    commit = (running(cfg).get("commit") or "unknown")[:7]
    for row in conn.execute("SELECT * FROM restarts WHERE state='restarting'").fetchall():
        wanted = row["to_sha"] or row["from_sha"]
        if running(cfg).get("commit") != wanted:
            _fail(daemon, row, f"Echo restarted, but is running commit {commit}, not the "
                               f"{wanted[:7]} that was authorized; check its checkout at the Mac")
            continue
        what = f"Echo restarted (authorized by {row['source']}) and is running commit {commit}."
        _set(conn, row, "done", what)
        db.add_note(conn, what, source="echo")
        notify(cfg, "Echo restarted", f"Running commit {commit}")
    for row in conn.execute("SELECT * FROM restarts WHERE state='pending'").fetchall():
        if time.time() - row["created_at"] > WAIT_SECONDS:
            _fail(daemon, row, "the daemon stopped before it could act on the request; ask again")


def step(daemon) -> None:
    """Each tick: act on a pending restart. While one waits, no new work is admitted
    (start_ready), so the wait is only for launches and reports already in flight."""
    row = daemon.conn.execute("SELECT * FROM restarts WHERE state='pending' ORDER BY id LIMIT 1").fetchone()
    daemon.restart_pending = bool(row)
    if not row:
        return
    if time.time() - row["created_at"] > WAIT_SECONDS:
        # Whatever kept it waiting (busy workers, a sleeping Mac): it is acted on promptly
        # or not at all.
        daemon.restart_pending = False
        _fail(daemon, row, f"it wasn't acted on within {WAIT_SECONDS // 60} minutes of being authorized; ask again")
        return
    if not supervised():
        daemon.restart_pending = False
        _fail(daemon, row, "this daemon wasn't started by launchd, so nothing would start it again; "
                           "restart it by hand at the Mac")
        return
    if daemon.workers and daemon.workers.active_tasks():
        return   # a step is being launched or reported: its tripwire snapshot is in flight (seconds)
    try:
        note = act(daemon, row)
    except Exception as e:  # noqa: BLE001 - whatever went wrong, the request ends here: never a loop
        daemon.restart_pending = False
        _fail(daemon, row, str(e) or e.__class__.__name__)
        return
    _set(daemon.conn, row, "restarting", note)
    log.info("restart #%s (by %s): %s; stopping for launchd to start Echo again", row["id"], row["source"], note)
    daemon._stop()


def act(daemon, row) -> str:
    """Do what the request authorized: check that the code about to run can start and, for an
    update, fast-forward the checkout. Everything is derived again from the live checkout:
    what was authorized is that exact move, or nothing."""
    cfg = daemon.cfg
    target = row["to_sha"]
    if target and _git(cfg, "rev-parse", "HEAD") == target:
        target = None                        # pulled by hand meanwhile: only the restart is left
        p = plan(cfg, update=False)
    else:
        p = plan(cfg, update=bool(target), allow_uncommitted=bool(row["allow_uncommitted"]))
        if p["head"] != row["from_sha"] or p["target"] != target:
            raise ValueError(f"the checkout or main moved since this was authorized (checkout "
                             f"{p['head'][:7]}, main {(p['target'] or p['head'])[:7]}); ask again")
    loose = bool(row["allow_uncommitted"]) and not row["to_sha"]
    if p["activates"] != p["running"]:
        start_check(cfg, p["activates"])
    # The start check takes a while: what was authorized must still be what is there.
    still(cfg, p["head"], loose, "while the new version was being checked", on_main=bool(target))
    if not target:
        clear_bytecode(cfg)
        return ("no update asked for" if not row["to_sha"] else f"the checkout was already at {row['to_sha'][:7]}")
    root = repo(cfg)
    watched = approvals.watching(cfg, root)
    before = approvals.snapshot(cfg, only=watched)
    _git(cfg, "merge", "--ff-only", "--quiet", target)
    try:
        after = approvals.snapshot(cfg, only=watched)
        # Exactly the files this update changed, minus any that no longer hold the committed
        # content (changed again around the update: those stay with the step's tripwire).
        names = lambda out: {str(root / n) for n in out.split("\0") if n}
        changed = names(_git(cfg, "diff", "--name-only", "-z", row["from_sha"], target))
        dirty = names(_git(cfg, "diff", "--name-only", "-z", "HEAD"))
        moved = approvals.rebaseline(cfg, daemon.conn, before, after, changed - dirty)
    except Exception:  # noqa: BLE001 - the update is done; at worst a step stops for a look
        log.exception("restart #%s: couldn't move the update into running steps' before-state", row["id"])
        moved = []
    # Immediately before stopping: the next start must find exactly the authorized commit.
    still(cfg, target, False, "right after the update", on_main=True)
    clear_bytecode(cfg)
    return (f"updated {row['from_sha'][:7]} -> {target[:7]}"
            + (f"; running steps told apart from it: {', '.join(f'#{t}' for t in moved)}" if moved else ""))


def start_check(cfg: Config, sha: str) -> None:
    """Refuse to switch to code that can't start: import the daemon as committed at `sha`
    from a throwaway export and run its config check (against the live config, unless
    that is the repo's own file, which is then checked as committed too)."""
    root = repo(cfg)
    with tempfile.TemporaryDirectory(prefix="echo-start-check-") as tmp:
        archive = _run_git(cfg, "archive", "--format=tar", sha, CODE_DIR, text=False)
        if archive.returncode != 0:
            raise RuntimeError(f"couldn't export {sha[:7]}: {archive.stderr.decode(errors='replace').strip()[:200]}")
        subprocess.run(["tar", "-x", "-C", tmp], input=archive.stdout, check=True, timeout=120)
        try:
            config = Path(tmp) / Path(cfg.path).resolve().relative_to(root.resolve())
        except ValueError:
            config = Path(cfg.path)
        out = subprocess.run([sys.executable, "-I", "-c", START_CHECK, str(Path(tmp) / "daemon"), str(config)],
                             capture_output=True, text=True, timeout=180, env=cfg.child_env())
        if out.returncode != 0:
            raise RuntimeError(f"commit {sha[:7]} failed its start check, so Echo stays on the current "
                               f"version: {(out.stdout + out.stderr).strip()[-400:]}")
