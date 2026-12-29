"""One adapter per agent CLI. An adapter knows two things: how to build the
command line for a task, and how to read the run's log afterwards.

The prompt always goes in on stdin (no argv length limits, and variadic flags
like --allowedTools can't swallow it). Output always goes to a log file, not a
pipe, so a restarted daemon can re-adopt a still-running agent by pid."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import approvals, budget, codex_sandbox
from .config import Config, expand, github_read_command, github_read_rule


@dataclass
class RunOutcome:
    session_id: str | None = None
    final_text: str | None = None
    error: str | None = None          # provider-level error, if the CLI reported one
    stats: dict = field(default_factory=dict)


def cli_version(command: str) -> str:
    """Cached per installed binary, so an upgraded CLI is noticed without a daemon restart."""
    path = shutil.which(command) or command
    try:
        stamp = os.stat(os.path.realpath(path)).st_mtime_ns
    except OSError:
        stamp = 0
    return _cli_version(command, stamp)


@lru_cache(maxsize=32)
def _cli_version(command: str, _stamp: int) -> str:
    try:
        out = subprocess.run([command, "--version"], capture_output=True, text=True, timeout=20,
                             stdin=subprocess.DEVNULL)
        return (out.stdout or out.stderr).strip().splitlines()[0]
    except Exception as e:  # noqa: BLE001 - version is informational only
        return f"unknown ({e.__class__.__name__})"


def version_tuple(text: str) -> tuple[int, ...] | None:
    """'2.1.327 (Claude Code)' -> (2, 1, 327); None if there is no leading version."""
    import re
    m = re.match(r"\s*v?(\d+(?:\.\d+)+)", text or "")
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def git_write_denies(ws: dict) -> list[Path]:
    """The task worktree's .git file and the repo's .git: code that could rewrite them
    could point git at a config of its own, or move the owner's branches."""
    out = [Path(ws["path"]) / ".git"]
    if ws.get("repo_path"):
        out.append(Path(ws["repo_path"]) / ".git")
    return out


def is_review(task) -> bool:
    return dict(task).get("source") == "automerge-review"


# Public web research (profiles with web_tools): the provider's own server-side web tools.
# Claude: WebSearch, Anthropic's server tool (web_search_20250305): the search runs on Anthropic's
# servers, so nothing on this Mac connects to the sites. Claude's WebFetch is NOT granted: in
# Claude Code 2.1.329 it fetches from this Mac, outside the command sandbox, without checking
# the address a name resolves to (or redirects to), so a public name that resolves to a private
# address would reach the LAN or local services; hostname deny rules can't close that (review
# #451 R2). Codex: web_search = "live" (search, open_page, find_in_page) runs on OpenAI's
# servers. Commands stay offline: Claude Code adds only WebFetch(domain:...) allow rules to the
# command sandbox's network allowlist, and none is ever given (Config.web_problems).
WEB_TOOLS = ("WebSearch",)
WEB_RULES = ("WebSearch", "WebFetch")


def web_tools(prof: dict, task=None) -> bool:
    """Whether this launch gets the provider's web tools: only a read-only sandboxed web_tools
    profile, and never an independent review, which stays offline whatever its profile."""
    return (bool(prof.get("web_tools")) and bool(prof.get("sandbox_bash")) and bool(prof.get("sandbox_readonly"))
            and not (task is not None and is_review(task)))


def refuse_web_misconfiguration(cfg: Config, profile: str) -> None:
    """Every launch, resumes included, re-checks the web policy (also checked at admission)."""
    problems = cfg.web_problems(profile)
    if problems:
        raise RuntimeError(f"refusing to launch '{profile}': " + "; ".join(problems))


def scratch_folders(cfg: Config, prof: dict, ws: dict) -> list[str]:
    """Temp folders a sandboxed Claude run may write: the ones Codex's sandbox gives
    (codex_sandbox.temp_folders: /tmp and the Mac's per-user temp folder). Claude Code's own
    default is only its private temp folder (TMPDIR), which a bare `mktemp` and scripts that
    name /tmp don't use.

    A read-only run names the project, the owner's checkout and Echo's state in denyWrite,
    which wins over this list, so those stay read-only wherever the temp folders are. A
    writing run can't deny Echo's state as a whole (its own worktree is in there), so a temp
    folder that overlaps the state or the owner's checkout, by holding one of them or by
    lying inside one (as in tests, or with an odd TMPDIR; never on the owner's Mac), is
    simply not opened for it."""
    folders = codex_sandbox.temp_folders()
    if prof.get("sandbox_readonly"):
        return folders
    real = lambda path: str(Path(path).resolve()) + "/"
    overlap = lambda a, b: real(a).startswith(real(b)) or real(b).startswith(real(a))
    kept = [cfg.state_dir, *([ws["repo_path"]] if ws.get("repo_path") else [])]
    return [f for f in folders if not any(overlap(k, f) for k in kept)]


