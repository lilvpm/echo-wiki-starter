"""One sandbox for both agents: in the read-only, wiki and Echo-development roles Claude and
Codex run any command inside a sandbox with the same limits, instead of Claude having a
command list and Codex an unrestricted read. Pure launch-shape and config-contract tests;
the sandboxes themselves were checked live (see daemon/README.md) and the Codex one has an
opt-in native test in test_codex_sandbox.py.

Run from the repo root:  python3 -m unittest discover -s daemon/tests -v
"""
import copy
import json
import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

DAEMON = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DAEMON))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from echo_daemon import adapters, codex_sandbox, config as config_mod, db, mcp_server  # noqa: E402
from test_daemon import make_config  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)


def task(agent="claude", profile="read_only", source="cli", **extra):
    return {"id": 1, "profile": profile, "agent": agent, "model": None, "effort": None, "resume_session": None,
            "max_turns": 5, "source": source, "phase": None, **extra}


def flag(cmd, name):
    """The values after a variadic flag, up to the next flag."""
    i = cmd.index(name) + 1
    out = []
    while i < len(cmd) and not cmd[i].startswith("--"):
        out.append(cmd[i]); i += 1
    return out


class ShippedSandboxTests(unittest.TestCase):
    """The shipped config, launched as the daemon would."""

    @classmethod
    def setUpClass(cls):
        cls.real = config_mod.load(config_mod.DEFAULT_CONFIG)
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.wt = Path(cls._tmp.name) / "worktrees" / "task-1"   # nothing here writes Echo's real state
        cls.wt.mkdir(parents=True)
        cls.ws = dict(cls.real.workspace("force_hq"), path=cls.wt, repo_path=config_mod.expand("~/Desktop/Force_HQ"))

    def claude(self, profile="read_only", **kw):
        import unittest.mock as mock
        with mock.patch.object(adapters, "cli_version", return_value="2.1.329 (Claude Code)"):
            cmd = adapters.ClaudeAdapter(self.real, self.real.agent("claude")).build(task(profile=profile, **kw), self.ws)
        return cmd, json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]

    def test_the_sandboxed_profiles_have_no_command_lists(self):
        self.assertEqual(self.real.check(), [])
        for name in ("read_only", "wiki_pr", "echo_dev"):
            prof = self.real.profile(name)
            self.assertTrue(prof["sandbox_bash"], name)
            self.assertIn("Bash", prof["claude_allowed"], name)
            self.assertFalse([r for r in prof["claude_allowed"] if r.startswith("Bash(")], name)
            self.assertEqual(prof.get("sandbox_excluded", []), [], name)
        self.assertTrue(self.real.profile("read_only")["sandbox_readonly"])
        for name in ("wiki_pr", "echo_dev"):
            self.assertFalse(self.real.profile(name).get("sandbox_readonly"), name)
        for workspace, ws in self.real.raw["workspaces"].items():
            for profile in ws["allowed_profiles"]:
                self.assertEqual(self.real.launch_problems(workspace, profile), [], (workspace, profile))

    def test_claude_read_only_runs_anything_and_can_write_only_scratch(self):
        cmd, sandbox = self.claude()
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "")
        self.assertEqual((cmd[cmd.index("--model") + 1], cmd[cmd.index("--effort") + 1]), ("opus[1m]", "high"))
        allowed = flag(cmd, "--allowedTools")
        self.assertIn("Bash", allowed)
        self.assertFalse([r for r in allowed if r.startswith(("Edit", "Write", "NotebookEdit"))])
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        fs = sandbox["filesystem"]
        self.assertIn(str(self.wt), fs["denyWrite"])                      # the working folder itself
        self.assertIn(str(self.ws["repo_path"]), fs["denyWrite"])         # and the owner's checkout
        self.assertIn(str(self.real.state_dir), fs["denyWrite"])          # and Echo's state, wherever it is
        # Scratch space: the same folders as under Codex, plus the configured caches.
        self.assertEqual(fs["allowWrite"], [*codex_sandbox.temp_folders(), str(config_mod.expand("~/.cache/qmd"))])
        codex_fs = self.codex()["filesystem"]
        self.assertEqual(sorted(fs["allowWrite"]), sorted(k for k, v in codex_fs.items() if v == "write"))
        state = self.real.state_dir
        for secret in (state / "mcp_token", config_mod.expand("~/.config/gh"), config_mod.expand("~/.codex")):
            self.assertIn(str(secret), fs["denyRead"])
        self.assertNotIn(str(self.real.db_path), fs["denyRead"])          # echo-inspect reads it
        # Only the read-only GitHub wrapper leaves the sandbox, and only as the whole command.
        self.assertEqual(sandbox["excludedCommands"], [f"{config_mod.github_read_command()} *"])
        self.assertIn(config_mod.github_read_rule(), allowed)

    def test_a_claude_review_cannot_read_the_authors_records(self):
        cmd, sandbox = self.claude(source="automerge-review")
        for path in (self.real.db_path, Path(str(self.real.db_path) + "-wal"), self.real.logs_dir,
                     config_mod.expand("~/.claude/projects")):          # task store, run logs, transcripts
            self.assertIn(str(path), sandbox["filesystem"]["denyRead"])
        ordinary = self.claude()[1]["filesystem"]["denyRead"]
        self.assertNotIn(str(config_mod.expand("~/.claude/projects")), ordinary)   # memory notes stay readable
        denied = flag(cmd, "--disallowedTools")
        self.assertIn(f"Read(/{self.real.db_path})", denied)
        self.assertFalse([r for r in flag(cmd, "--allowedTools") if "echo-inspect" in r])
        self.assertIn(str(self.wt), sandbox["filesystem"]["denyWrite"])

    def test_claude_writers_keep_their_worktree_and_nothing_leaves_the_sandbox(self):
        for profile in ("wiki_pr", "echo_dev"):
            cmd, sandbox = self.claude(profile=profile)
            fs = sandbox["filesystem"]
            self.assertNotIn(str(self.wt), fs["denyWrite"], profile)      # the worktree is theirs
            self.assertEqual(fs["denyWrite"], [str(self.real.state_dir / "images"), str(self.wt / ".git"),
                                             str(self.ws["repo_path"] / ".git")], profile)
            self.assertEqual(sandbox["excludedCommands"], [], profile)
            allowed = flag(cmd, "--allowedTools")
            self.assertIn("Bash", allowed)
            self.assertIn(f"Edit(/{self.wt}/**)", allowed)
            self.assertNotIn(str(self.real.db_path), fs["denyRead"], profile)

    def test_claude_scratch_folders_never_open_what_must_stay_closed(self):
        """A project, the owner's checkout or Echo's state inside a temp folder (as in tests):
        a read-only run denies them by name, in both spellings of the path; a writing run
        doesn't get that temp folder at all."""
        import tempfile
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            cfg = make_config(tmp)
            cfg.raw["profiles"]["read_only"].update(sandbox_bash=True, sandbox_readonly=True)
            cfg.raw["profiles"]["write"].update(sandbox_bash=True)
            ws = {"path": tmp / "work", "repo_path": tmp / "checkout", "extra_dirs": []}
            fs = adapters.sandbox_settings(cfg, "read_only", ws)["filesystem"]
            self.assertEqual(fs["allowWrite"], codex_sandbox.temp_folders())
            for folder in (ws["path"], ws["repo_path"], cfg.state_dir):
                for spelling in {str(folder), str(folder.resolve())}:
                    self.assertIn(spelling, fs["denyWrite"])
            writer = adapters.sandbox_settings(cfg, "write", ws)["filesystem"]
            holds = lambda f: (str(tmp.resolve()) + "/").startswith(str(Path(f).resolve()) + "/")
            self.assertFalse([f for f in writer["allowWrite"] if holds(f)])
            # Review #320 R1: the other way round. The daemon's temp folder lies inside Echo's
            # state or inside the owner's checkout (TMPDIR), also when named through a link.
            import unittest.mock as mock
            (tmp / "elsewhere").mkdir()
            cfg.raw["daemon"]["state_dir"] = str(tmp / "elsewhere" / "state")
            ws = {"path": tmp / "elsewhere" / "work", "repo_path": tmp / "elsewhere" / "checkout", "extra_dirs": []}
            for protected in (cfg.state_dir, ws["repo_path"]):
                nested = Path(protected) / "guard" / "tmp"
                nested.mkdir(parents=True)
                alias = tmp / "alias"
                alias.unlink(missing_ok=True)
                alias.symlink_to(nested)
                for spelled in (nested, alias):
                    with mock.patch.object(codex_sandbox.tempfile, "gettempdir", return_value=str(spelled)):
                        self.assertIn(str(spelled), codex_sandbox.temp_folders())
                        writer = adapters.sandbox_settings(cfg, "write", ws)["filesystem"]
                        under = lambda f: (str(Path(f).resolve()) + "/").startswith(str(Path(protected).resolve()) + "/")
                        self.assertFalse([f for f in writer["allowWrite"] if under(f) or holds(f)], spelled)
                        reader = adapters.sandbox_settings(cfg, "read_only", ws)["filesystem"]
                        self.assertIn(str(protected), reader["denyWrite"])      # denied by name: deny wins
        cmd, sandbox = self.claude(profile="echo_dev")                    # the shipped layout: all of them
        self.assertEqual(sandbox["filesystem"]["allowWrite"][:len(codex_sandbox.temp_folders())],
                         codex_sandbox.temp_folders())

    def codex(self, review=False):
        return codex_sandbox.settings(self.real, "read_only", self.ws, review=review)["permissions"]["echo_dev"]

    def test_codex_read_only_gets_the_same_sandbox(self):
        perms = self.codex()
        self.assertEqual(perms["extends"], ":read-only")
        fs = perms["filesystem"]
        for folder in codex_sandbox.temp_folders() + [str(config_mod.expand("~/.cache/qmd"))]:
            self.assertEqual(fs[folder], "write", folder)
        # The worktree here is inside a temp folder, which is writable as a whole: the project,
        # the owner's checkout and Echo's state are named read-only themselves (review #268 R1).
        self.assertTrue(any(str(self.wt.resolve()).startswith(t + "/") for t in codex_sandbox.temp_folders()))
        for folder in (self.wt, self.wt.resolve(), self.ws["repo_path"], self.real.state_dir):
            self.assertEqual(fs[str(folder)], "read", folder)
        state = self.real.state_dir
        for secret in (state / "mcp_token", state / "codex-homes", config_mod.expand("~/.config/gh")):
            self.assertEqual(fs[str(secret)], "deny", secret)             # was readable before
        self.assertNotIn(str(self.real.db_path), fs)
        self.assertEqual(perms["network"]["mode"], "limited")
        review = self.codex(review=True)["filesystem"]
        self.assertEqual((review[str(self.real.db_path)], review[str(self.real.logs_dir)],
                          review[str(config_mod.expand("~/.claude/projects"))]), ("deny", "deny", "deny"))

    def test_codex_read_only_launches_through_its_named_profile(self):
        import unittest.mock as mock
        tmp = Path(self._tmp.name) / "launch"
        tmp.mkdir()
        cfg = make_config(tmp)                              # a disposable state folder: prepare() writes there
        cfg.raw["profiles"]["read_only"].update(sandbox_bash=True, sandbox_readonly=True,
                                                protected_reads=[str(cfg.state_dir / "mcp_token")])
        agent = {"kind": "codex", "command": "codex", "default_model": "gpt-6-astra", "default_effort": "high",
                 "auth_home": str(tmp / "auth")}
        cfg.raw["agents"]["cx"] = agent
        ws = {"path": tmp / "work", "extra_dirs": []}
        ws["path"].mkdir()
        adapter = adapters.CodexAdapter(cfg, agent)
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
            cmd = adapter.build(task(agent="cx", source="automerge-review"), ws)
        self.assertIn("--strict-config", cmd)
        self.assertNotIn("--sandbox", cmd)
        self.assertFalse([c for c in cmd if "sandbox_mode" in c])
        config = (codex_sandbox.home_for(cfg, "read_only", ws, agent, review=True) / "config.toml").read_text()   # a review's own home
        self.assertIn('"extends" = ":read-only"', config)
        self.assertIn('memories = {"use_memories" = false, "generate_memories" = false}', config)
        self.assertIn(f'"{cfg.db_path}" = "deny"', config)
        self.assertEqual(adapter.expected(task(agent="cx"))["sandbox"], "read-only")
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
            adapter.build(task(agent="cx"), ws)             # an ordinary read-only task: the store is readable
        config = (codex_sandbox.home_for(cfg, "read_only", ws, agent) / "config.toml").read_text()
        self.assertNotIn(f'"{cfg.db_path}" = "deny"', config)
        self.assertNotIn("memories", config)
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.170.9"):
            with self.assertRaisesRegex(RuntimeError, "refusing to launch"):
                adapter.build(task(agent="cx"), ws)


