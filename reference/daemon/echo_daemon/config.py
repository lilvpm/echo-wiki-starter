"""Loads daemon/config/echo.toml. Paths beginning with ~ are expanded here so
nothing else has to care."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

DAEMON_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = DAEMON_ROOT / "config" / "echo.toml"
# Read-only GitHub for profiles with github_read = true (see the script's docstring).
GH_READONLY = DAEMON_ROOT / "bin" / "echo-gh-readonly"
INSPECT_READONLY = DAEMON_ROOT / 'bin' / 'echo-inspect'


def github_read_command() -> str:
    """How an agent calls the read-only gh wrapper (quoted if the path has spaces)."""
    import shlex
    return shlex.quote(str(GH_READONLY))


def github_read_rule() -> str:
    """The one Claude Bash rule github_read adds. Raw `gh api` is never allowed: rules
    match command text, which can't tell a GET from a quoted -X DELETE."""
    return f"Bash({github_read_command()} *)"


def expand(p: str) -> Path:
    return Path(os.path.expanduser(p))



def staging_root_problems(ws) -> list[str]:
    """The private staging pool rule, shared by Config.check and the staging Library cleanup
    (staging_inventory), which enforces it again at its deletion boundary."""
    out = []
    staging = ws.get('staging_root', '') or ''
    parts = Path(staging).parts
    if (not parts or Path(staging).is_absolute() or '..' in parts
            or not parts[0].endswith('.private') or parts[0] == '.private'):
        out.append('coordinated_writers staging_root must be inside a dedicated relative *.private folder '
                   'outside Unity-managed folders')
    else:
        folder = expand(ws['path']).resolve() / staging
        if folder.resolve() != folder:
            out.append('staging_root must not have symlink ancestors')
    if any(staging == old or staging.startswith(old.rstrip('/') + '/') or old.startswith(staging.rstrip('/') + '/')
           for old in ws.get('staging', {}).values()):
        out.append('staging_root must not overlap a legacy staging project')
    return out