def sandbox_settings(cfg: Config, profile: str, ws: dict, task=None) -> dict:
    """Claude Code's Bash sandbox for sandbox_bash profiles (keys checked live against
    Claude Code 2.1.327 on 2026-11-18, and 2.1.329 on 2026-12-03 for the read-only shape,
    allowWrite and the excluded GitHub wrapper). Any command may run: the sandbox is the
    boundary, as it is for Codex. Sandboxed commands may write only the working folder,
    temp folders (scratch_folders: the same ones as under Codex) and sandbox_write caches, have no network except local ports (the
    daemon's tests serve on 127.0.0.1), and never write the worktree's .git file or the
    repo's .git (denyWrite wins over the working folder). With sandbox_readonly the
    working folder itself is denied too, so only temp folders and caches are writable.
    failIfUnavailable: no sandbox, no run. allowUnsandboxedCommands false: the model
    can't ask to leave the sandbox.

    excludedCommands: only the read-only GitHub wrapper (github_read), which needs the
    network and the gh login the sandbox hides. Claude Code runs a command outside the
    sandbox only when the whole command is that program: with ;, &&, ||, &, a pipe, a
    redirect, $(...), backticks, a newline or an environment prefix the entire line stays
    sandboxed (checked live for each)."""
    prof = cfg.profile(profile)
    deny_write = [str(cfg.state_dir / "images"), *[str(p) for p in git_write_denies(ws)]]
    excluded = list(prof.get("sandbox_excluded", []))   # Config.check: empty
    if prof.get("sandbox_readonly"):
        # The project, the owner's checkout and Echo's state, wherever they live: temp folders
        # stay writable, and a folder inside one (as in the tests) must not inherit that.
        keep = [ws["path"], *([ws["repo_path"]] if ws.get("repo_path") else []), cfg.state_dir]
        both = [spelling for folder in keep for spelling in (str(folder), str(Path(folder).resolve()))]
        deny_write = [*dict.fromkeys(both), *deny_write]      # /tmp and /private/tmp are one folder
        if prof.get("github_read"):
            excluded.append(f"{github_read_command()} *")
    deny_read = [str(p) for p in cfg.protected_reads(profile)]
    if task is not None and is_review(task):
        deny_read += [str(p) for p in cfg.review_read_denies()]
    allow_write = [*scratch_folders(cfg, prof, ws), *(str(p) for p in cfg.sandbox_writes(profile))]
    filesystem = {"denyRead": deny_read, "denyWrite": deny_write, "allowWrite": allow_write}
    return {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": False,
        "excludedCommands": excluded,
        "filesystem": filesystem,
        "network": {"allowLocalBinding": True},
    }


def _jsonl(log_path: Path):
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("{"):
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
    except FileNotFoundError:
        return