class CodexRecordTests(unittest.TestCase):
    """What a finished Codex run is checked against (runner.model_mismatch compares
    sandbox_used with the profile's codex_sandbox)."""

    def used(self, **ctx):
        return adapters.CodexAdapter.sandbox_used(ctx)

    def entry(self, path, access="write", special=None):
        where = {"type": "special", "value": {"kind": special}} if special else {"type": "path", "path": path}
        return {"path": where, "access": access}

    def named(self, base, entries, cwd="/work/tree"):
        return self.used(cwd=cwd, sandbox_policy={"type": "workspace-write"},      # as Codex 0.171 records both
                         active_permission_profile={"id": "echo_dev", "extends": base},
                         permission_profile={"type": "managed", "file_system": {"type": "restricted", "entries": entries}})

    def test_named_profiles_are_read_from_the_base_they_extend(self):
        scratch = [self.entry("/private/tmp"), self.entry("/Users/x/.cache/qmd"), self.entry("/Users/x/.ssh", "deny"),
                   self.entry(None, "read", special="root")]
        self.assertEqual(self.named(":read-only", scratch), "read-only")           # recorded live on Dec 3, 2026
        self.assertEqual(self.named(":workspace", scratch + [self.entry(None, special="tmpdir")]), "workspace-write")

    def test_a_read_only_run_that_could_write_its_working_folder_is_not_read_only(self):
        for entries in ([self.entry("/work/tree")], [self.entry("/work")], [self.entry("/")],
                        [self.entry(None, special="project_roots")], [self.entry(None, special="tmpdir")]):
            self.assertEqual(self.named(":read-only", entries), "workspace-write", entries)
        self.assertEqual(self.named(":read-only", [self.entry("/work/tree-other")]), "read-only")
        self.assertEqual(self.named(":read-only", [self.entry("/private/tmp")], cwd=""), "workspace-write")

    def test_a_read_only_project_inside_a_writable_temp_folder_reads_as_read_only(self):
        """Review #273 R5: the most specific entry covering the working folder decides."""
        temp = self.entry("/private/tmp")
        self.assertEqual(self.named(":read-only", [temp], cwd="/private/tmp/project"), "workspace-write")
        for override in ("read", "deny"):
            entries = [temp, self.entry("/private/tmp/project", override)]
            self.assertEqual(self.named(":read-only", entries, cwd="/private/tmp/project"), "read-only", override)
            self.assertEqual(self.named(":read-only", entries, cwd="/private/tmp/project/sub"), "read-only")
            self.assertEqual(self.named(":read-only", list(reversed(entries)), cwd="/private/tmp/project"), "read-only")
        # a more specific write inside a read-only parent is still a writable working folder
        nested = [temp, self.entry("/private/tmp/project", "read"), self.entry("/private/tmp/project/sub")]
        self.assertEqual(self.named(":read-only", nested, cwd="/private/tmp/project/sub"), "workspace-write")
        self.assertEqual(self.named(":read-only", nested, cwd="/private/tmp/project"), "read-only")
        # the other spelling of the same folder (macOS: /tmp is /private/tmp)
        if os.path.realpath("/tmp") == "/private/tmp":
            self.assertEqual(self.named(":read-only", [self.entry("/tmp"), self.entry("/private/tmp/project", "read")],
                                        cwd="/tmp/project"), "read-only")
            self.assertEqual(self.named(":read-only", [self.entry("/tmp")], cwd="/private/tmp/project"), "workspace-write")

    def test_the_policy_echo_writes_for_a_temp_workspace_passes_the_post_run_check(self):
        """The real settings for a workspace inside a temp folder, recorded as Codex records
        them, through CodexAdapter.session_settings and Daemon.model_mismatch."""
        from echo_daemon.runner import Daemon
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            cfg.raw["profiles"]["read_only"].update(sandbox_bash=True, sandbox_readonly=True)
            agent = {"kind": "codex", "command": "codex", "models": ["m"], "efforts": ["high"], "default_model": "m",
                     "default_effort": "high", "sessions_dir": str(Path(tmp) / "none")}
            cfg.raw["agents"]["cx"] = agent
            ws = cfg.workspace("ws")                         # lives inside the temp folder
            d = Daemon(cfg)
            self.addCleanup(d.conn.close)
            tid = db.create_task(d.conn, objective="look", agent="cx", workspace="ws", profile="read_only",
                                 max_attempts=1, timeout_seconds=30)
            adapter = adapters.CodexAdapter(cfg, agent)

            def recorded(fs, sid):
                entries = [{"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"},
                           *({"path": {"type": "path", "path": p}, "access": a} for p, a in fs.items())]
                ctx = {"cwd": str(ws["path"]), "model": "m", "effort": "high",
                       "sandbox_policy": {"type": "workspace-write"},
                       "active_permission_profile": {"id": "echo_dev", "extends": ":read-only"},
                       "permission_profile": {"type": "managed", "file_system": {"type": "restricted", "entries": entries}}}
                folder = codex_sandbox.prepare(cfg, "read_only", ws, agent) / "sessions" / "2026" / "12" / "03"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"rollout-2026-12-03T21-00-00-{sid}.jsonl").write_text(
                    json.dumps({"type": "turn_context", "payload": ctx}) + "\n")
                return adapters.RunOutcome(session_id=sid, stats=adapter.session_settings(sid))

            fs = codex_sandbox.settings(cfg, "read_only", ws)["permissions"]["echo_dev"]["filesystem"]
            self.assertEqual(fs[str(ws["path"])], "read")
            good = recorded(fs, "01a23eb0-0000-7382-8823-30e2b2d18ef6")
            self.assertEqual(good.stats["sandbox_used"], "read-only")
            self.assertEqual(d.model_mismatch(db.get(d.conn, tid), adapter, good), [])
            writable = {k: v for k, v in fs.items() if k not in (str(ws["path"]), str(ws["path"].resolve()))}
            bad = recorded(writable, "01a23eb0-1111-7382-8823-30e2b2d18ef6")      # the project inherits temp's write
            self.assertEqual(d.model_mismatch(db.get(d.conn, tid), adapter, bad),
                             ["Codex ran with sandbox 'workspace-write', not 'read-only'"])

    def test_plain_sandbox_modes_keep_their_own_record(self):
        self.assertEqual(self.used(sandbox_policy={"type": "read-only"}, active_permission_profile=None), "read-only")
        self.assertEqual(self.used(sandbox_policy={"type": "danger-full-access"}), "danger-full-access")
        self.assertIsNone(self.used())