@dataclass
class Config:
    raw: dict
    path: Path

    @property
    def daemon(self) -> dict:
        return self.raw["daemon"]

    @property
    def state_dir(self) -> Path:
        return expand(self.daemon["state_dir"])

    @property
    def db_path(self) -> Path:
        return self.state_dir / "echo.sqlite3"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "runs"

    def agent(self, name: str) -> dict:
        try:
            return self.raw["agents"][name]
        except KeyError:
            raise ValueError(f"unknown agent '{name}' (configured: {', '.join(self.raw['agents'])})")

    def profile(self, name: str) -> dict:
        try:
            return self.raw["profiles"][name]
        except KeyError:
            raise ValueError(f"unknown profile '{name}' (configured: {', '.join(self.raw['profiles'])})")

    def workspace(self, name: str) -> dict:
        try:
            ws = dict(self.raw["workspaces"][name])
        except KeyError:
            raise ValueError(f"unknown workspace '{name}' (configured: {', '.join(self.raw['workspaces'])})")
        ws["name"] = name
        ws["path"] = expand(ws["path"])
        ws["extra_dirs"] = [expand(d) for d in ws.get("extra_dirs", [])]  # writable
        ws["read_dirs"] = [expand(d) for d in ws.get("read_dirs", [])]    # readable, never writable
        ws["staging"] = dict(ws.get("staging", {}))                       # agent -> Unity staging copy
        return ws

    def lock_name(self, workspace: str, agent: str) -> str:
        """A workspace's lock; per agent with lock_per_agent, so one Claude and one Codex
        writer can work side by side (in their own staging copies, with claims)."""
        ws = self.raw["workspaces"][workspace]
        return f"{ws['lock']}:{agent}" if ws.get("lock_per_agent") else ws["lock"]

    def validate_task(self, agent: str, workspace: str, profile: str) -> None:
        self.agent(agent)
        prof = self.profile(profile)
        if "agents" in prof and agent not in prof["agents"]:
            raise ValueError(f"profile '{profile}' runs only on {', '.join(prof['agents'])}, not {agent}")
        ws = self.workspace(workspace)
        if profile not in ws.get("allowed_profiles", []):
            raise ValueError(
                f"profile '{profile}' is not allowed in workspace '{workspace}' "
                f"(allowed: {', '.join(ws.get('allowed_profiles', []))})"
            )
        if not ws["path"].is_dir():
            raise ValueError(f"workspace path does not exist: {ws['path']}")
        problems = self.launch_problems(workspace, profile)
        if problems:  # enforced at every launch and voice start, not only by echoctl doctor
            raise ValueError(f"refusing '{profile}' in '{workspace}': " + "; ".join(problems))

    def launch_problems(self, workspace: str, profile: str) -> list[str]:
        """The self-development contract for this profile and its workspace's isolation."""
        prof = self.profile(profile)
        ws = self.workspace(workspace)
        web = self.web_problems(profile)
        if web:   # any profile: web access is one switch, on read-only sandboxed research only
            return web
        if ws.get('coordinated_writers'):
            problems = self._coordinated_problems(ws, prof)
            if problems:
                return problems
        if ws.get('lock_per_workstream') and prof.get('exclusive', True):
            # Independent roots may write side by side only when each owns an isolated
            # worktree, its commands are sandboxed and Echo (not the agent) publishes.
            missing = [k for k, ok in (('git_worktree', ws.get('git_worktree')), ('sandbox_bash', prof.get('sandbox_bash')),
                                       ('daemon_publishes', prof.get('daemon_publishes'))) if not ok]
            if missing:
                return [f"lock_per_workstream needs {', '.join(missing)}"]
        if prof.get("sandbox_readonly"):
            return self._readonly_sandbox_problems(prof)
        if not self._is_self_development(prof):
            return []
        # Any isolation problem means the self-development setup is wrong: fail closed.
        return self._sandboxed_profile_problems(prof) + self._isolation_problems()

    @property
    def knowledge_dirs(self) -> dict[str, Path]:
        """Read-only knowledge outside the wiki (Claude's per-project memory notes)."""
        dirs = self.raw.get("knowledge", {}).get("memory_dirs", {})
        return {name: expand(d) for name, d in dirs.items()}

    @property
    def wiki_mirror(self) -> Path | None:
        """Echo's own checkout of the approved wiki (see wiki_mirror.py), if configured."""
        m = self.raw.get("wiki", {}).get("mirror")
        return expand(m) if m else None

    def read_only_dirs(self, ws: dict | None = None) -> list[Path]:
        """Folders agents may read but never write: shared knowledge, the wiki mirror,
        and the workspace's read_dirs (for Echo's repo, Force's Echo docs)."""
        dirs = list(self.knowledge_dirs.values())
        if self.wiki_mirror:
            dirs.append(self.wiki_mirror)
        return dirs + list((ws or {}).get("read_dirs", []))

    def claude_read_rules(self, ws: dict | None = None) -> list[str]:
        """Allow rules to read the read-only folders ("//abs" = absolute path in Claude rules)."""
        return [f"Read(/{d}/**)" for d in self.read_only_dirs(ws)]

    def claude_write_denies(self, ws: dict | None = None, profile: str | None = None) -> list[str]:
        """Deny rules so no profile's Edit/Write allowance reaches the read-only folders,
        except memory notes the profile may maintain ([profiles.X].writable_knowledge)."""
        own = {str(self.knowledge_dirs[n]) for n in
               (self.profile(profile).get("writable_knowledge", []) if profile else [])
               if n in self.knowledge_dirs}
        rules = [f"{tool}(/{self.state_dir / 'images'}/**)" for tool in ("Edit", "Write")]
        rules += [f"{tool}(/{d}/**)" for d in self.read_only_dirs(ws) if str(d) not in own
                 for tool in ("Edit", "Write")]
        return rules + [f"{tool}(/{p})" for p in self.protected_paths(profile) for tool in ("Edit", "Write")]

    def protected_paths(self, profile: str | None) -> list[Path]:
        """[profiles.X].protected_paths: never editable by that profile (patterns allowed)."""
        return [expand(p) for p in (self.profile(profile).get("protected_paths", []) if profile else [])]

    def protected_reads(self, profile: str | None) -> list[Path]:
        """[profiles.X].protected_reads: files or folders that profile may never read."""
        return [expand(p) for p in (self.profile(profile).get("protected_reads", []) if profile else [])]

    def claude_read_denies(self, profile: str | None, review: bool = False) -> list[str]:
        paths = self.protected_reads(profile) + (self.review_read_denies() if review else [])
        return [f"Read(/{p}/**)" if p.is_dir() else f"Read(/{p})" for p in paths]

    def review_read_denies(self) -> list[Path]:
        """What an independent reviewer may not read, whichever agent it is: Echo's task
        store and run logs hold the author's conversation and self-assessment, and Claude
        Code keeps its session transcripts and memory notes under ~/.claude/projects.
        (Codex's are under ~/.codex and codex-homes, already in protected_reads. The
        review's own worktree, the wiki mirror and the repo are elsewhere.)"""
        db = str(self.db_path)
        return [Path(db), Path(db + "-wal"), Path(db + "-shm"), self.logs_dir, expand("~/.claude/projects")]

    def sandbox_writes(self, profile: str | None) -> list[Path]:
        """[profiles.X].sandbox_write: folders a sandboxed profile's commands may write
        besides its worktree (if it has one to write) and temp folders."""
        return [expand(p) for p in (self.profile(profile).get("sandbox_write", []) if profile else [])]

    def agent_defaults(self, agent: str) -> tuple[str | None, str | None]:
        """Model and effort used when a task names none ([agents.X].default_model/effort)."""
        a = self.agent(agent)
        return a.get("default_model"), a.get("default_effort")

    def check(self) -> list[str]:
        """Problems in the config that would only show up at launch time."""
        problems = []
        execution = self.raw.get('execution', {})
        command_cap = execution.get('max_codex_commands_per_task', 0)
        if type(command_cap) is not int or command_cap < 0:
            problems.append('execution.max_codex_commands_per_task must be a nonnegative integer')
        if execution.get('managed_research_children') and not (
                execution.get('slow_workers') and execution.get('disable_children') and self.raw.get('budgets')):
            problems.append('managed_research_children requires slow_workers, disable_children and budgets')
        if 'disable_children' in execution and execution['disable_children'] is not True:
            problems.append('execution.disable_children must remain true: no supported shared child admission controller')
        for name, a in self.raw.get("agents", {}).items():
            scope = a.get('quota_scope', 'shared-unknown')
            if not isinstance(scope, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', scope):
                problems.append(f'agents.{name}.quota_scope must be a non-secret scope label (1-64 letters, digits, _ or -)')
            if a.get("default_model") and a["default_model"] not in a.get("models", []):
                problems.append(f"agents.{name}.default_model is not in its models list")
            if a.get("default_effort") and a["default_effort"] not in a.get("efforts", []):
                problems.append(f"agents.{name}.default_effort is not in its efforts list")
            for model, least in (a.get("model_min_cli") or {}).items():
                if model not in a.get("models", []):
                    problems.append(f"agents.{name}.model_min_cli names '{model}', which is not in its models list")
                if not isinstance(least, str) or not re.fullmatch(r"\d+\.\d+\.\d+", least):
                    problems.append(f"agents.{name}.model_min_cli['{model}'] must be a version like 0.177.3")
        cats = self.raw.get("approvals", {}).get("categories", {})
        for key in ("voice_categories", "voice_confirm_categories"):
            for v in self.raw.get("approvals", {}).get(key, []):
                if v not in cats:
                    problems.append(f"approvals.{key} names unknown category '{v}'")
        for name, prof in self.raw.get("profiles", {}).items():
            if prof.get('inspect_read') and not os.access(INSPECT_READONLY, os.X_OK):
                problems.append(f'profiles.{name} uses inspect_read but {INSPECT_READONLY} is not executable')
            if prof.get("approvals") and not cats:
                problems.append(f"profiles.{name} uses approvals but no categories are configured")
            if prof.get("github_read") and not os.access(GH_READONLY, os.X_OK):
                problems.append(f"profiles.{name} uses github_read but {GH_READONLY} is not executable")
            if prof.get("github_read") and any(r.startswith("Bash(gh api") or r.startswith("Bash(gh *")
                                               for r in prof.get("claude_allowed", [])):
                problems.append(f"profiles.{name} allows raw gh api; use github_read instead")
            for a in prof.get("agents", []):
                if a not in self.raw.get("agents", {}):
                    problems.append(f"profiles.{name}.agents names unknown agent '{a}'")
            problems += [f"profiles.{name}: {p}" for p in self.web_problems(name)]
            if prof.get("sandbox_readonly"):
                problems += [f"profiles.{name}: {p}" for p in self._readonly_sandbox_problems(prof)]
            elif self._is_self_development(prof):
                problems += [f"profiles.{name}: {p}" for p in self._sandboxed_profile_problems(prof)]
        for name, ws in self.raw.get('workspaces', {}).items():
            if ws.get('coordinated_writers'):
                for profile in ws.get('allowed_profiles', []):
                    problems += [f'workspaces.{name}: {p}' for p in self._coordinated_problems(ws, self.profile(profile))]
        unity_limits = {w.get('resources', {}).get('unity_batch') for w in self.raw.get('workspaces', {}).values()
                        if w.get('coordinated_writers')}
        if len(unity_limits) > 1:
            problems.append('coordinated workspaces must agree on the host unity_batch limit')
        problems += self._isolation_problems()
        digest = self.raw.get("knowledge", {}).get("digest", {})
        if digest.get("enabled"):
            try:
                self.validate_task(digest.get("agent", "claude"), digest.get("workspace", "force_hq"),
                                   digest.get("profile", "wiki_pr"))
            except (ValueError, KeyError) as error:
                problems.append(f"knowledge.digest: {error}")
        from . import budget
        problems += budget.check(self)
        return problems

    # Allow rules too broad for a sandboxed profile: Edit/Write outside the worktree. Any
    # command is fine (bare "Bash"): every command runs inside the sandbox, which is the
    # boundary, exactly as for Codex, whose sandboxed profiles never had a command list.
    BROAD_RULES = ("Edit", "Write", "NotebookEdit")

    SELF_DEV_MARKERS = ("sandbox_bash", "daemon_publishes", "protect_main", "scratch_state", "edit_scope")
    RUNS_CODE = ("Bash(python3 -m unittest", "Bash(python -m unittest", "Bash(python3 -m pytest", "Bash(pytest")
    # Echo's live state, relative to state_dir: never readable / never writable for them.
    REQUIRED_READ_DENIES = ("mcp_token", "voice-connector-url.txt")
    REQUIRED_WRITE_DENIES = ("echo.sqlite3*", "runs/**", "guard/**", "wiki-main/**", "mcp_token")

    def _is_self_development(self, prof: dict) -> bool:
        """The self-development contract (echo_dev) applies to any profile carrying one of
        its markers, and to any profile without the owner's approvals that runs tests
        (agent-written code); switching off sandbox_bash doesn't switch off the check."""
        if prof.get("sandbox_readonly"):
            return False   # writes nothing but temp folders: its own contract (_readonly_sandbox_problems)
        if any(prof.get(k) for k in self.SELF_DEV_MARKERS):
            return True
        return not prof.get("approvals") and any(   # any command at all, or the tests
            r in ("Bash", "Bash(*)") or r.startswith(self.RUNS_CODE) for r in prof.get("claude_allowed", []))

    def _sandboxed_profile_problems(self, prof: dict) -> list[str]:
        """A self-development profile (echo_dev) is the one place agents run their own code
        against Echo's repo; keep it from quietly gaining the owner's access."""
        out = []
        if not prof.get("sandbox_bash"):
            out.append("self-development profiles need sandbox_bash = true")
        state = self.state_dir
        reads = {str(p) for p in (expand(x) for x in prof.get("protected_reads", []))}
        writes = {str(p) for p in (expand(x) for x in prof.get("protected_paths", []))}
        missing = [f"protected_reads {state / x}" for x in self.REQUIRED_READ_DENIES if str(state / x) not in reads]
        missing += [f"protected_paths {state / x}" for x in self.REQUIRED_WRITE_DENIES if str(state / x) not in writes]
        if missing:
            out.append("missing protections for Echo's live state: " + ", ".join(missing))
        if prof.get("approvals"):
            out.append("sandboxed profiles must not use approvals (that is owner-parity access)")
        if prof.get("claude_permission_mode", "dontAsk") != "dontAsk":
            out.append("sandboxed profiles must run Claude in dontAsk mode")
        if prof.get("claude_mcp", "none") != "none":
            out.append("sandboxed profiles must not load MCP servers")
        if prof.get("codex_sandbox", "read-only") not in ("read-only", "workspace-write"):
            out.append("codex_sandbox must be read-only or workspace-write")
        if prof.get("edit_scope") != "workdir":
            out.append('sandboxed profiles need edit_scope = "workdir"')
        if prof.get("writable_knowledge"):
            out.append("sandboxed profiles must not write knowledge folders")
        if prof.get("sandbox_excluded"):
            # Anything run outside the sandbox can read protected files or start programs
            # (git --upload-pack, gh --body-file); publishing is the daemon's job instead.
            out.append("sandboxed profiles must not exclude commands from the sandbox: "
                       + ", ".join(prof["sandbox_excluded"]))
        broad = [r for r in prof.get("claude_allowed", []) if r in self.BROAD_RULES]
        if broad:
            out.append("allow rules too broad for a sandboxed profile: " + ", ".join(broad))
        out += self._sandbox_write_problems(prof)
        return out

    def _sandbox_write_problems(self, prof: dict) -> list[str]:
        """sandbox_write may name caches only: never Echo's state, a workspace, the owner's
        checkout or agent settings (or anything containing them)."""
        guarded = [self.state_dir, expand("~/.claude"), expand("~/.codex"), expand("~/.config/gh"),
                   expand("~/.ssh"), expand("~/Library/LaunchAgents"),
                   *(expand(w["path"]) for w in self.raw.get("workspaces", {}).values())]
        out = []
        for raw in prof.get("sandbox_write", []):
            path = str(expand(raw).resolve(strict=False)).rstrip("/")
            for g in guarded:
                g = str(g.resolve(strict=False)).rstrip("/")
                if path == g or path.startswith(g + "/") or g.startswith(path + "/"):
                    out.append(f"sandbox_write '{raw}' overlaps protected folder {g}")
        return out

    WEB_RULES = ("WebSearch", "WebFetch")

    def web_problems(self, name: str) -> list[str]:
        """Public web access (web_tools) is one switch, for read-only sandboxed research only:
        the provider's web tools run outside the command sandbox, so the profile must have
        nothing that writes, and independent reviews stay offline. In a sandboxed profile a
        WebFetch(domain:...) allow rule would also open that domain to every command (Claude
        Code adds such rules to the sandbox's network allowlist), so none may appear there or
        in the review profile. Checked by doctor (check), at every task admission and launch
        (launch_problems, through validate_task) and again by the adapters when they build a
        command line, resumes included."""
        prof = self.profile(name)
        review = name == self.raw.get("automerge", {}).get("review_profile", "read_only")
        out = []
        if prof.get("web_tools"):
            if not (prof.get("sandbox_bash") and prof.get("sandbox_readonly")):
                out.append("web_tools needs a read-only sandboxed profile (sandbox_readonly = true)")
            if review:
                out.append("the independent review profile must not have web_tools")
        if prof.get("sandbox_bash") or review:
            web = [r for r in [*prof.get("claude_allowed", []), *prof.get("sandbox_excluded", [])]
                   if r.split("(")[0] in self.WEB_RULES]
            if web:
                out.append("web tools are granted by web_tools only, never by allow rules: " + ", ".join(web))
        return out

    def _readonly_sandbox_problems(self, prof: dict) -> list[str]:
        """A read-only sandboxed profile (sandbox_readonly): both agents run any command in a
        sandbox that can write only temp folders (and sandbox_write caches), can't read
        credentials and has no network. It must have nothing that writes."""
        out = []
        if not prof.get("sandbox_bash"):
            out.append("sandbox_readonly needs sandbox_bash = true")
        for key in ("edit_scope", "daemon_publishes", "approvals", "writable_knowledge", "sandbox_excluded"):
            if prof.get(key):
                out.append(f"a read-only sandboxed profile must not set {key}")
        if prof.get("claude_permission_mode", "dontAsk") != "dontAsk":
            out.append("sandboxed profiles must run Claude in dontAsk mode")
        if prof.get("claude_mcp", "none") != "none":
            out.append("sandboxed profiles must not load MCP servers")
        if prof.get("codex_sandbox", "read-only") != "read-only":
            out.append('a read-only sandboxed profile needs codex_sandbox = "read-only"')
        writers = [r for r in prof.get("claude_allowed", []) if r.split("(")[0] in self.BROAD_RULES]
        if writers:
            out.append("a read-only sandboxed profile must not allow " + ", ".join(writers))
        state = self.state_dir
        reads = {str(expand(x)) for x in prof.get("protected_reads", [])}
        missing = [str(state / x) for x in self.REQUIRED_READ_DENIES if str(state / x) not in reads]
        if missing:
            out.append("missing protected_reads for Echo's live state: " + ", ".join(missing))
        return out + self._sandbox_write_problems(prof)

    def _coordinated_problems(self, ws, prof) -> list[str]:
        out = []
        if not prof.get('approvals') or not prof.get('exclusive', True) or ws.get('git_worktree') or ws.get('extra_dirs'):
            out.append('coordinated_writers requires a gated exclusive shared checkout without extra_dirs')
        out += staging_root_problems(ws)
        for name in ('main_project', 'publish'):
            if ws.get('resources', {}).get(name) != 1:
                out.append(f'coordinated_writers resource {name} must have one slot')
        # Host-wide count of simultaneous Unity batch runs, each in its own root's private
        # staging project. PR #103 (Dec 7, 2026) pinned this to exactly 1; the owner asked
        # (Dec 10/14, notes #468/#488, task #522) for it to be configurable again, as the
        # per-provider copies of PR #63 allowed two. Unity's one-editor-per-project rule
        # is kept by private staging per root plus one running step per root, not by this.
        slots = ws.get('resources', {}).get('unity_batch')
        if type(slots) is not int or slots < 1:
            out.append('unity_batch must be a whole number of host slots, at least 1')
        if type(ws.get('library_cleanup', False)) is not bool:
            out.append('library_cleanup must be true or false')
        settings = ws.get('writer_capacity', {})
        for key in ('min_free_disk_mb', 'max_load_per_cpu'):
            value = settings.get(key)
            if type(value) not in (int, float) or value <= 0:
                out.append(f'writer_capacity.{key} must be positive')
        return out

    def _isolation_problems(self) -> list[str]:
        """Workspaces running sandboxed or main-protected profiles must give each task its
        own git worktree and must not share a lock (or a profile) with other workspaces."""
        out = []
        workspaces = self.raw.get("workspaces", {})
        profiles = self.raw.get("profiles", {})
        isolated = {n for n, p in profiles.items() if not p.get("sandbox_readonly")   # writes nothing
                    and (p.get("sandbox_bash") or p.get("protect_main") or p.get("daemon_publishes"))}
        for name, ws in workspaces.items():
            mine = isolated & set(ws.get("allowed_profiles", []))
            if not mine:
                continue
            if not ws.get("git_worktree"):
                out.append(f"workspaces.{name} runs {', '.join(sorted(mine))} without git_worktree")
            if ws.get("extra_dirs"):  # --add-dir would make them writable to sandboxed code too
                out.append(f"workspaces.{name} runs {', '.join(sorted(mine))} with extra_dirs "
                           "(writable outside the task's worktree)")
            for other, ows in workspaces.items():
                if other == name:
                    continue
                if ows.get("lock") == ws.get("lock"):
                    out.append(f"workspaces.{name} shares its lock '{ws.get('lock')}' with workspaces.{other}")
                shared = mine & set(ows.get("allowed_profiles", []))
                if shared:
                    out.append(f"workspaces.{other} also allows {', '.join(sorted(shared))}")
        return out

    def validate_model(self, agent: str, model: str | None, effort: str | None) -> None:
        """Model and effort must be on the agent's allowlist, so a misheard
        'opus five point five' fails here instead of at the CLI."""
        a = self.agent(agent)
        if model and model not in a.get("models", []):
            raise ValueError(f"model '{model}' is not allowed for {agent}; choose from "
                             + ", ".join(a.get("models", [])))
        if effort and effort not in a.get("efforts", []):
            raise ValueError(f"effort '{effort}' is not allowed for {agent}; choose from "
                             + ", ".join(a.get("efforts", [])))

    def limits(self, profile: str) -> dict:
        """Per-profile default limits (timeout_seconds, max_turns), if the profile sets them.
        Only used without [budgets]; with it, budget.resolve sizes tasks instead."""
        p = self.profile(profile)
        return {k: p[k] for k in ("timeout_seconds", "max_turns") if k in p}

    def child_env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in set(self.daemon.get("scrub_env", []))}
        extra = [str(expand(p)) for p in self.daemon.get("extra_path", [])]
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "/usr/bin:/bin")])
        return env


def load(path: str | os.PathLike | None = None) -> Config:
    p = Path(path or os.environ.get("ECHO_CONFIG") or DEFAULT_CONFIG)
    with open(p, "rb") as f:
        raw = tomllib.load(f)
    # Tests point state_dir somewhere disposable without editing the file.
    if os.environ.get("ECHO_STATE_DIR"):
        raw["daemon"]["state_dir"] = os.environ["ECHO_STATE_DIR"]
    return Config(raw=raw, path=p)