class ClaudeAdapter:
    def __init__(self, cfg: Config, agent: dict):
        self.cfg, self.agent = cfg, agent
        self.command = str(expand(agent["command"]))

    def require_sandbox(self) -> None:
        """Fail closed: a CLI that may not know the sandbox settings would ignore them
        and run every command unsandboxed."""
        want = version_tuple(str(self.agent.get("sandbox_min_version", "")))
        if not want:
            raise RuntimeError("sandbox_bash needs [agents.X].sandbox_min_version; refusing to launch")
        have = cli_version(self.command)
        got = version_tuple(have)
        if not got or got < want:
            raise RuntimeError(f"Claude Code {have!r} is older than or not recognisably "
                               f"{self.agent['sandbox_min_version']}, the version whose sandbox "
                               "was checked; refusing to launch unsandboxed")

    @staticmethod
    def with_live_steering(cmd: list[str]) -> list[str]:
        """Prompt and owner clarifications as stream-json messages on a pipe the daemon keeps
        open (steering.Pump), each echoed into the log as delivery evidence. Placed right after
        -p so no variadic option can take them."""
        at = cmd.index("-p") + 1
        return [*cmd[:at], "--input-format", "stream-json", "--replay-user-messages", *cmd[at:]]

    def build(self, task, ws: dict, unlocked=()) -> list[str]:
        profile = self.cfg.profile(task["profile"])
        refuse_web_misconfiguration(self.cfg, task["profile"])
        if profile.get("sandbox_bash"):
            self.require_sandbox()
        cmd = [self.command, "-p", "--output-format", "stream-json", "--verbose",
               # dontAsk: anything not in claude_allowed is denied. Parity profiles use
               # bypassPermissions; deny rules still apply there (checked live 2026-11-18).
               "--permission-mode", profile.get("claude_permission_mode", "dontAsk")]
        if profile.get("claude_mcp", "none") == "none":
            # No MCP servers unless the profile wants the owner's own ("owner"): they
            # would otherwise load into every run (cost + reach).
            cmd.append("--strict-mcp-config")
        if profile.get("sandbox_bash"):
            # None of the owner's, the repo's or the worktree's settings files: lists merge,
            # so a sandbox exclusion or allow rule there (or one the agent wrote into its
            # worktree for its next step) would widen this policy. Only --settings applies.
            cmd += ["--setting-sources", ""]
        turns = task["max_turns"] or self.agent.get("default_max_turns")
        if turns:
            cmd += ["--max-turns", str(turns)]
        model = task["model"] or profile.get("default_model")      # no user settings to supply one
        effort = task["effort"] or profile.get("default_effort")
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        if task["resume_session"]:
            cmd += ["--resume", task["resume_session"]]
        for d in ws["extra_dirs"]:
            cmd += ["--add-dir", str(d)]
        allowed = [*profile.get("claude_allowed", []), *self.cfg.claude_read_rules(ws)]
        for path in ws.get('image_paths', []):
            allowed.append(f"Read(/{path})")
        if profile.get("github_read"):
            allowed.append(github_read_rule())
        offline = profile.get("sandbox_bash") or is_review(task)
        if offline:   # web access only through web_tools, never a configured rule (defence in depth)
            allowed = [r for r in allowed if r.split("(")[0] not in WEB_RULES]
        if web_tools(profile, task):
            allowed += WEB_TOOLS
        # Not for independent reviews: task reports are author self-assessments, which a
        # reviewer must not read (its prompt doesn't mention the tool either, and in a
        # sandboxed profile the task store itself is unreadable to a review).
        if profile.get('inspect_read') and not is_review(task):
            import shlex
            from .config import INSPECT_READONLY
            allowed.append(f'Bash({shlex.quote(str(INSPECT_READONLY))} *)')
        if profile.get("edit_scope") == "workdir":
            # Only the task's own folder (its git worktree): never the owner's checkout,
            # Echo's state or another task's worktree.
            allowed += [f"{tool}(/{ws['path']}/**)" for tool in ("Edit", "Write")]
            denied_git = [f"{tool}(/{p}{tail})" for p in git_write_denies(ws)
                          for tail in ("", "/**") for tool in ("Edit", "Write")]
        else:
            denied_git = []
        if allowed:
            cmd += ["--allowedTools", *allowed]
        denied = [*profile.get("claude_disallowed", []),
                  *self.cfg.claude_write_denies(ws, task["profile"]),
                  *self.cfg.claude_read_denies(task["profile"], review=bool(profile.get("sandbox_bash"))
                                               and is_review(task)), *denied_git]
        if offline:
            denied += [r for r in WEB_RULES if not (web_tools(profile, task) and r in WEB_TOOLS)]
        if self.cfg.raw.get('execution', {}).get('disable_children'):
            denied += ['Agent', 'Task']
        if dict(task).get("phase") == "recovery":
            # Report recovery: answer from what the session already found. Deny rules only
            # narrow the profile (they apply in every permission mode); MCP tools of profiles
            # with claude_mcp = "owner" aren't listed, so the small turn allowance bounds those.
            denied += budget.RECOVERY_DENY
        settings = {}
        if profile.get("approvals"):
            denied += approvals.claude_denies(self.cfg, unlocked)
            # Claude's Bash rebuilds PATH from the login shell, ignoring the one it was
            # started with; settings env is what reaches it (checked live 2026-11-18).
            settings["env"] = {"PATH": approvals.agent_path(self.cfg)}
        if profile.get("sandbox_bash"):
            settings["sandbox"] = sandbox_settings(self.cfg, task["profile"], ws, task)
        if settings:
            cmd += ["--settings", json.dumps(settings)]
        if denied:
            cmd += ["--disallowedTools", *denied]
        return cmd

    def read(self, log_path: Path) -> RunOutcome:
        o, last_message = RunOutcome(), None
        for ev in _jsonl(log_path):
            # Nested streams must not replace the parent session, result or cost.
            if ev.get('parent_tool_use_id'):
                continue
            if ev.get("session_id"):
                o.session_id = ev["session_id"]
            if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("model"):
                o.stats["model_used"] = ev["model"]
            if ev.get("type") == "result":
                if ev.get('result') and str(ev['result']).strip():
                    if ev.get('is_error') or ev.get('api_error'):
                        o.stats['provider_error_text'] = ev['result']
                        if not o.final_text:
                            o.final_text = ev['result']
                    else:
                        o.final_text = ev['result']
                o.stats.setdefault('terminal_events', []).append({k: ev.get(k) for k in
                    ('subtype', 'is_error', 'api_error')})
                o.stats.update({k: ev[k] for k in ("num_turns", "duration_ms", "total_cost_usd") if ev.get(k) is not None})
                if ev.get("is_error") or ev.get("subtype") not in (None, "success"):
                    o.error = ev.get('api_error') or (ev.get('subtype') if ev.get('subtype') != 'success' else None) or 'provider_error'
                    o.stats.update(subtype=ev.get('subtype'), is_error=True)
                elif not o.error:
                    o.stats.update(subtype=ev.get('subtype'), is_error=False)
            elif ev.get('type') == 'assistant':
                message = ev.get('message') or {}
                used = message.get('usage') or {}
                size = sum(used.get(k) or 0 for k in ('input_tokens', 'cache_read_input_tokens',
                                                     'cache_creation_input_tokens'))
                if size:      # how much conversation the provider re-read for this response
                    context = o.stats.setdefault('context', {'first': size, 'responses': 0})
                    context['last'] = size
                    if message.get('id') != last_message:
                        context['responses'] += 1
                        last_message = message.get('id')
                texts = [b.get('text', '') for b in (ev.get('message') or {}).get('content', [])
                         if isinstance(b, dict) and b.get('type') == 'text']
                if any(x.strip() for x in texts):
                    if ev.get('error'):
                        o.stats['provider_error_text'] = '\n'.join(texts)
                    else:
                        o.final_text = '\n'.join(texts)
        return o


