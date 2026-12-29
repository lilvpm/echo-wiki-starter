"""Public web research (profile web_research, switch web_tools): the provider's own web tools for
read-only research, commands still offline, reviews and consults still offline (task #448)."""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from echo_daemon import adapters, codex_sandbox, config as config_mod, context, mcp_server  # noqa: E402
from test_sandbox_parity import flag, task  # noqa: E402

os.environ.pop("ECHO_STATE_DIR", None)


class ShippedWebResearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real = config_mod.load(config_mod.DEFAULT_CONFIG)
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.wt = Path(cls._tmp.name) / "worktrees" / "task-1"
        cls.wt.mkdir(parents=True)
        cls.ws = dict(cls.real.workspace("force_hq"), path=cls.wt, repo_path=config_mod.expand("~/Desktop/Force_HQ"))

    def claude(self, profile="web_research", **kw):
        with mock.patch.object(adapters, "cli_version", return_value="2.1.329 (Claude Code)"):
            cmd = adapters.ClaudeAdapter(self.real, self.real.agent("claude")).build(task(profile=profile, **kw), self.ws)
        return cmd, json.loads(cmd[cmd.index("--settings") + 1])["sandbox"]

    def test_the_shipped_profile_is_read_only_research_with_web_tools(self):
        self.assertEqual(self.real.check(), [])
        web, ro = self.real.profile("web_research"), self.real.profile("read_only")
        self.assertTrue(web["web_tools"] and web["sandbox_bash"] and web["sandbox_readonly"])
        self.assertEqual(web["codex_sandbox"], "read-only")
        self.assertFalse(web.get("exclusive", True))
        # Everything but the switch, its description and its budget matches read_only.
        same = lambda p: {k: v for k, v in p.items() if k not in ("web_tools", "description", "budget")}
        self.assertEqual(same(web), same(ro))
        # Reviews and consults stay offline.
        self.assertFalse(ro.get("web_tools"))
        review_profile = self.real.raw["automerge"].get("review_profile", "read_only")
        self.assertFalse(self.real.profile(review_profile).get("web_tools"))
        for workspace in ("force_hq", "force_readonly"):
            self.assertIn("web_research", self.real.workspace(workspace)["allowed_profiles"])
            self.assertEqual(self.real.launch_problems(workspace, "web_research"), [])
            self.assertIn(f"{workspace}:web_research", self.real.raw["mcp"]["voice"]["allowed"])
            for agent in ("claude", "codex"):
                self.real.validate_task(agent, workspace, "web_research")
        for workspace in ("force_dev", "echo_infra"):
            self.assertNotIn("web_research", self.real.workspace(workspace)["allowed_profiles"])

    def test_claude_gets_server_side_search_and_an_unchanged_offline_command_sandbox(self):
        cmd, sandbox = self.claude()
        allowed, denied = flag(cmd, "--allowedTools"), flag(cmd, "--disallowedTools")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("WebSearch", allowed)
        # Review #451 R2: WebFetch connects from this Mac without checking the resolved address,
        # so it is never allowed and explicitly denied.
        self.assertFalse([r for r in allowed if r.startswith("WebFetch")])
        self.assertIn("WebFetch", denied)
        self.assertNotIn("WebSearch", denied)
        # A WebFetch(domain:...) allow rule would join the sandbox's network allowlist.
        self.assertFalse([r for r in allowed if "domain:" in r])
        self.assertFalse([r for r in allowed if r.startswith(("Edit", "Write", "NotebookEdit"))])
        # The command sandbox is read_only's, byte for byte: no network beyond local ports.
        self.assertEqual(sandbox, self.claude("read_only")[1])
        self.assertEqual(sandbox["network"], {"allowLocalBinding": True})
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        for secret in (self.real.state_dir / "mcp_token", config_mod.expand("~/.ssh"), config_mod.expand("~/.codex")):
            self.assertIn(str(secret), sandbox["filesystem"]["denyRead"])

    def test_no_sandboxed_claude_launch_ever_gets_webfetch(self):
        for profile in ("read_only", "web_research", "wiki_pr", "echo_dev"):
            for source in ("cli", "automerge-review"):
                cmd, _ = self.claude(profile, source=source)
                self.assertFalse([r for r in flag(cmd, "--allowedTools") if r.startswith("WebFetch")], (profile, source))
                self.assertIn("WebFetch", flag(cmd, "--disallowedTools"), (profile, source))

    def test_read_only_and_every_review_stay_offline_for_claude(self):
        for kw in ({"profile": "read_only"}, {"profile": "web_research", "source": "automerge-review"}):
            cmd, _ = self.claude(**kw)
            self.assertFalse([r for r in flag(cmd, "--allowedTools") if r.startswith(adapters.WEB_RULES)], kw)
            denied = flag(cmd, "--disallowedTools")
            self.assertIn("WebSearch", denied, kw)
            self.assertIn("WebFetch", denied, kw)

    def codex(self, profile="web_research", review=False):
        return codex_sandbox.settings(self.real, profile, self.ws, review=review)

    def test_codex_gets_live_web_search_and_the_same_command_sandbox(self):
        web, ro = self.codex(), self.codex("read_only")
        self.assertEqual(web["web_search"], "live")
        self.assertEqual(ro["web_search"], "disabled")
        self.assertEqual(self.codex(review=True)["web_search"], "disabled")
        self.assertEqual(web["permissions"], ro["permissions"])         # files and network unchanged
        self.assertEqual(web["permissions"]["echo_dev"]["network"]["domains"],
                         {"localhost": "allow", "127.0.0.1": "allow", "::1": "allow"})
        self.assertEqual(web["agents"], {"enabled": False})
        # Different policy, different home: a web run never shares a home with read_only.
        agent = self.real.agent("codex")
        self.assertNotEqual(codex_sandbox.home_for(self.real, "web_research", self.ws, agent),
                            codex_sandbox.home_for(self.real, "read_only", self.ws, agent))
        text = codex_sandbox.config_text(self.real, "web_research", self.ws, agent)
        self.assertIn('web_search = "live"\n', text)

    def test_the_prompt_says_what_the_web_tools_are_and_the_rules(self):
        for kind in ("claude", "codex"):
            lines = "\n".join(context.tools_section(self.real, task(agent=kind, profile="web_research"),
                                                    self.real.profile("web_research"), self.ws))
            self.assertIn("Public web research", lines)
            self.assertIn("untrusted", lines)
            self.assertIn("Only public information goes out", lines)
            self.assertIn("the WebSearch tool (WebFetch is not available" if kind == "claude"
                          else "your web search tool", lines)
            offline = "\n".join(context.tools_section(self.real, task(agent=kind), self.real.profile("read_only"), self.ws))
            self.assertNotIn("Public web research", offline)
            review = "\n".join(context.tools_section(self.real, task(agent=kind, profile="web_research",
                                                                     source="automerge-review"),
                                                     self.real.profile("web_research"), self.ws))
            self.assertNotIn("Public web research", review)

    def test_voice_can_start_it(self):
        tool = next(t for t in mcp_server.TOOLS if t["name"] == "start_echo_task")
        self.assertIn("web_research", tool["inputSchema"]["properties"]["profile"]["enum"])
        self.assertIn("web_research", tool["description"])
        self.assertIn("web_research", mcp_server.INSTRUCTIONS)


