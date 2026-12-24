"""Automatic checkpoint hooks in disposable agent profiles and installation generations."""

import io
import json
from pathlib import Path
import shlex
import shutil
import unittest
from unittest.mock import patch

import test_agent_setup
from richi_launcher import agent_adapters, agent_setup, checkpoint_setup, cli, installation, setup_files
from richi_launcher.config import ConfigError


class CheckpointSetupTests(test_agent_setup.AgentSetupFixture, unittest.TestCase):
    def package(self, site, version):
        super().package(site, version)
        launcher = site / "richi_launcher"
        source = Path(agent_adapters.__file__).parent
        for module in ["agent_adapters"] + [name for name, _ in agent_adapters.AGENTS.values()]:
            shutil.copyfile(source / (module + ".py"), launcher / (module + ".py"))

    def hooks(self, agent, mode="remind", action="--yes"):
        return agent_setup.command(["--agent", agent, "--checkpoint-hooks", mode, action])

    def test_map_status_is_read_only_even_before_setup_and_rejects_bad_requests(self):
        before = self.paths()
        self.assertEqual(agent_setup.map_hook_status(), [
            {"agent": agent, "status": "not_configured", "mode": None} for agent in checkpoint_setup.EVENTS])
        for args in (("other", "once", "off"), ("codex", "yes", "off"), ("codex", "once", None),
                     ([], "off", "remind"), ("claude", [], "off")):
            with self.subTest(args=args), self.assertRaises(agent_setup.MapError) as error:
                agent_setup.map_hook_change(*args)
            self.assertEqual(error.exception.code, "invalid_request")
        with self.assertRaisesRegex(agent_setup.MapError, "not_configured"):
            agent_setup.map_hook_change("cursor", "remind", "off")
        self.assertEqual(before, self.paths())

    def test_map_modes_share_setup_state_without_repairing_unrelated_files(self):
        profiles = {agent: self.configure("--agent", agent) for agent in checkpoint_setup.EVENTS}
        manifest = self.root / agent_setup.MANIFEST
        original = manifest.read_bytes()
        command = Path(profiles["codex"]["command"])
        command.unlink()
        for agent, profile in profiles.items():
            settings = Path(profile["settings"])
            initial = json.loads(settings.read_text())
            for expected, target in (("remind", "once"), ("once", "off"), ("off", "remind")):
                with self.subTest(agent=agent, target=target):
                    result = agent_setup.map_hook_change(agent, target, expected)
                    self.assertEqual(result, agent_setup.map_hook_status())
                    for row in result:
                        self.assertEqual(row, {"agent": row["agent"], "status": "configured",
                                               "mode": target if row["agent"] == agent else "remind"})
                    self.assertEqual(self.hooks(agent, action="--status")["checkpoint_hooks"], target)
                    self.assertEqual(Path(profile["script"]).exists(), target != "off")
                    self.assertEqual(manifest.read_bytes(), original)
                    self.assertFalse(command.exists())
            self.assertEqual(json.loads(settings.read_text()), initial)

    def test_map_rechecks_mode_and_generation_under_the_setup_locks(self):
        self.configure()
        self.hooks("codex", "off")
        before = self.paths()
        with self.assertRaisesRegex(agent_setup.MapError, "stale"):
            agent_setup.map_hook_change("codex", "once", "remind")
        with self.assertRaisesRegex(agent_setup.MapError, "not_configured"):
            agent_setup.map_hook_change("cursor", "once", "off")
        with patch.dict("os.environ", {installation.bootstrap.GENERATION_ENV: "previous"}):
            with self.assertRaisesRegex(agent_setup.MapError, "unavailable"):
                agent_setup.map_hook_change("codex", "once", "off")
            with self.assertRaisesRegex(agent_setup.MapError, "unavailable"):
                agent_setup.map_hook_status()
        with installation._locked(self.ctx, state=True):
            with self.assertRaisesRegex(agent_setup.MapError, "busy"):
                agent_setup.map_hook_status()
            with self.assertRaisesRegex(agent_setup.MapError, "busy"):
                agent_setup.map_hook_change("codex", "once", "off")
        self.assertEqual(before, self.paths())
        self.assertEqual(agent_setup.map_hook_status()[0]["mode"], "off")

    def test_map_refuses_a_pending_setup_without_attempting_recovery(self):
        self.configure()
        journal = self.root / setup_files.JOURNAL
        journal.write_text("pending")
        before = self.paths()
        self.assertTrue(all(row["status"] == "recovery_required" and row["mode"] is None
                            for row in agent_setup.map_hook_status()))
        with self.assertRaisesRegex(agent_setup.MapError, "recovery_required"):
            agent_setup.map_hook_change("codex", "once", "remind")
        self.assertEqual(journal.read_text(), "pending")
        self.assertEqual(self.paths(), before)

    def test_map_isolates_a_conflicting_profile_and_keeps_disabling_available(self):
        damaged = self.configure("--agent", "codex")
        script = Path(damaged["script"])
        script.write_text("user change")
        claude = self.configure("--agent", "claude")
        self.assertEqual(agent_setup.map_hook_status()[0], {"agent": "codex", "status": "conflict", "mode": None})
        with self.assertRaisesRegex(agent_setup.MapError, "conflict"):
            agent_setup.map_hook_change("codex", "off", "remind")
        settings = Path(claude["settings"])
        data = json.loads(settings.read_text())
        data["hooks"]["SessionStart"].pop(0)
        settings.write_text(json.dumps(data))
        with self.assertRaisesRegex(agent_setup.MapError, "conflict"):
            agent_setup.map_hook_change("claude", "once", "remind")
        rows = agent_setup.map_hook_change("claude", "off", "remind")
        self.assertEqual(next(row["mode"] for row in rows if row["agent"] == "claude"), "off")
        self.assertEqual(script.read_text(), "user change")
        self.assertFalse(Path(claude["script"]).exists())

    def test_map_rolls_back_partial_installs_and_noops_need_no_transaction(self):
        profile = self.configure("--checkpoint-hooks", "off")
        settings = Path(profile["instructions"]).parent / "hooks.json"
        original_replace = setup_files.replace

        def fail_settings_write(path, expected, value, *, staging=None):
            if Path(path) == settings:
                raise OSError("Profile is full")
            return original_replace(path, expected, value, staging=staging)

        with patch.object(setup_files, "replace", side_effect=fail_settings_write):
            with self.assertRaisesRegex(agent_setup.MapError, "unavailable"):
                agent_setup.map_hook_change("codex", "once", "off")
        self.assertFalse(settings.exists())
        self.assertFalse((settings.parent / "richi/codex/checkpoint_bridge.py").exists())
        self.assertFalse((self.root / setup_files.JOURNAL).exists())
        self.assertEqual(agent_setup.map_hook_status()[0]["mode"], "off")
        with patch.object(setup_files, "begin") as begin:
            agent_setup.map_hook_change("codex", "off", "off")
            begin.assert_not_called()

    def test_map_can_refresh_the_current_mode_after_a_release_adds_events(self):
        events = checkpoint_setup.EVENTS["codex"]
        with patch.dict(checkpoint_setup.EVENTS, {"codex": events[:-1]}):
            self.configure()
        self.assertEqual(agent_setup.map_hook_status()[0],
                         {"agent": "codex", "status": "repair_required", "mode": "remind"})
        after = agent_setup.map_hook_change("codex", "remind", "remind")
        self.assertEqual(after[0], {"agent": "codex", "status": "configured", "mode": "remind"})
        self.assertEqual(self.configure()["changes"], [])

    def test_first_connection_defaults_to_reminders_and_preserves_a_later_choice(self):
        for agent in agent_adapters.AGENTS:
            with self.subTest(agent=agent):
                before = self.paths()
                self.assertEqual(self.hooks(agent, action="--status")["status"], "not_configured")
                preview = agent_setup.command(["--agent", agent, "--dry-run", "--no-path"])
                self.assertEqual(preview["checkpoint_hooks"], "remind")
                self.assertIn(preview["script"], preview["changes"])
                self.assertEqual(preview["changes"].count(preview["settings"]), 1)
                self.assertEqual(self.paths(), before)
                result = self.configure("--agent", agent, "--no-path")
                self.assertEqual(result["status"], "configured")
                self.assertEqual(result["checkpoint_hooks"], "remind")
                self.assertEqual(result["changes"], preview["changes"])
                self.assertFalse(result["path_configured"])
                for mode in ("remind", "once", "off"):
                    if mode != "remind":
                        self.hooks(agent, mode)
                    status = agent_setup.command(["--agent", agent, "--status"])
                    self.assertEqual(status["checkpoint_hooks"], mode)
                    self.assertEqual(status["changes"], [])
                    self.assertEqual(self.configure("--agent", agent)["changes"], [])
                    self.assertEqual(Path(result["script"]).exists(), mode != "off")

    def test_first_connection_can_request_once_without_a_second_setup(self):
        for agent in agent_adapters.AGENTS:
            with self.subTest(agent=agent):
                result = self.configure("--agent", agent, "--checkpoint-hooks", "once",
                                        "--no-path", "--replace-skill")
                self.assertEqual(result["checkpoint_hooks"], "once")
                self.assertTrue(Path(result["skill"]).is_symlink())
                self.assertIn("--mode once", Path(result["settings"]).read_text())
                self.assertEqual(self.configure("--agent", agent)["checkpoint_hooks"], "once")

    def test_terminal_notice_follows_only_applied_checkpoint_changes(self):
        def launch(*args, terminal=True):
            output, errors = io.StringIO(), io.StringIO()
            errors.isatty = lambda: terminal
            with patch("sys.stdout", output), patch("sys.stderr", errors):
                self.assertEqual(cli.main(["--compact-json", *args]), 0, errors.getvalue())
            return json.loads(output.getvalue()), errors.getvalue()

        self.assertEqual(launch("setup", "--dry-run")[1], "")
        configured, notice = launch("setup", "--yes")
        for text in ("/hooks", "Settings > Hooks", "trust", "checkpoint_bridge.py", "new"):
            self.assertIn(text, configured["next_step"])
            self.assertIn(text, notice)
        self.assertEqual(notice.count("checkpoint_bridge.py"), 1)
        self.assertEqual(launch("setup", "--status")[1], "")
        repeated, quiet = launch("setup", "--yes")
        self.assertEqual(quiet, "")
        self.assertIn("/hooks", repeated["next_step"])
        self.assertFalse(repeated["checkpoint_hooks_changed"])
        self.assertEqual(launch("agents", "--status")[1], "")
        Path(configured["command"]).unlink()
        repaired, quiet = launch("setup", "--yes")
        self.assertIn(configured["command"], repaired["changes"])
        self.assertEqual(quiet, "")
        changed, notice = launch("setup", "--yes", "--checkpoint-hooks", "once")
        self.assertIn("Start a new chat", notice)
        self.assertEqual(launch("setup", "--yes", "--checkpoint-hooks", "off")[1], "")
        configured, quiet = launch("setup", "--yes", "--checkpoint-hooks", "remind", terminal=False)
        self.assertEqual(quiet, "")
        self.assertIn("/hooks", configured["next_step"])
        with patch.object(agent_setup, "agents_command", return_value=changed):
            self.assertEqual(launch("agents")[1], notice)
        with patch.object(agent_setup, "agents_command", return_value=dict(changed, status="cancelled")):
            self.assertEqual(launch("agents")[1], "")

    def test_other_agents_prompt_only_if_the_client_requests_permission(self):
        for agent in ("claude", "cursor", "antigravity"):
            with self.subTest(agent=agent):
                result = self.configure("--agent", agent)
                self.assertIn("If " + agent_adapters.get(agent).LABEL + " asks for permission", result["next_step"])
                self.assertIn("checkpoint_bridge.py", result["next_step"])
                self.assertNotIn("/hooks", result["next_step"])
                self.assertNotIn("permission", self.hooks(agent, "off")["next_step"])

    def test_first_off_and_legacy_setup_ignore_unmanaged_files(self):
        for agent, relative in (("codex", ".codex"), ("antigravity", ".gemini/config")):
            with self.subTest(agent=agent):
                profile = self.home / relative
                script = profile / "richi" / agent / "checkpoint_bridge.py"
                script.parent.mkdir(parents=True)
                script.write_text("custom")
                settings = profile / "hooks.json"
                settings.write_text("unrelated syntax")
                before = self.paths()
                with self.assertRaises(ConfigError):
                    self.configure("--agent", agent)
                self.assertEqual(self.paths(), before)
                fresh = self.configure("--agent", agent, "--checkpoint-hooks", "off")
                self.assertEqual(fresh["checkpoint_hooks"], "off")
                self.assertTrue(Path(fresh["skill"]).is_symlink())
                self.assertEqual(self.configure("--agent", agent)["changes"], [])
                self.assertEqual(agent_setup.command(["--agent", agent, "--status"])["checkpoint_hooks"], "off")
                self.assertEqual(script.read_text(), "custom")
                self.assertEqual(settings.read_text(), "unrelated syntax")

    def test_terminal_uses_the_confirmed_mode_and_cancellation_writes_nothing(self):
        def answer(replies, *, menu=False):
            normal_open = open
            terminal = unittest.mock.MagicMock()
            terminal.__enter__.return_value = terminal
            terminal.readline.side_effect = replies

            def intercept(path, *args, **kwargs):
                return terminal if path == "/dev/tty" else normal_open(path, *args, **kwargs)

            with patch("builtins.open", intercept), patch("sys.stderr", io.StringIO()):
                return agent_setup.agents_command([]) if menu else agent_setup.command([])

        before = self.paths()
        self.assertEqual(answer(["once", "n"])["status"], "cancelled")
        self.assertEqual(self.paths(), before)
        self.assertEqual(answer(["off", "y"])["checkpoint_hooks"], "off")
        self.assertEqual(self.configure()["checkpoint_hooks"], "off")
        self.assertFalse((self.home / ".codex/hooks.json").exists())
        # An already configured agent has no file changes until a mode is chosen.
        self.assertEqual(answer(["1", "once", "y"], menu=True)["checkpoint_hooks"], "once")
        self.assertEqual(agent_setup.agents_command(["--status"])["agents"][0]["checkpoint_hooks"], "once")
        self.assertEqual(answer(["1", "off", "n"], menu=True)["status"], "cancelled")
        self.assertEqual(self.configure()["checkpoint_hooks"], "once")
        self.assertEqual(answer(["1", "off", "y"], menu=True)["checkpoint_hooks"], "off")

    def test_unregistered_receipt_rejects_reconnecting_over_managed_files(self):
        result = self.configure()
        (self.root / agent_setup.MANIFEST).unlink()
        original = Path(result["settings"]).read_bytes()
        with self.assertRaisesRegex(ConfigError, "unregistered agent"):
            self.configure()
        self.assertEqual(Path(result["settings"]).read_bytes(), original)

    def test_off_keeps_ordinary_repairs_in_the_same_plan(self):
        initial = self.configure()
        command = Path(initial["command"])
        command.unlink()
        preview = self.hooks("codex", "off", "--dry-run")
        self.assertIn(str(command), preview["changes"])
        self.assertFalse(command.exists())
        self.assertEqual(self.hooks("codex", "off")["status"], "configured")
        self.assertTrue(command.is_symlink())
        status = agent_setup.command(["--status"])
        self.assertEqual((status["status"], status["checkpoint_hooks"]), ("configured", "off"))

    def test_missing_receipt_does_not_report_active_hooks_as_disabled(self):
        for agent in agent_adapters.AGENTS:
            with self.subTest(agent=agent):
                result = self.hooks(agent, "once")
                (self.root / ("checkpoint-hooks-" + agent + ".json")).unlink()
                settings, script = Path(result["settings"]), Path(result["script"])
                before = settings.read_bytes(), script.read_bytes()
                for args in (["--status"], ["--checkpoint-hooks", "off", "--yes"], ["--dry-run"]):
                    with self.assertRaisesRegex(ConfigError, "matching receipt"):
                        agent_setup.command(["--agent", agent, *args])
                    self.assertEqual(before, (settings.read_bytes(), script.read_bytes()))

    def test_unknown_symlink_cannot_confirm_disabled_hooks(self):
        result = self.hooks("codex", "once")
        settings = Path(result["settings"])
        backup = settings.rename(self.home / "dotfiles.json")
        original = backup.read_bytes()
        settings.symlink_to(backup)
        (self.root / "checkpoint-hooks-codex.json").unlink()
        self.assertEqual(agent_setup.map_hook_status()[0], {"agent": "codex", "status": "conflict", "mode": None})
        with self.assertRaisesRegex(agent_setup.MapError, "conflict"):
            agent_setup.map_hook_change("codex", "off", "once")
        with self.assertRaisesRegex(ConfigError, "regular file"):
            self.hooks("codex", "off")
        self.assertTrue(settings.is_symlink())
        self.assertEqual(backup.read_bytes(), original)

    def test_similar_paths_and_non_hook_commands_do_not_prevent_disabling(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        status = {"type": "command", "command": "ls ~/.claude/richi/checkpoint_bridge.py || echo disabled"}
        other = [{"type": "command", "command": "python -I " + path} for path in
                 ("/opt/not-richi/checkpoint_bridge.py", "/opt/richi/checkpoint_bridge.py.sample")]
        settings.write_text(json.dumps({"statusLine": status, "hooks": {"Stop": [{"hooks": other}]}}))
        self.hooks("claude", "off")
        self.assertEqual(self.hooks("claude", action="--status")["status"], "disabled")
        self.hooks("claude", "once")
        self.assertEqual(self.hooks("claude", "off")["checkpoint_hooks"], "off")
        saved = json.loads(settings.read_text())
        self.assertEqual(saved["statusLine"], status)
        self.assertEqual(saved["hooks"]["Stop"], [{"hooks": other}])
        self.assertTrue(checkpoint_setup._uses_bridge({"command": "sh -c 'python -I /x/richi/checkpoint_bridge.py'"}))

    def _shared_profile(self, first, second):
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.home / ".codex")}):
            initial = self.configure("--agent", first)
            extra = self.hooks(second, "once")
            self.assertNotEqual(initial["script"], extra["script"])
            self.assertEqual(Path(initial["settings"]).parent, Path(extra["settings"]).parent)
            self.hooks(first, "off")
            self.assertFalse(Path(initial["script"]).exists())
            self.assertTrue(Path(extra["script"]).is_file())
            self.assertEqual(self.configure("--agent", second)["checkpoint_hooks"], "once")
            self.hooks(first, "remind")
            self.hooks(second, "off")
            self.assertFalse(Path(extra["script"]).exists())
            self.assertTrue(Path(initial["script"]).is_file())
            self.assertEqual(self.configure("--agent", first)["changes"], [])

    def test_shared_profile_codex_first(self):
        self._shared_profile("codex", "claude")

    def test_shared_profile_claude_first(self):
        self._shared_profile("claude", "codex")

    def _shared_file(self, neighbor, codex_first):
        first, second = ("codex", neighbor) if codex_first else (neighbor, "codex")
        profile = self.home / (".cursor" if neighbor == "cursor" else ".gemini/config")
        with patch.dict("os.environ", {"CODEX_HOME": str(profile)}):
            active = self.hooks(first, "once")
            settings = Path(active["settings"])
            original = settings.read_bytes()
            with self.assertRaisesRegex(ConfigError, "separate profiles"):
                self.configure("--agent", second)
            self.assertEqual(settings.read_bytes(), original)
            self.assertEqual(self.hooks(second, "off")["checkpoint_hooks"], "off")
            self.assertEqual(self.configure("--agent", second)["changes"], [])
            self.assertEqual(self.configure("--agent", first)["checkpoint_hooks"], "once")
            self.hooks(first, "off")
            self.assertFalse(Path(active["script"]).exists())
            self.hooks(second, "remind")
            self.assertEqual(self.configure("--agent", first)["checkpoint_hooks"], "off")
            self.hooks(second, "off")

    def test_cursor_uses_codex_hook_file(self):
        self._shared_file("cursor", True)

    def test_codex_uses_cursor_hook_file(self):
        self._shared_file("cursor", False)

    def test_antigravity_uses_codex_hook_file(self):
        self._shared_file("antigravity", True)

    def test_codex_uses_antigravity_hook_file(self):
        self._shared_file("antigravity", False)

    def test_first_layout_keeps_its_script_until_explicit_removal(self):
        legacy = self.home / ".codex/richi/checkpoint_bridge.py"
        with patch.object(checkpoint_setup, "script_path", return_value=legacy):
            self.hooks("codex", "once")
        receipt = self.root / "checkpoint-hooks-codex.json"
        record = json.loads(receipt.read_text())
        record["format_version"] = 1
        receipt.write_text(json.dumps(record, indent=2) + "\n")
        self.assertEqual(self.configure()["changes"], [])
        self.assertEqual(self.hooks("codex", "remind")["script"], str(legacy))
        self.hooks("codex", "off")
        self.assertFalse(legacy.exists())
        self.assertNotEqual(self.configure("--checkpoint-hooks", "remind")["script"], str(legacy))

    def test_interrupted_first_setup_restores_the_original_shared_settings(self):
        for agent, relative in (("claude", ".claude/settings.json"), ("cursor", ".cursor/hooks.json")):
            with self.subTest(agent=agent):
                settings = self.home / relative
                settings.parent.mkdir(parents=True, exist_ok=True)
                original = b'{"version":1,"hooks":{},"custom":"keep"}'
                settings.write_bytes(original)
                settings.chmod(0o640)
                args = agent_setup.setup_parser().parse_args(["--agent", agent, "--yes"])
                with installation._locked(self.ctx), installation._locked(self.ctx, state=True):
                    result, ops = agent_setup._setup_plan(self.ctx, args)
                    self.assertEqual(len([o for o in ops if o["path"] == str(settings)]), 1)
                    setup_files.begin(self.ctx, ops)
                    self.assertTrue(Path(result["script"]).is_file())
                    self.assertIn("checkpoint_bridge.py", settings.read_text())
                    self.assertIn("session_start.py", settings.read_text())
                    setup_files.recover(self.ctx)
                self.assertEqual(settings.read_bytes(), original)
                self.assertEqual(settings.stat().st_mode & 0o777, 0o640)
                self.assertFalse(Path(result["script"]).exists())
                self.assertIsNone(agent_setup._load(self.ctx, agent))
                self.assertFalse((self.root / ("checkpoint-hooks-" + agent + ".json")).exists())

    def test_native_entries_preserve_unrelated_hooks_and_ordinary_setup(self):
        profiles = {"codex": ".codex/hooks.json", "claude": ".claude/settings.json",
                    "cursor": ".cursor/hooks.json", "antigravity": ".gemini/config/hooks.json"}
        expected = {
            "codex": {"SessionStart", "UserPromptSubmit", "PostToolUse", "SubagentStop", "Stop", "Interrupt"},
            "claude": {"SessionStart", "UserPromptSubmit", "PostToolUse", "PostToolUseFailure",
                       "Stop", "SubagentStop", "Interrupt"},
            "cursor": {"beforeSubmitPrompt", "postToolUse", "postToolUseFailure", "stop", "subagentStop", "preCompact"},
            "antigravity": {"SessionStart", "PreInvocation", "PostToolUse", "Stop"},
        }
        self.assertEqual(set(profiles), set(agent_adapters.AGENTS))
        for agent, relative in profiles.items():
            with self.subTest(agent=agent):
                self.configure("--agent", agent, "--checkpoint-hooks", "off")
                settings = self.home / relative
                script = settings.parent / "richi" / agent / "checkpoint_bridge.py"
                manifest = self.root / agent_setup.MANIFEST
                original = manifest.read_bytes()
                self.assertFalse(script.exists())
                data = json.loads(settings.read_bytes()) if settings.exists() else {}
                foreign = {"command": "./user-hook", "type": "command"}
                if agent == "antigravity":
                    data["other"] = {"Stop": [dict(foreign, description="Not richi/checkpoint_bridge.py")]}
                else:
                    hooks = data.setdefault("hooks", {})
                    hooks["stop" if agent == "cursor" else "Stop"] = [
                        foreign if agent == "cursor" else {"hooks": [foreign]}]
                    hooks["postToolUse" if agent == "cursor" else "PostToolUse"] = []
                    data["unrelated"] = "untouched"
                before = json.dumps(data).encode()
                settings.write_bytes(before)
                settings.chmod(0o640)
                paths = self.paths()
                self.assertEqual(self.hooks(agent, action="--status")["status"], "disabled")
                plan = self.hooks(agent, action="--dry-run")
                self.assertEqual(plan["status"], "planned")
                self.assertEqual(set(plan["events"]), expected[agent])
                self.assertEqual(paths, self.paths())
                self.assertEqual(settings.read_bytes(), before)
                self.assertEqual(plan["previous_checkpoint_hooks"], "off")
                self.assertEqual(plan["checkpoint_hooks"], "remind")
                if agent == "codex":
                    self.assertIn("trust", plan["next_step"])

                for mode in ("remind", "once"):
                    result = self.hooks(agent, mode)
                    self.assertEqual((result["status"], result["checkpoint_hooks"]), ("configured", mode))
                    self.assertEqual((result["settings"], result["script"]), (str(settings), str(script)))
                    self.assertEqual(script.read_bytes(), Path(checkpoint_setup.__file__).with_name(script.name).read_bytes())
                    self.assertEqual(settings.stat().st_mode & 0o777, 0o640)
                    config = json.loads(settings.read_bytes())
                    group = config["richi-checkpoints" if agent == "antigravity" else "hooks"]
                    if agent == "claude":
                        self.assertEqual(group["SessionStart"][:-1], data["hooks"]["SessionStart"])
                    if agent == "cursor":
                        self.assertEqual(group["sessionStart"], data["hooks"]["sessionStart"])
                        self.assertEqual(config["version"], 1)
                    for event in expected[agent]:
                        entry = group[event][-1]
                        if agent in ("codex", "claude") or (agent == "antigravity" and event == "PostToolUse"):
                            if agent == "antigravity":
                                self.assertEqual(entry["matcher"], ".*")
                            entry, = entry["hooks"]
                        self.assertEqual(shlex.split(entry["command"]),
                                         [str(self.prefix / "bin/python"), "-I", str(script),
                                          "--agent", agent, "--mode", mode])
                        self.assertEqual(entry["timeout"], 3 if event == "Interrupt" else 5)
                        if agent != "cursor":
                            self.assertEqual(entry["type"], "command")
                        elif event in ("stop", "subagentStop"):
                            self.assertEqual(entry["loop_limit"], 1)
                    status = self.hooks(agent, action="--status")
                    self.assertEqual((status["checkpoint_hooks"], status["changes"]), (mode, []))
                    after = self.paths()
                    self.assertEqual(self.hooks(agent, mode)["changes"], [])
                    self.assertEqual(self.configure("--agent", agent)["changes"], [])
                    self.assertEqual(self.paths(), after)
                    self.assertEqual(manifest.read_bytes(), original)
                self.assertEqual(self.hooks(agent, "off")["checkpoint_hooks"], "off")
                self.assertEqual(self.hooks(agent, "off")["changes"], [])
                self.assertEqual(json.loads(settings.read_bytes()), data)
                self.assertFalse(script.exists())
                self.assertEqual(manifest.read_bytes(), original)
                self.assertEqual(self.configure("--agent", agent)["changes"], [])

    def test_preserve_edits_to_user_settings_while_disabling(self):
        self.configure()
        settings = self.home / ".codex/hooks.json"
        self.hooks("codex")
        self.hooks("codex", "off")
        self.assertFalse(settings.exists())
        self.hooks("codex")
        data = json.loads(settings.read_bytes())
        user = {"hooks": [{"type": "command", "command": "./new-hook"}]}
        data["hooks"]["Stop"].append(user)
        settings.write_text(json.dumps(data))
        self.hooks("codex", "once")
        self.assertEqual(json.loads(settings.read_bytes())["hooks"]["Stop"][-1], user)
        self.hooks("codex", "off")
        self.assertEqual(json.loads(settings.read_bytes()), {"hooks": {"Stop": [user]}})

    def test_malformed_or_conflicting_entries_are_never_adopted(self):
        self.configure("--checkpoint-hooks", "off")
        settings = self.home / ".codex/hooks.json"
        script = self.home / ".codex/richi/codex/checkpoint_bridge.py"
        for raw in ('[]', '{', '{"hooks": {}, "hooks": {}}', '{"hooks": []}', '{"hooks":{"Stop":1}}',
                    '{"value":NaN}', '{"hooks":{"Stop":[{"command":"python -I richi/checkpoint_bridge.py"}]}}',
                    json.dumps({"hooks": {"Stop": [{"command": 'python -I "$HOME/.codex/richi"/checkpoint_bridge.py'}]}})):
            with self.subTest(raw=raw):
                settings.write_text(raw)
                before = self.paths()
                with self.assertRaises(ConfigError):
                    self.hooks("codex")
                self.assertEqual(settings.read_text(), raw)
                self.assertEqual(self.paths(), before)
        settings.unlink()
        settings.symlink_to(self.home / "other.json")
        with self.assertRaises(ConfigError):
            self.hooks("codex")
        self.assertTrue(settings.is_symlink())
        settings.unlink()
        script.parent.mkdir(parents=True)
        script.write_text("custom")
        with self.assertRaises(ConfigError):
            self.hooks("codex")
        self.assertEqual(script.read_text(), "custom")
        self.assertFalse(settings.exists())

    def test_hook_refresh_uses_the_previous_releases_event_list(self):
        self.configure()
        older = {"codex": ("SessionStart", "PostToolUse", "Stop")}
        with patch.dict(checkpoint_setup.EVENTS, older):
            result = self.hooks("codex")
        settings = Path(result["settings"])
        self.assertEqual(set(json.loads(settings.read_bytes())["hooks"]), set(older["codex"]))
        stale = self.hooks("codex", action="--status")
        self.assertEqual(stale["events"], list(older["codex"]))
        self.assertEqual(stale["status"], "repair_required")
        self.assertEqual(agent_setup.command(["--status"])["status"], stale["status"])
        self.hooks("codex")
        self.assertIn("Interrupt", json.loads(settings.read_bytes())["hooks"])
        with patch.dict(checkpoint_setup.EVENTS, older):
            self.hooks("codex", "off")
        self.assertFalse(settings.exists())

    def test_edited_hook_script_or_duplicate_blocks_overwrite_and_removal(self):
        self.configure("--agent", "claude")
        result = self.hooks("claude")
        settings, script = Path(result["settings"]), Path(result["script"])
        edited = json.loads(settings.read_bytes())
        edited["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 20
        duplicate = json.loads(settings.read_bytes())
        duplicate["hooks"]["PostToolUse"].extend(duplicate["hooks"]["Stop"])
        for path, change in ((settings, json.dumps(edited)), (settings, json.dumps(duplicate)), (script, "local edits")):
            original = path.read_text()
            path.write_text(change)
            before = self.paths()
            for mode in ("once", "off"):
                with self.subTest(path=path, mode=mode), self.assertRaises(ConfigError):
                    self.hooks("claude", mode)
            self.assertEqual(path.read_text(), change)
            self.assertEqual(self.paths(), before)
            path.write_text(original)
        self.configure("--agent", "antigravity", "--checkpoint-hooks", "off")
        collision = self.home / ".gemini/config/hooks.json"
        collision.write_text('{"richi-checkpoints":{}}')
        with self.assertRaises(ConfigError):
            self.hooks("antigravity")
        self.assertEqual(collision.read_text(), '{"richi-checkpoints":{}}')

    def test_setup_backup_concurrent_edit_and_interrupted_transaction(self):
        self.configure("--checkpoint-hooks", "off")
        settings = self.home / ".codex/hooks.json"
        script = self.home / ".codex/richi/codex/checkpoint_bridge.py"
        args = agent_setup.setup_parser().parse_args(["--checkpoint-hooks", "once", "--yes"])
        _, operations = agent_setup._setup_plan(self.ctx, args)
        settings.write_text('{"hooks":{}}')
        with self.assertRaisesRegex(ConfigError, "plan changed"):
            setup_files.begin(self.ctx, operations)
        self.assertFalse(script.exists())
        original = settings.read_bytes()
        backups = set((self.root / "setup-backups").glob("*.json"))
        _, operations = agent_setup._setup_plan(self.ctx, args)
        setup_files.begin(self.ctx, operations)
        self.assertTrue(script.is_file())
        backup, = set((self.root / "setup-backups").glob("*.json")) - backups
        op, = [op for op in json.loads(backup.read_bytes())["operations"] if op["path"] == str(settings)]
        self.assertEqual(setup_files.contents(op["before"]), original)
        self.assertEqual(self.hooks("codex", action="--status")["status"], "recovery_required")
        self.hooks("codex", "off")
        self.assertEqual(settings.read_bytes(), original)
        self.assertFalse(script.exists())

    def test_profile_selection_and_normal_agent_drift(self):
        with patch.dict("os.environ", {"CODEX_HOME": str(self.home / "profile with ' spaces")}):
            base = self.configure()
            result = self.hooks("codex")
            command = json.loads(Path(result["settings"]).read_bytes())["hooks"]["Stop"][0]["hooks"][0]["command"]
            self.assertEqual(shlex.split(command)[2], result["script"])
        with self.assertRaisesRegex(ConfigError, "CODEX_HOME"):
            self.hooks("codex", "off")
        self.assertTrue(Path(result["script"]).exists())
        with patch.dict("os.environ", {"CODEX_HOME": str(Path(result["settings"]).parent)}):
            Path(base["instructions"]).write_text("edited")
            Path(base["instructions"]).with_name("AGENTS.override.md").write_text("Another profile rule")
            self.assertEqual(self.hooks("codex", action="--status")["status"], "configured")
            with self.assertRaises(ConfigError):
                self.hooks("codex", "once")
            disabled = self.configure("--no-path", "--checkpoint-hooks", "off")
            self.assertEqual(disabled["status"], "repair_required")
            self.assertEqual(disabled["checkpoint_hooks"], "off")
            self.assertIn("agent_setup_problem", disabled)
            self.assertFalse(Path(result["script"]).exists())

    def test_activation_and_rollback_preserve_checkpoint_hooks(self):
        saved = {}
        for agent in agent_adapters.AGENTS:
            self.configure("--agent", agent)
            output = self.hooks(agent)
            for path in (Path(output["script"]), Path(output["settings"]), self.root / ("checkpoint-hooks-" + agent + ".json")):
                saved[path] = path.read_bytes()
        previous = installation._state(self.ctx)
        candidate = self.next_state()
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, candidate, "updated")
            for path, data in saved.items():
                self.assertEqual(path.read_bytes(), data)
            previous["generations"].update(candidate["generations"])
            previous["previous"] = candidate["current"]
            installation._activate(self.ctx, previous, "rolled_back")
        for path, data in saved.items():
            self.assertEqual(path.read_bytes(), data)
        for agent in agent_adapters.AGENTS:
            self.assertEqual(self.hooks(agent, action="--status")["status"], "configured")
            self.assertEqual(self.hooks(agent)["changes"], [])
