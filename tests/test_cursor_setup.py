"""Exercise the local Cursor hook contract and setup in disposable profiles."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_agent_setup
from richi_launcher import agent_setup, chats, cursor_setup, installation, workspaces
from richi_launcher.config import ConfigError


class CursorSetupTests(test_agent_setup.AgentSetupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.profile = self.home / ".cursor"
        self.settings = self.profile / "hooks.json"
        self.rule = self.profile / "rules/richi.mdc"
        self.legacy_rule = self.profile / "rules/richi-project-memory.mdc"
        self.script = self.profile / "richi/session_start.py"
        self.skill = self.profile / "skills/richi"

    def connect(self):
        return self.configure("--agent", "cursor")

    def test_mac_app_discovery_before_first_launch(self):
        system = self.home / "system/Applications"
        with patch.object(cursor_setup, "SYSTEM_APPLICATIONS", system), \
             patch.object(shutil, "which", return_value=None), patch.object(sys, "platform", "darwin"):
            for directory in (system, self.home / "Applications"):
                executable = directory / "Cursor.app/Contents/MacOS/Cursor"
                executable.parent.mkdir(parents=True)
                executable.touch(mode=0o644)
                self.assertFalse(cursor_setup.detected())
                executable.chmod(0o755)
                self.assertTrue(cursor_setup.detected())
                with patch.object(sys, "platform", "linux"):
                    self.assertFalse(cursor_setup.detected())
                executable.unlink()
        self.assertFalse(self.profile.exists())

    def emit_hook(self, payload):
        # Execute the script and options as registered in the actual hooks.json.
        entry, = json.loads(self.settings.read_text())["hooks"]["sessionStart"]
        python, *options = shlex.split(entry["command"])
        self.assertEqual(python, str(self.prefix / "bin/python"))
        return subprocess.run([sys.executable, *options], input=json.dumps(payload),
                              text=True, capture_output=True, cwd=self.home)

    def test_native_configuration_preserves_other_hooks_and_repeated_setup_is_idempotent(self):
        before = self.paths()
        agent_setup.command(["--agent", "cursor", "--dry-run"])
        self.assertEqual(before, self.paths())
        self.profile.mkdir()
        user_start = {"command": "./my-hook.sh", "timeout": 10}
        stop = [{"command": "./stop.sh"}]
        self.settings.write_text(json.dumps({"version": 1, "hooks": {"sessionStart": [user_start],
                                                                      "stop": stop}, "custom": "kept"}))
        self.settings.chmod(0o640)
        self.connect()
        configuration = json.loads(self.settings.read_text())
        self.assertEqual(configuration["version"], 1)
        self.assertEqual(configuration["custom"], "kept")
        personal, checkpoint = configuration["hooks"]["stop"]
        self.assertEqual(personal, stop[0])
        self.assertEqual(shlex.split(checkpoint["command"]),
                         [str(self.prefix / "bin/python"), "-I", str(self.profile / "richi/cursor/checkpoint_bridge.py"),
                          "--agent", "cursor", "--mode", "remind"])
        existing, installed = configuration["hooks"]["sessionStart"]
        self.assertEqual(existing, user_start)
        self.assertEqual(shlex.split(installed["command"]), [str(self.prefix / "bin/python"), "-I", str(self.script)])
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
        rule = self.rule.read_text()
        self.assertTrue(rule.startswith("---\n"))
        self.assertIn("alwaysApply: true", rule.split("---", 2)[1])
        self.assertIn("--chat", rule)
        self.assertTrue(self.skill.is_symlink())
        self.assertTrue((self.skill / "SKILL.md").is_file())
        stored = {p: p.read_bytes() for p in (self.rule, self.script, self.settings, self.root / agent_setup.MANIFEST)}
        self.connect()
        for path, data in stored.items():
            self.assertEqual(path.read_bytes(), data, str(path))
        status = agent_setup.command(["--agent", "cursor", "--status"])
        self.assertEqual((status["status"], status["changes"]), ("configured", []))
        discovered = agent_setup.agents_command(["--status"])["agents"]
        self.assertIn({"agent": "cursor", "detected": True, "status": "configured",
                       "checkpoint_hooks": "remind"}, discovered)
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse(list(self.home.rglob("*.sqlite3")))

    def test_hook_chat_identity_survives_resume_and_isolates_two_chats(self):
        self.connect()
        for workspace in ("alpha", "beta"):
            workspaces.create_workspace(workspace)
        for session, workspace, resume in (("a-123", "alpha", False), ("b-456", "beta", False),
                                            ("a-123", "alpha", True)):
            output = self.emit_hook({"hook_event_name": "sessionStart", "session_id": session,
                                     "conversation_id": session})
            self.assertEqual(output.returncode, 0, output.stderr)
            event = json.loads(output.stdout)
            chat = "cursor:" + session
            self.assertEqual(event["env"]["RICHI_CHAT_ID"], chat)
            self.assertIn("--chat " + chat, event["additional_context"])
            self.assertIn("chat current", event["additional_context"])
            self.assertIn("workspace list", event["additional_context"])
            self.assertEqual(chats.current_chat(chat)["bound"], resume)
            if not resume:
                chats.bind_chat(chat, workspace)
            self.assertEqual(chats.pin_chat(chat, {})["workspace"], workspace)
        self.assertFalse(list(self.home.rglob("*.sqlite3")))

    def test_hook_rejects_missing_unsafe_and_conflicting_identity(self):
        self.connect()
        base = {"hook_event_name": "sessionStart", "session_id": "good"}
        malformed = ({}, dict(base, session_id="../invalid"), dict(base, session_id="x" * 194),
                     dict(base, session_id="hello world"), dict(base, session_id=123),
                     dict(base, hook_event_name="sessionEnd"), dict(base, conversation_id="other"))
        for payload in malformed:
            with self.subTest(payload=payload):
                output = self.emit_hook(payload)
                self.assertNotEqual(output.returncode, 0)
                self.assertFalse(output.stdout.strip())

    def test_malformed_settings_and_foreign_rule_block_setup_before_writes(self):
        self.profile.mkdir()
        for raw in (b'{"version":', b'{"hooks":{},"hooks":{}}', b'{"version":true}',
                    b'{"version":2}', b'[]', b'{"hooks":[]}', b'{"hooks":{"sessionStart":"oops"}}',
                    b'{"invalid":NaN}', b'{"hooks":{"sessionStart":[{"command":"python ./richi/session_start.py"}]}}'):
            with self.subTest(raw=raw):
                self.settings.write_bytes(raw)
                before = self.paths()
                with self.assertRaises(ConfigError):
                    self.connect()
                self.assertEqual(self.paths(), before)
                self.assertEqual(self.settings.read_bytes(), raw)
        self.settings.unlink()
        self.rule.parent.mkdir()
        original = b"---\nalwaysApply: false\n---\nUser-authored rule\n"
        self.rule.write_bytes(original)
        before = self.paths()
        with self.assertRaises(ConfigError):
            self.connect()
        self.assertEqual(self.rule.read_bytes(), original)
        self.assertEqual(self.paths(), before)

    def test_edited_rule_header_script_or_hook_registration_is_preserved(self):
        self.connect()
        rule = self.rule.read_bytes()
        self.assertIn(b"alwaysApply: true", rule)
        settings = json.loads(self.settings.read_text())
        settings["hooks"]["sessionStart"].clear()
        duplicate = json.loads(self.settings.read_text())
        duplicate["hooks"]["sessionStart"].append({"command": 'python -I "$HOME/.cursor/richi/session_start.py"; echo done >&2'})
        changed = ((self.rule, rule.replace(b"alwaysApply: true", b"alwaysApply: false", 1)),
                   (self.script, b"local edits"), (self.settings, json.dumps(settings).encode()),
                   (self.settings, json.dumps(duplicate).encode()))
        for path, edit in changed:
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_bytes(edit)
                with self.assertRaises(ConfigError):
                    self.connect()
                self.assertEqual(path.read_bytes(), edit)
                path.write_bytes(original)

    def test_release_updates_and_rollbacks_select_matching_hook_and_skill(self):
        self.connect()
        initial = self.script.read_bytes()
        original_settings = self.settings.read_bytes()
        previous = installation._state(self.ctx)
        candidate = self.next_state()
        new_site = Path(candidate["generations"][candidate["current"]]["site"])
        # Older releases whose catalogs lack Cursor cannot drop its setup.
        with self.assertRaisesRegex(ConfigError, "cannot maintain"):
            installation._activate(self.ctx, candidate, "updated")
        self.assertEqual(self.script.read_bytes(), initial)
        for site in (self.site, new_site):
            launcher = site / "richi_launcher"
            shutil.copyfile(Path(cursor_setup.__file__), launcher / "cursor_setup.py")
            (launcher / "agent_adapters.py").write_text("AGENTS = {'cursor': ('cursor_setup', 1)}\n")
        candidate_source = new_site / "richi_launcher/cursor_setup.py"
        new_hook = initial.decode() + "\n# Synthetic release 0.2.0\n"
        candidate_source.write_text("HOOK = " + repr(new_hook) + "\n")
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, candidate, "updated")
            self.assertEqual(self.script.read_text(), new_hook)
            self.assertIn("Synthetic release 0.2.0", (self.skill / "SKILL.md").read_text())
            previous["generations"].update(candidate["generations"])
            previous["previous"] = candidate["current"]
            installation._activate(self.ctx, previous, "rolled_back")
        self.assertEqual(self.script.read_bytes(), initial)
        self.assertIn("Synthetic release 0.1.0", (self.skill / "SKILL.md").read_text())
        self.assertEqual(self.settings.read_bytes(), original_settings)

        activation = cursor_setup.activation_operations

        def edit_after_verification(*args):
            operations = activation(*args)
            self.skill.unlink()
            self.skill.write_text("user replacement")
            return operations

        with patch.object(cursor_setup, "activation_operations", side_effect=edit_after_verification):
            with self.assertRaisesRegex(ConfigError, "changed"):
                installation._activate(self.ctx, candidate, "updated")
        self.assertEqual(self.skill.read_text(), "user replacement")
        self.assertEqual(installation._state(self.ctx)["current"], previous["current"])

    def test_automatic_activation_migrates_legacy_cursor_rule_on_next_ecosystem_update(self):
        skill_140 = "---\nname: richi\ndescription: Richi 1.4.0\n---\n# Richi\nchat current --with-rules PATH\n"
        (self.site / "richi_launcher/agent_skill/SKILL.md").write_text(skill_140, encoding="utf-8")
        self.connect()
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())

        first = self.next_state()
        first_site = Path(first["generations"][first["current"]]["site"])
        for site in (self.site, first_site):
            launcher = site / "richi_launcher"
            shutil.copyfile(Path(cursor_setup.__file__), launcher / "cursor_setup.py")
            (launcher / "agent_adapters.py").write_text("AGENTS = {'cursor': ('cursor_setup', 1)}\n")
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, first, "updated")
        # Same-schema rollback window retains richi-project-memory.mdc while previous is 1.4.0-like.
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())
        self.assertEqual(agent_setup.command(["--agent", "cursor", "--status"])["status"], "configured")

        # Next update (both previous and current have 1.5+ ecosystem skill) migrates to richi.mdc automatically.
        generation = "v0.3.0-test"
        prefix = self.root / "versions" / generation
        second_site = prefix / "site"
        self.package(second_site, "0.3.0")
        shutil.copyfile(Path(cursor_setup.__file__), second_site / "richi_launcher/cursor_setup.py")
        (second_site / "richi_launcher/agent_adapters.py").write_text("AGENTS = {'cursor': ('cursor_setup', 1)}\n")
        prev_gen = first["current"]
        first["generations"][generation] = {"kind": "release", "version": "0.3.0",
                                            "prefix": str(prefix), "site": str(second_site)}
        first["previous"], first["current"] = prev_gen, generation
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, first, "updated")
        self.assertFalse(self.legacy_rule.exists())
        self.assertTrue(self.rule.is_file())
        self.assertIn("richi artifact put", self.rule.read_text(encoding="utf-8"))
        self.assertEqual(agent_setup.command(["--agent", "cursor", "--status"])["status"], "configured")

        # Rollback between two 1.5.x releases keeps richi.mdc intact.
        rolled = dict(first, current=prev_gen, previous=None)
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, rolled, "rolled_back")
        self.assertTrue(self.rule.is_file())
        self.assertFalse(self.legacy_rule.exists())
        self.assertEqual(agent_setup.command(["--agent", "cursor", "--status"])["status"], "configured")