class SharedHomeTests(unittest.TestCase):
    """Read-only Codex tasks in a workspace without worktrees share one daemon-owned home
    (review #268 R2 and R3)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg = make_config(self.tmp)
        self.cfg.raw["profiles"]["read_only"].update(sandbox_bash=True, sandbox_readonly=True)
        (self.tmp / "auth").mkdir()
        (self.tmp / "auth" / "auth.json").write_text("{}")
        self.legacy = self.tmp / "owner-sessions"
        self.agent = {"kind": "codex", "command": "codex", "default_model": "gpt-6-astra", "default_effort": "high",
                      "auth_home": str(self.tmp / "auth"), "sessions_dir": str(self.legacy)}
        self.cfg.raw["agents"]["cx"] = self.agent
        self.ws = self.cfg.workspace("ws")
        self.home = codex_sandbox.home_for(self.cfg, "read_only", self.ws, self.agent)

    def test_concurrent_launches_never_see_or_leave_a_broken_home(self):
        import threading
        errors, seen = [], []
        stop = threading.Event()

        def launch(review):
            try:
                for _ in range(40):
                    codex_sandbox.prepare(self.cfg, "read_only", self.ws, self.agent, review=review)
            except Exception as e:   # noqa: BLE001 - the test reports it
                errors.append(e)

        def read():
            while not stop.is_set():
                try:
                    text = (self.home / "config.toml").read_text()
                except FileNotFoundError:
                    continue
                seen.append(text.startswith("default_permissions") and text.rstrip().endswith("}")
                            and "permissions = " in text)
        reader = threading.Thread(target=read)
        reader.start()
        workers = [threading.Thread(target=launch, args=(i % 2 == 1,)) for i in range(6)]
        [w.start() for w in workers]
        [w.join() for w in workers]
        stop.set()
        reader.join()
        self.assertEqual(errors, [])
        self.assertTrue(seen and all(seen))                       # never a half-written config
        self.assertTrue((self.home / "auth.json").is_symlink())
        self.assertEqual([f.name for f in self.home.iterdir() if f.name.endswith(".tmp")], [])

    def test_a_review_and_an_ordinary_task_in_one_folder_never_share_a_policy(self):
        """Review #273 R6: launches that share a home share its config, so a review (which
        may not read the author's records) gets a home of its own. Overlapping launches each
        keep their policy, and each CLI is pointed at its own home."""
        import threading
        import unittest.mock as mock
        from echo_daemon.runner import Daemon
        review_home = codex_sandbox.home_for(self.cfg, "read_only", self.ws, self.agent, review=True)
        self.assertNotEqual(review_home, self.home)
        self.assertEqual(review_home, codex_sandbox.home_for(self.cfg, "read_only", self.ws, self.agent, review=True))   # stable
        threads = [threading.Thread(target=lambda r=r: [codex_sandbox.prepare(self.cfg, "read_only", self.ws, self.agent,
                                                                              review=r) for _ in range(30)])
                   for r in (True, False, True, False)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        store = f'"{self.cfg.db_path}" = "deny"'
        ordinary, review = (self.home / "config.toml").read_text(), (review_home / "config.toml").read_text()
        self.assertIn(store, review)
        self.assertIn("memories", review)
        self.assertNotIn(store, ordinary)
        self.assertNotIn("memories", ordinary)
        # ... and the daemon hands each launch the home that holds its policy.
        d = Daemon(self.cfg)
        self.addCleanup(d.conn.close)
        launched = {}

        class Stop(Exception):
            pass

        def popen(cmd, **kw):
            # Helper processes also inherit CODEX_HOME inside a Codex task.
            # Identify the actual CLI, not an environment variable shared by qmd.
            if cmd[0] != self.agent['command']:
                raise OSError("not the agent launch (the wiki search, which is absent here)")
            launched[kw["env"]["CODEX_HOME"]] = cmd
            raise Stop()
        for source in ("cli", "automerge-review"):
            tid = db.create_task(d.conn, objective="look", agent="cx", workspace="ws", profile="read_only",
                                 max_attempts=1, timeout_seconds=30, source=source)
            with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"), \
                    mock.patch("echo_daemon.runner.subprocess.Popen", side_effect=popen):
                with self.assertRaises(Stop):
                    d.launch(db.get(d.conn, tid), self.cfg.workspace("ws"))
        self.assertEqual(set(launched), {str(self.home), str(review_home)})
        sid = "01a23eb0-2222-7382-8823-30e2b2d18ef6"
        mine = self.session(review_home / "sessions", sid)
        from echo_daemon import reviewer_routing
        row = {"profile": "read_only", "workspace": "ws", "agent": "cx", "workdir": None}
        self.assertEqual(reviewer_routing.rollout_paths(dict(row, source="automerge-review"), self.cfg, sid), [mine])
        self.assertEqual(reviewer_routing.rollout_paths(dict(row, source="cli"), self.cfg, sid), [])

    def test_a_home_is_named_after_its_policy_so_no_two_policies_ever_share_one(self):
        """Review #277 R6: two workspace entries for one folder, each with its own read-only
        profile (different protected_reads), passed every check and shared a config. A home is
        now named after the whole configuration a launch gets, so its config never changes."""
        import threading
        raw = self.cfg.raw
        secret_a, secret_b = self.tmp / "secret-a", self.tmp / "secret-b"
        raw["profiles"]["read_only"]["protected_reads"] = [str(secret_a)]
        raw["profiles"]["reader"].update(sandbox_bash=True, sandbox_readonly=True, protected_reads=[str(secret_b)])
        raw["workspaces"]["alias"] = dict(raw["workspaces"]["ws"], allowed_profiles=["reader"])
        raw["workspaces"]["ws"]["allowed_profiles"] = ["read_only"]
        ws, alias = self.cfg.workspace("ws"), self.cfg.workspace("alias")
        self.assertEqual(Path(ws["path"]).resolve(), Path(alias["path"]).resolve())     # one folder
        launches = [("read_only", ws, False), ("reader", alias, False), ("read_only", ws, True), ("reader", ws, False)]
        homes = [codex_sandbox.home_for(self.cfg, p, w, self.agent, review=r) for p, w, r in launches]
        self.assertEqual(len(set(homes[:3])), 3)                 # each policy its own home
        self.assertEqual(homes[1], homes[3])                     # the same policy, however the folder is named
        threads = [threading.Thread(target=lambda p=p, w=w, r=r: [
            codex_sandbox.prepare(self.cfg, p, w, self.agent, review=r) for _ in range(30)]) for p, w, r in launches * 2]
        [t.start() for t in threads]
        [t.join() for t in threads]
        a, b = ((h / "config.toml").read_text() for h in homes[:2])
        self.assertIn(f'"{secret_a}" = "deny"', a)               # interleaved launches: each kept its denial
        self.assertNotIn(str(secret_b), a)
        self.assertIn(f'"{secret_b}" = "deny"', b)
        self.assertNotIn(str(secret_a), b)
        for (p, w, r), home in zip(launches, homes):             # a home's config is a function of its name
            text = (home / "config.toml").read_text()
            self.assertEqual(text, codex_sandbox.config_text(self.cfg, p, w, self.agent, review=r))
            self.assertEqual(home, codex_sandbox._home(self.cfg, w, r, text))
        raw["profiles"]["read_only"]["protected_reads"] = [str(secret_a), str(secret_b)]   # the policy changes
        self.assertNotEqual(codex_sandbox.home_for(self.cfg, "read_only", ws, self.agent), homes[0])
        self.assertNotIn(str(secret_b), (homes[0] / "config.toml").read_text())             # the old home: untouched

    def test_a_conversation_follows_its_folder_when_the_policy_and_so_the_home_changes(self):
        """A session recorded in an earlier home of the same folder (before a policy change,
        or before homes were named after policies) is resumed; a review's and another
        folder's sessions are not."""
        import hashlib
        import unittest.mock as mock
        from echo_daemon import reviewer_routing
        sid, rev, far = (f"01a23eb0-{n}-7382-8823-30e2b2d18ef6" for n in ("aaaa", "bbbb", "cccc"))
        folder = str(Path(self.ws["path"]).resolve())
        first = self.cfg.state_dir / "codex-homes" / hashlib.sha256(folder.encode()).hexdigest()[:24]   # unmarked
        self.session(first / "sessions", sid, "from the first home\n")
        review_home = codex_sandbox.prepare(self.cfg, "read_only", self.ws, self.agent, review=True)
        self.session(review_home / "sessions", rev, "a review\n")
        (self.tmp / "elsewhere").mkdir()
        elsewhere = codex_sandbox.prepare(self.cfg, "read_only", dict(self.ws, path=self.tmp / "elsewhere"), self.agent)
        self.session(elsewhere / "sessions", far, "another folder\n")
        broken = self.cfg.state_dir / "codex-homes" / "broken"
        self.session(broken / "sessions", far)
        (broken / codex_sandbox.MARKER).write_text("not json")
        adapter = adapters.CodexAdapter(self.cfg, self.agent)
        row = {"profile": "read_only", "workspace": "ws", "agent": "cx", "workdir": None}
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
            for session in (sid, rev, far):
                adapter.build(task(agent="cx", resume_session=session), self.ws)
        here = lambda s: [f.read_text() for f in codex_sandbox.session_files(self.home / "sessions", s)]
        self.assertEqual((here(sid), here(rev), here(far)), (["from the first home\n"], [], []))
        self.assertEqual(reviewer_routing.rollout_paths(dict(row, source="cli"), self.cfg, rev), [])
        self.assertEqual(reviewer_routing.rollout_paths(dict(row, source="cli"), self.cfg, far), [])
        self.cfg.raw["profiles"]["read_only"]["protected_reads"] = [str(self.tmp / "new-secret")]   # policy change
        moved = codex_sandbox.home_for(self.cfg, "read_only", self.ws, self.agent)
        self.assertNotEqual(moved, self.home)
        codex_sandbox.session_files(self.home / "sessions", sid)[0].write_text("continued in the second home\n")
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
            adapter.build(task(agent="cx", resume_session=sid), self.ws)
        newest = codex_sandbox.session_files(moved / "sessions", sid)
        self.assertEqual([f.read_text() for f in newest], ["continued in the second home\n"])     # the newest record
        self.assertEqual(reviewer_routing.rollout_paths(dict(row, source="cli"), self.cfg, sid)[-1], newest[0])

    def test_a_conversation_survives_a_policy_change_and_its_reversal(self):
        """Review #280 R8: run under policy A, change to B and continue there, change back to
        A. A's home still holds its old copy: the launch must resume the conversation as B
        left it, not that stale transcript. A restart in between changes nothing."""
        import os
        import unittest.mock as mock
        from echo_daemon import reviewer_routing
        sid = "01a23eb0-dddd-7382-8823-30e2b2d18ef6"
        prof = self.cfg.raw["profiles"]["read_only"]
        row = {"profile": "read_only", "workspace": "ws", "agent": "cx", "workdir": None, "source": "cli"}
        clock = [1_800_000_000]

        def launch_and_talk(turn):
            """One resumed run: the adapter prepares the home, then the CLI appends a turn."""
            adapter = adapters.CodexAdapter(self.cfg, self.agent)        # a fresh one: as after a restart
            with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
                adapter.build(task(agent="cx", resume_session=sid), self.ws)
            home = adapter.home(task(agent="cx"), self.ws)
            record = codex_sandbox.session_files(home / "sessions", sid)[0]
            record.write_text(record.read_text() + turn + "\n")
            clock[0] += 60
            os.utime(record, (clock[0], clock[0]))
            return home, record.read_text()

        first = self.session(self.home / "sessions", sid, "turn 1 under A\n")
        os.utime(first, (clock[0], clock[0]))
        codex_sandbox.prepare(self.cfg, "read_only", self.ws, self.agent)
        home_a, text = launch_and_talk("turn 2 under A")
        self.assertEqual((home_a, text), (self.home, "turn 1 under A\nturn 2 under A\n"))
        prof["protected_reads"] = [str(self.tmp / "new-secret")]                      # policy B
        home_b, text = launch_and_talk("turn 3 under B")
        self.assertNotEqual(home_b, home_a)
        self.assertEqual(text, "turn 1 under A\nturn 2 under A\nturn 3 under B\n")
        home_b, text = launch_and_talk("turn 4 under B")
        prof.pop("protected_reads")                                                   # back to A
        home, text = launch_and_talk("turn 5 under A")
        self.assertEqual(home, home_a)
        self.assertEqual(text.splitlines(), ["turn 1 under A", "turn 2 under A", "turn 3 under B",
                                             "turn 4 under B", "turn 5 under A"])     # nothing lost
        self.assertEqual(reviewer_routing.rollout_paths(row, self.cfg, sid)[-1].read_text(), text)
        self.assertEqual([f.name for f in home_a.rglob("*.tmp")], [])
        home, again = launch_and_talk("turn 6 under A")                               # its own record is newest:
        self.assertEqual(again, text + "turn 6 under A\n")                            # kept, not copied over

    def session(self, root, sid, text="{}\n"):
        folder = Path(root) / "2026" / "12" / "01"
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"rollout-2026-12-01T10-00-00-{sid}.jsonl"
        f.write_text(text)
        return f

    def test_a_conversation_from_before_the_sandbox_can_still_be_resumed(self):
        import unittest.mock as mock
        from echo_daemon import reviewer_routing
        sid, other = "01a23eb0-c621-7382-8823-30e2b2d18ef6", "01a23eb0-ffff-7382-8823-30e2b2d18ef6"
        old = self.session(self.legacy, sid, '{"type": "session_meta"}\n')
        self.session(self.legacy, other)
        row = {"profile": "read_only", "workspace": "ws", "agent": "cx", "workdir": None}
        self.assertEqual(reviewer_routing.rollout_paths(row, self.cfg, sid), [old])     # telemetry: still found
        adapter = adapters.CodexAdapter(self.cfg, self.agent)
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
            cmd = adapter.build(task(agent="cx", resume_session=sid), self.ws)
        self.assertEqual(cmd[-3:], ["resume", sid, "-"])
        mine = codex_sandbox.session_files(self.home / "sessions", sid)
        self.assertEqual([f.read_text() for f in mine], ['{"type": "session_meta"}\n'])   # that session, copied
        self.assertEqual(codex_sandbox.session_files(self.home / "sessions", other), [])     # and no other
        self.assertTrue(old.exists())                                                       # the owner's stays
        self.assertEqual(reviewer_routing.rollout_paths(row, self.cfg, sid), mine)          # now the isolated one
        mine[0].write_text("continued here\n")
        with mock.patch.object(adapters, "cli_version", return_value="codex-cli 0.171.0"):
            adapter.build(task(agent="cx", resume_session=sid), self.ws)
        self.assertEqual(mine[0].read_text(), "continued here\n")                          # never copied over again
        for bad in ("../../etc/passwd", "*", "", None):
            codex_sandbox.adopt_session(self.cfg, "read_only", self.ws, self.agent, bad)
            self.assertEqual(codex_sandbox.session_files(self.legacy, bad), [])
        self.assertEqual(len(list((self.home / "sessions").rglob("*.jsonl"))), 1)