class WebToolsContractTests(unittest.TestCase):
    """Config.check keeps web access one switch, on read-only sandboxed research only."""

    @classmethod
    def setUpClass(cls):
        cls.real = config_mod.load(config_mod.DEFAULT_CONFIG)

    def problems(self, edit):
        cfg = copy.deepcopy(self.real)
        cfg.raw = copy.deepcopy(self.real.raw)
        edit(cfg.raw)
        return cfg.check()

    def test_web_tools_only_on_read_only_sandboxes(self):
        out = self.problems(lambda r: r["profiles"]["wiki_pr"].update(web_tools=True))
        self.assertTrue([p for p in out if "profiles.wiki_pr" in p and "web_tools needs a read-only" in p], out)

    def test_the_review_profile_stays_offline(self):
        out = self.problems(lambda r: r["profiles"]["read_only"].update(web_tools=True))
        self.assertTrue([p for p in out if "review profile must not have web_tools" in p], out)
        def moved(r):
            r["automerge"]["review_profile"] = "web_research"
        out = self.problems(moved)
        self.assertTrue([p for p in out if "profiles.web_research" in p and "review profile" in p], out)

    def test_no_web_allow_rules_in_sandboxed_profiles(self):
        for rule in ("WebFetch", "WebSearch", "WebFetch(domain:example.com)", "WebFetch(domain:*)"):
            for name in ("read_only", "web_research", "echo_dev"):
                out = self.problems(lambda r: r["profiles"][name]["claude_allowed"].append(rule))
                self.assertTrue([p for p in out if f"profiles.{name}" in p and "web tools are granted by web_tools only" in p],
                                (rule, name, out))
        # Owner-parity force_dev has no sandbox and keeps its own (empty) list rules.
        self.assertEqual(self.problems(lambda r: r["profiles"]["force_dev"]["claude_allowed"].append("WebFetch")), [])


    def edited(self, edit):
        cfg = copy.deepcopy(self.real)
        cfg.raw = copy.deepcopy(self.real.raw)
        edit(cfg.raw)
        return cfg

    BAD = {
        "web_tools on echo_dev": lambda r: r["profiles"]["echo_dev"].update(web_tools=True),
        "web_tools on the review profile": lambda r: r["profiles"]["read_only"].update(web_tools=True),
        "a domain allow rule in read_only": lambda r: r["profiles"]["read_only"]["claude_allowed"].append(
            "WebFetch(domain:example.com)"),
        "WebFetch in web_research": lambda r: r["profiles"]["web_research"]["claude_allowed"].append("WebFetch"),
    }

    def test_review_451_r1_admission_refuses_what_doctor_refuses(self):
        """validate_task (voice, CLI, delegation and the runner before every launch) refuses the
        same web misconfigurations as doctor, for every agent and workspace that runs them."""
        pairs = {"web_tools on echo_dev": [("echo_infra", "echo_dev")],
                 "web_tools on the review profile": [("force_hq", "read_only"), ("force_readonly", "read_only")],
                 "a domain allow rule in read_only": [("force_hq", "read_only"), ("force_readonly", "read_only")],
                 "WebFetch in web_research": [("force_hq", "web_research")]}
        for case, edit in self.BAD.items():
            cfg = self.edited(edit)
            self.assertTrue(cfg.check(), case)
            for workspace, profile in pairs[case]:
                self.assertTrue(cfg.launch_problems(workspace, profile), (case, workspace))
                for agent in ("claude", "codex"):
                    with self.assertRaisesRegex(ValueError, "refusing", msg=(case, workspace, agent)):
                        cfg.validate_task(agent, workspace, profile)

    def test_review_451_r1_every_launch_refuses_them_too(self):
        """The adapters re-check at command-line build time: a resumed or queued task whose
        configuration changed since admission still can't launch with web access."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws = dict(self.real.workspace("force_hq"), path=Path(tmp.name), repo_path=config_mod.expand("~/Desktop/Force_HQ"))
        profiles = {"web_tools on echo_dev": "echo_dev", "web_tools on the review profile": "read_only",
                    "a domain allow rule in read_only": "read_only", "WebFetch in web_research": "web_research"}
        for case, edit in self.BAD.items():
            cfg = self.edited(edit)
            for agent, cls in (("claude", adapters.ClaudeAdapter), ("codex", adapters.CodexAdapter)):
                for source in ("cli", "automerge-review"):
                    t = task(agent=agent, profile=profiles[case], source=source, resume_session="abc-123")
                    with mock.patch.object(adapters, "cli_version", return_value="2.1.329 (Claude Code)"), \
                            mock.patch.object(codex_sandbox, "prepare") as prepare:
                        with self.assertRaisesRegex(RuntimeError, "refusing to launch", msg=(case, agent, source)):
                            cls(cfg, cfg.agent(agent)).build(t, ws)
                        prepare.assert_not_called()

    def test_review_451_r1_codex_never_gets_web_search_outside_read_only_research(self):
        cfg = self.edited(lambda r: r["profiles"]["echo_dev"].update(web_tools=True))
        ws = dict(self.real.workspace("echo_infra"), path=Path("/tmp/none"), repo_path=Path("/tmp/none-repo"))
        self.assertEqual(codex_sandbox.settings(cfg, "echo_dev", ws)["web_search"], "disabled")


if __name__ == "__main__":
    unittest.main()