class CodexAdapter:
    def __init__(self, cfg: Config, agent: dict):
        self.cfg, self.agent = cfg, agent
        self.command = str(expand(agent["command"]))

    def expected(self, task) -> dict:
        """Model, effort and sandbox this step must run with (checked after the run)."""
        model, effort = self.cfg.agent_defaults(task["agent"])
        return {"model": task["model"] or model, "effort": task["effort"] or effort,
                "sandbox": self.cfg.profile(task["profile"]).get("codex_sandbox", "read-only")}

    def require_model_cli(self, model: str | None) -> None:
        """A model newer than the installed CLI's catalog is refused before launch, never
        sent anyway: an older CLI accepts any ID locally, and what the server would then
        run is unverified ([agents.X].model_min_cli)."""
        import re
        least = (self.agent.get("model_min_cli") or {}).get(model)
        if not least:
            return
        have = cli_version(self.command)
        match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)(?:[-.][\w.-]+)?", have)
        if not match or tuple(map(int, match.groups())) < tuple(map(int, least.split("."))):
            raise RuntimeError(f"Codex {have!r} predates {model} (needs codex-cli {least} or newer); "
                               "refusing to launch rather than run another model")

    def home(self, task, ws: dict) -> Path | None:
        """The daemon-owned Codex home a sandboxed launch of this task runs in (CODEX_HOME)."""
        if not self.cfg.profile(task["profile"]).get("sandbox_bash"):
            return None
        return codex_sandbox.home_for(self.cfg, task["profile"], ws, self.agent, review=is_review(task))

    def supports_live(self, task, ws):
        """Only profiles representable without loss on the installed stdio protocol.

        app-server 0.177.4 cannot enforce exec's --ignore-rules. Never approximate
        the named sandbox with a legacy sandbox mode, including on resume.
        """
        want = self.expected(task)
        if (is_review(task) or self.cfg.profile(task["profile"]).get("sandbox_bash") or ws.get("extra_dirs")
                or not want["model"] or not want["effort"]
                or want["sandbox"] != "danger-full-access"
                or not approvals.gated(self.cfg, task["profile"])
                or not self.cfg.raw.get("execution", {}).get("disable_children")):
            return False
        import re
        match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)", cli_version(self.command))
        return bool(match and tuple(map(int, match.groups())) >= (0, 177, 4))

    def build(self, task, ws: dict, unlocked=(), *, live=False) -> list[str]:
        refuse_web_misconfiguration(self.cfg, task["profile"])
        self.require_model_cli(self.expected(task)["model"])
        if live and not self.supports_live(task, ws):
            raise RuntimeError("Codex live transport cannot enforce this launch policy")
        if self.cfg.profile(task["profile"]).get("sandbox_bash"):
            import re
            have = cli_version(self.command)
            match = re.fullmatch(r"codex-cli (\d+)\.(\d+)\.(\d+)(?:[-.][\w.-]+)?", have)
            if not match or tuple(map(int, match.groups())) < codex_sandbox.MIN_VERSION:
                raise RuntimeError(f"Codex {have!r} lacks verified named permissions; refusing to launch")
            codex_sandbox.prepare(self.cfg, task["profile"], ws, self.agent, review=is_review(task))
            if task["resume_session"]:   # one recorded in another home (codex_sandbox.adopt_session)
                codex_sandbox.adopt_session(self.cfg, task["profile"], ws, self.agent, task["resume_session"],
                                            review=is_review(task))
            want = self.expected(task)
            cmd = [self.command, "exec", "--json", "--skip-git-repo-check", "--ignore-rules",
                   "--strict-config", "-C", str(ws["path"])]
            for key, value in (("model", want["model"]), ("model_reasoning_effort", want["effort"])):
                if value:
                    cmd += ["-c", f"{key}={json.dumps(value)}"]
            if task["resume_session"]:
                cmd += ["resume", task["resume_session"]]
            return cmd + ["-"]
        want = self.expected(task)
        sandbox = want["sandbox"]
        # Always pinned, on resume too: otherwise ~/.codex/config.toml decides silently.
        common = ["-c", f'sandbox_mode="{sandbox}"']
        if self.cfg.raw.get('execution', {}).get('disable_children'):
            # Same supported feature key as the isolated Codex profile, including
            # resumes. Prompt guidance alone cannot constrain native delegation.
            import re
            have = cli_version(self.command)
            match = re.fullmatch(r'codex-cli (\d+)\.(\d+)\.(\d+)(?:[-.][\w.-]+)?', have)
            if not match or tuple(map(int, match.groups())) < codex_sandbox.MIN_VERSION:
                raise RuntimeError('Codex version lacks verified native child controls; refusing to launch')
            # Installed CLI 0.171 still exposes native children when inherited
            # agents.enabled=true, even with multi_agent_v2=false. Pin both
            # controls on fresh and resumed runs, as the isolated home does.
            common += ['-c', 'features.multi_agent_v2=false', '-c', 'agents.enabled=false']
        if want["model"]:
            common += ["-c", f'model="{want["model"]}"']
        if want["effort"]:
            common += ["-c", f'model_reasoning_effort="{want["effort"]}"']
        if live:
            # A trusted, isolated stdlib client owns the private pipes for the life of
            # this run (including daemon restarts). Same cwd, env and process group.
            return [sys.executable, "-I", "-S", "-u", str(Path(__file__).with_name("codex_live.py").resolve()),
                    want["model"], want["effort"], task["resume_session"] or "",
                    self.command, "app-server", "--stdio", *common]
        common = ["--json", "--skip-git-repo-check", *common]
        if dict(task).get("source") == "automerge-review":
            common += ["--ignore-user-config", "--ignore-rules", "-c", 'memories.use_memories=false',
                       "-c", 'memories.generate_memories=false', "-c", 'web_search="disabled"']
        if task["resume_session"]:
            # exec-level flags go before the `resume` subcommand.
            return [self.command, "exec", *common, "resume", task["resume_session"], "-"]
        cmd = [self.command, "exec", *common, "--sandbox", sandbox, "-C", str(ws["path"])]
        # --add-dir makes a folder writable. Codex's sandbox can read everywhere, so
        # read_dirs need nothing here and must never be added.
        if sandbox != "read-only":
            for d in ws["extra_dirs"]:
                cmd += ["--add-dir", str(d)]
        return cmd + ["-"]

    def read(self, log_path: Path) -> RunOutcome:
        o = RunOutcome()
        usage = {}
        bridge = completed = False
        for ev in _jsonl(log_path):
            t = ev.get("type")
            if t == "echo.codex":
                bridge = True
            elif t == "thread.started":
                o.session_id = ev.get("thread_id")
            elif t == "item.completed" and ev.get("item", {}).get("type") == "agent_message":
                if not bridge or ev["item"].get("phase") in (None, "final_answer"):
                    o.final_text = ev["item"].get("text")
            elif t == "turn.completed":
                completed = True
                usage = ev.get("usage", usage)
            elif t in ("turn.failed", "error"):
                o.error = json.dumps(ev.get("error") or ev.get("message") or ev)[:500]
        o.stats = {"usage": usage}
        if bridge and not completed:
            # A partial stream must never publish a report or request approval.
            o.final_text = None
            o.error = o.error or "Codex app-server ended before turn completion"
        if o.session_id:
            o.stats.update(self.session_settings(o.session_id))
        return o

    def session_settings(self, thread_id: str) -> dict:
        """What Codex actually ran with, from its session file's last turn_context."""
        root = expand(self.agent.get("sessions_dir", "~/.codex/sessions"))
        files = sorted(root.glob(f"*/*/*/rollout-*-{thread_id}.jsonl")) if root.is_dir() else []
        # A session adopted into another home (codex_sandbox.adopt_session) is on disk more
        # than once: the run just finished wrote the newest.
        files += sorted((self.cfg.state_dir / "codex-homes").glob(
            f"*/sessions/*/*/*/rollout-*-{thread_id}.jsonl"), key=lambda f: (f.stat().st_mtime, str(f)))
        ctx = None
        for ev in _jsonl(files[-1]) if files else ():
            if ev.get("type") == "turn_context":
                ctx = ev.get("payload") or {}
        if not ctx:
            return {}
        return {"model_used": ctx.get("model"), "effort_used": ctx.get("effort"),
                "sandbox_used": self.sandbox_used(ctx)}

    @staticmethod
    def sandbox_used(ctx: dict) -> str | None:
        """The sandbox a turn ran in. A named permission profile (sandboxed profiles) records
        the base it extends. The legacy sandbox_policy projection is no use for those: it
        calls any profile with a writable scratch folder "workspace-write", so it can't tell
        the read-only shape (temp folders writable, the working folder not) from a writing
        one. A read-only profile whose record does make the working folder writable is
        reported as workspace-write, which the caller flags as a mismatch."""
        legacy = (ctx.get("sandbox_policy") or {}).get("type")
        active = ctx.get("active_permission_profile") or {}
        named = {":read-only": "read-only", ":workspace": "workspace-write"}.get(active.get("extends"))
        if named != "read-only":
            return named or legacy
        # What the record gives the working folder itself: the most specific entry that covers
        # it decides, as in the sandbox (a project inside a writable temp folder carries its
        # own read-only entry). Both spellings of a path count (/tmp and /private/tmp).
        real = lambda p: os.path.realpath(p).rstrip("/") or "/"
        cwd = ctx.get("cwd") or ""
        if not cwd:
            return "workspace-write"         # can't tell what the run could write: not read-only
        cwd, best = real(cwd), None
        entries = ((ctx.get("permission_profile") or {}).get("file_system") or {}).get("entries") or []
        for entry in entries:
            path = entry.get("path") or {}
            if path.get("type") != "path":
                if entry.get("access") == "write":
                    return "workspace-write"     # a writable special root (project roots, temp aliases)
                continue
            folder = real(path.get("path") or "/")
            if (cwd == folder or cwd.startswith(folder.rstrip("/") + "/")) and (best is None or len(folder) > len(best[0])):
                best = (folder, entry.get("access"))
        return "workspace-write" if best and best[1] == "write" else "read-only"


ADAPTERS = {"claude": ClaudeAdapter, "codex": CodexAdapter}


def for_agent(cfg: Config, name: str):
    agent = cfg.agent(name)
    return ADAPTERS[agent["kind"]](cfg, agent)