class SessionLookupTests(unittest.TestCase):
    def test_quota_telemetry_is_found_for_a_sandboxed_run_without_a_worktree(self):
        """A read-only Codex task in a workspace without worktrees (the Force project) runs in
        the workspace folder itself; its session file is in that folder's daemon-owned home."""
        from echo_daemon import reviewer_routing
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(Path(tmp))
            cfg.raw["profiles"]["read_only"].update(sandbox_bash=True, sandbox_readonly=True)
            ws = cfg.workspace("ws")
            session = "01a23eb0-c621-7382-8823-30e2b2d18ef6"
            agent = cfg.agent("fake")
            folder = codex_sandbox.prepare(cfg, "read_only", ws, agent) / "sessions" / "2026" / "12" / "03"
            folder.mkdir(parents=True)
            rollout = folder / f"rollout-2026-12-03T20-35-02-{session}.jsonl"
            rollout.write_text("{}\n")
            row = {"profile": "read_only", "workspace": "ws", "agent": "fake", "workdir": None}
            self.assertEqual(reviewer_routing.rollout_paths(row, cfg, session), [rollout])
            wt = Path(tmp) / "worktrees" / "task-9"
            wt.mkdir(parents=True)
            self.assertEqual(reviewer_routing.rollout_paths(dict(row, workdir=str(wt)), cfg, session), [])


