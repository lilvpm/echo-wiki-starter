"""Echo's own copy of the approved wiki.

The owner's Force_HQ folder shows whichever branch is checked out (often a
work-in-progress branch), so Echo never reads it. Instead the daemon keeps a
detached git worktree at [wiki].mirror that follows origin/main, and re-indexes
QMD whenever main moves. Direct CLI/agent and voice keyword searches use the
refreshed default index. Hybrid search can use the last independently verified
generation; its revision and degradation are disclosed when it lags the mirror.

The mirror belongs to the daemon: anything edited inside it is discarded on
the next refresh."""

from __future__ import annotations

import logging
import fcntl
import subprocess
import threading

from .config import Config, expand

log = logging.getLogger("echo-wiki")
INDEX_LOCK = threading.Lock()  # serialize mirror snapshots and index promotion
GIT_LOCK = threading.Lock()  # serialises fetch/worktree commands with the task runner
# Every pull request's head, kept in the repo under GitHub's own names: `pull/<N>/head`
# resolves in the repo and in every task worktree. Agents without network or gh (Codex's
# sandboxes, Claude's sandboxed profiles) can then read any PR's code with local git, the
# same way for both. Outside refs/remotes, so the owner's branch lists don't fill up.
PR_HEADS = "+refs/pull/*/head:refs/pull/*/head"


def _git(repo, *args, timeout=120) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], check=True, timeout=timeout,
                         capture_output=True, text=True)
    return out.stdout.strip()


def reindex(cfg: Config, revision: str | None = None, force: bool = False) -> None:
    from .qmd_health import reindex as index_generation
    index_generation(cfg, revision or _git(cfg.wiki_mirror, "rev-parse", "HEAD"), force)


def refresh(cfg: Config, force_reindex: bool = False) -> str | None:
    """Bring the mirror to the latest approved commit. Returns the new commit if
    it moved (or was created), else None."""
    if not cfg.wiki_mirror:
        return None
    from .qmd_health import root
    with INDEX_LOCK:
        root(cfg).mkdir(parents=True, exist_ok=True)
        with (root(cfg) / 'refresh.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None  # another daemon/CLI refresh owns this durable state
            return _refresh(cfg, force_reindex)


def _refresh(cfg: Config, force_reindex: bool = False) -> str | None:
    w = cfg.raw.get("wiki", {})
    mirror = cfg.wiki_mirror
    if not mirror:
        return None
    repo, ref = expand(w["repo"]), w.get("ref", "origin/main")
    with GIT_LOCK:
        try:
            _git(repo, "fetch", "--quiet", "origin")
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            # Retain last fetched approved ref; offline operation must not starve retries.
            log.warning("wiki fetch failed; using last fetched approved revision: %s", e)
        try:  # best effort, after main: the mirror must never wait on PR refs
            _git(repo, "fetch", "--quiet", "origin", PR_HEADS, timeout=60)
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            log.warning("fetching pull request heads failed: %s",
                        (getattr(e, "stderr", None) or str(e)).strip()[:200])
        target = _git(repo, "rev-parse", ref)
        moved = False
        if not (mirror / ".git").exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            _git(repo, "worktree", "add", "--detach", str(mirror), target)
            moved = True
        elif _git(mirror, "rev-parse", "HEAD") != target:
            _git(mirror, "checkout", "--quiet", "--force", "--detach", target)
            moved = True
    # Retry independently of mirror movement; do not hold the runner Git lock.
    reindex(cfg, target, force_reindex)
    if moved or force_reindex:
        log.info("wiki mirror at %s (%s)", target[:7], "updated" if moved else "re-indexed")
    return target if moved else None


def start_in_background(cfg: Config, stop: threading.Event | None = None) -> threading.Thread | None:
    if not cfg.wiki_mirror:
        return None
    every = cfg.raw.get("wiki", {}).get("refresh_seconds", 120)
    stop = stop or threading.Event()

    def loop():
        while not stop.is_set():
            try:
                refresh(cfg)
            except Exception as e:  # noqa: BLE001 - offline or git hiccup: try again next round
                log.warning("wiki mirror refresh failed: %s", e)
            stop.wait(every)

    t = threading.Thread(target=loop, name="echo-wiki-mirror", daemon=True)
    t.start()
    return t