class ContractTests(unittest.TestCase):
    """Config.check for the read-only sandbox, and for commands without one."""

    def setUp(self):
        self.real = config_mod.load(config_mod.DEFAULT_CONFIG)

    def problems(self, mutate):
        raw = copy.deepcopy(self.real.raw)
        mutate(raw)
        return " | ".join(config_mod.Config(raw=raw, path=self.real.path).check())

    def test_a_read_only_sandbox_may_hold_nothing_that_writes(self):
        ro = lambda raw: raw["profiles"]["read_only"]
        cases = {
            "sandbox_readonly needs sandbox_bash": lambda r: ro(r).update(sandbox_bash=False),
            "must not set edit_scope": lambda r: ro(r).update(edit_scope="workdir"),
            "must not set daemon_publishes": lambda r: ro(r).update(daemon_publishes=True),
            "must not set approvals": lambda r: ro(r).update(approvals=True),
            "must not set writable_knowledge": lambda r: ro(r).update(writable_knowledge=["force"]),
            "must not set sandbox_excluded": lambda r: ro(r).update(sandbox_excluded=["curl *"]),
            "dontAsk": lambda r: ro(r).update(claude_permission_mode="bypassPermissions"),
            "MCP": lambda r: ro(r).update(claude_mcp="owner"),
            'needs codex_sandbox = "read-only"': lambda r: ro(r).update(codex_sandbox="workspace-write"),
            "must not allow Edit": lambda r: ro(r)["claude_allowed"].append("Edit"),
            "must not allow Write(/tmp/**)": lambda r: ro(r)["claude_allowed"].append("Write(/tmp/**)"),
            "missing protected_reads": lambda r: ro(r).update(protected_reads=[]),
            "sandbox_write '~/Library/Application Support/Echo/runs' overlaps": lambda r: ro(r).update(
                sandbox_write=["~/Library/Application Support/Echo/runs"]),
            "sandbox_write '~/Desktop/Unity' overlaps": lambda r: ro(r).update(sandbox_write=["~/Desktop/Unity"]),
        }
        for expect, mutate in cases.items():
            with self.subTest(expect):
                self.assertIn(expect, self.problems(mutate))

    def test_any_command_without_a_sandbox_is_refused(self):
        def plain(raw):   # the old shape plus bare Bash: no sandbox to hold it
            ro = raw["profiles"]["read_only"]
            ro.pop("sandbox_readonly"); ro.pop("sandbox_bash")
        self.assertIn("profiles.read_only: self-development profiles need sandbox_bash = true", self.problems(plain))

        def launch(raw):
            plain(raw)
            return config_mod.Config(raw=raw, path=self.real.path)
        raw = copy.deepcopy(self.real.raw)
        with self.assertRaisesRegex(ValueError, "refusing 'read_only'"):
            launch(raw).validate_task("claude", "force_hq", "read_only")

    def test_read_only_stays_usable_in_every_workspace_that_had_it(self):
        # It writes nothing, so the writers' isolation rules (own worktree, own lock, one
        # workspace) don't apply to it; they still apply to wiki_pr and echo_dev.
        self.assertEqual(self.real._isolation_problems(), [])
        for workspace in ("force_hq", "force_readonly"):
            self.real.validate_task("claude", workspace, "read_only")
            self.real.validate_task("codex", workspace, "read_only")
        self.assertIn("workspaces.force_hq also allows echo_dev", self.problems(
            lambda r: r["workspaces"]["force_hq"]["allowed_profiles"].append("echo_dev")))


class AskEitherAgentTests(unittest.TestCase):
    """ask_claude can be answered by Codex too: the read-only role is the same for both."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = make_config(Path(self._tmp.name))
        r = self.cfg.raw
        r["agents"]["other"] = dict(r["agents"]["fake"], models=["big"])
        self.v = r["mcp"]["voice"]
        self.v.update(agents=["fake", "other"], consult_wait_seconds=0, max_active=5)
        self.tools = mcp_server.Tools(self.cfg)

    def asked(self, **kw):
        conv = json.loads(self.tools.ask_claude("how does it work?", **kw))["conversation"]
        with closing(db.connect(self.cfg.db_path)) as conn:
            return conv, db.latest_in_chain(conn, conv)

    def test_default_agent_and_an_explicit_one(self):
        self.assertEqual(self.asked()[1]["agent"], "fake")              # consult_agent
        conv, t = self.asked(agent="other", model="big")
        self.assertEqual((t["agent"], t["profile"], t["source"], t["model"]), ("other", "read_only", "voice-consult", "big"))
        with closing(db.connect(self.cfg.db_path)) as conn:              # a follow-up stays with that agent
            conn.execute("UPDATE tasks SET status='done', session_id='s' WHERE id=?", (conv,))
        _, follow = self.asked(conversation=conv, agent="fake")
        self.assertEqual((follow["agent"], follow["parent_id"]), ("other", conv))

    def test_models_and_agents_are_checked_for_the_agent_that_answers(self):
        with self.assertRaisesRegex(ValueError, "model 'big' is not allowed for fake"):
            self.tools.ask_claude("q", model="big")
        with self.assertRaisesRegex(ValueError, "model 'fast' is not allowed for other"):
            self.tools.ask_claude("q", agent="other", model="fast")
        with self.assertRaisesRegex(ValueError, "agent 'nobody' is not allowed by voice"):
            self.tools.ask_claude("q", agent="nobody")
        self.v["agents"] = ["fake"]
        with self.assertRaisesRegex(ValueError, "agent 'other' is not allowed by voice"):
            self.tools.ask_claude("q", agent="other")
        props = next(t for t in mcp_server.TOOLS if t["name"] == "ask_claude")["inputSchema"]["properties"]
        self.assertEqual(props["agent"]["enum"], ["claude", "codex"])

    def test_a_follow_up_cannot_bring_back_an_agent_voice_may_no_longer_use(self):
        """Review #268 R4: the conversation's own agent is the one that must be allowed."""
        self.v["agents"] = ["fake", "other"]
        conv, _ = self.asked(agent="other")
        with closing(db.connect(self.cfg.db_path)) as conn:
            conn.execute("UPDATE tasks SET status='done', session_id='s' WHERE id=?", (conv,))
            before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        self.v["agents"] = ["fake"]                      # the owner turns that agent off for voice
        for kw in ({}, {"agent": "fake"}, {"agent": "other"}):
            with self.assertRaisesRegex(ValueError, "agent 'other' is not allowed by voice"):
                self.tools.ask_claude("and then?", conversation=conv, **kw)
        with closing(db.connect(self.cfg.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before)
        self.v["agents"] = ["fake", "other"]
        self.assertEqual(self.asked(conversation=conv)[1]["agent"], "other")

    def test_a_reply_cannot_bring_back_an_agent_voice_may_no_longer_use(self):
        """Review #273 R7: reply_to_echo_task runs the conversation's agent too."""
        conv, _ = self.asked(agent="other")
        with closing(db.connect(self.cfg.db_path)) as conn:
            conn.execute("UPDATE tasks SET status='needs_decision', session_id='s', hold='safety stop' WHERE id=?", (conv,))
            before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        self.v["agents"] = ["fake"]
        with self.assertRaisesRegex(ValueError, "runs on 'other', which voice may not use"):
            self.tools.reply_to_echo_task(conv, "carry on")
        with closing(db.connect(self.cfg.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before)   # nothing queued
            self.assertEqual(db.get(conn, conv)["hold"], "safety stop")                         # no stop cleared
        self.v["agents"] = ["fake", "other"]
        self.assertIn("queued", json.loads(self.tools.reply_to_echo_task(conv, "carry on")))
        # the consult agent itself is always usable for its conversations
        self.v.update(agents=["other"], consult_agent="fake")
        mine, _ = self.asked()
        with closing(db.connect(self.cfg.db_path)) as conn:
            conn.execute("UPDATE tasks SET status='done', session_id='s' WHERE id=?", (mine,))
        self.assertIn("queued", json.loads(self.tools.reply_to_echo_task(mine, "one more thing")))

    def test_the_consult_agent_is_no_way_to_resume_its_other_tasks(self):
        """Review #277 R7: with agents=['other'] and consult_agent='fake', voice can't start a
        'fake' task; a reply must not resume one or clear its safety stop either."""
        self.v.update(agents=["other"], consult_agent="fake")
        with closing(db.connect(self.cfg.db_path)) as conn:
            ws, profile = self.v["allowed"][0].split(":")
            rows = {}
            for source, prof in (("voice", profile), ("cli", profile), ("voice-consult", "write")):
                rows[source] = db.create_task(conn, objective="work", agent="fake", workspace=ws, profile=prof,
                                              max_attempts=1, timeout_seconds=30, source=source)
                conn.execute("UPDATE tasks SET status='needs_decision', session_id='s', hold='safety stop' "
                             "WHERE id=?", (rows[source],))
            before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        self.v["allowed"] = [*self.v["allowed"], f"{ws}:write"]
        for source, tid in rows.items():                 # not a read-only consultation: refused
            with self.assertRaisesRegex(ValueError, "runs on 'fake', which voice may not use", msg=source):
                self.tools.reply_to_echo_task(tid, "carry on")
        with closing(db.connect(self.cfg.db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], before)
            self.assertEqual({db.get(conn, t)["hold"] for t in rows.values()}, {"safety stop"})


if __name__ == "__main__":
    unittest.main()
