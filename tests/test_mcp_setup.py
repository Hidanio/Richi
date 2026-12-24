"""Rollback-safe user MCP registration across Codex, Claude Code, Cursor and Antigravity."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

import test_agent_setup
from richi_launcher import agent_adapters, agent_setup, installation, installer, mcp_setup, setup_files
from richi_launcher.config import ConfigError


class McpSetupTests(test_agent_setup.AgentSetupFixture, unittest.TestCase):
    def package(self, site, version):
        super().package(site, version)
        launcher = site / "richi_launcher"
        source = Path(agent_adapters.__file__).parent
        for module in ["agent_adapters"] + [name for name, _ in agent_adapters.AGENTS.values()]:
            shutil.copyfile(source / (module + ".py"), launcher / (module + ".py"))

    def mcp(self, agent, mode="core", action="--yes"):
        return agent_setup.command(["--agent", agent, "--mcp", mode, action])

    def test_first_connection_defaults_to_off_and_preserves_manifest_schema(self):
        for agent in agent_adapters.AGENTS:
            with self.subTest(agent=agent):
                result = self.configure("--agent", agent, "--no-path")
                self.assertEqual(result["mcp"], "off")
                self.assertFalse(mcp_setup.receipt_path(self.root, agent).exists())
                status = agent_setup.command(["--agent", agent, "--status"])
                self.assertEqual((status["status"], status["mcp"], status["changes"]), ("configured", "off", []))
                record = agent_setup._load(self.ctx, agent)
                self.assertNotIn("mcp", record)
                self.assertEqual(record["adapter_version"], 1)

    def test_lifecycle_across_all_four_agents_and_byte_preservation(self):
        seeds = {
            "codex": (self.home / ".codex/config.toml",
                      'model = "gpt-5.4"\n# keep user comment\n\n[mcp_servers.other]\ncommand = "other-mcp"\n'),
            "claude": (self.home / ".claude.json",
                       json.dumps({"numStartups": 7, "mcpServers": {"other": {"type": "stdio", "command": "other"}}},
                                  indent=2) + "\n"),
            "cursor": (self.home / ".cursor/mcp.json",
                       json.dumps({"mcpServers": {"other": {"command": "other", "args": []}}}, indent=2) + "\n"),
            "antigravity": (self.home / ".gemini/config/mcp_config.json",
                            json.dumps({"mcpServers": {"other": {"command": "other", "args": ["--stdio"]}}},
                                       indent=2) + "\n"),
        }
        for agent, (target, initial_text) in seeds.items():
            with self.subTest(agent=agent):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(initial_text, encoding="utf-8")
                preview = agent_setup.command(["--agent", agent, "--mcp", "core", "--no-path", "--dry-run"])
                self.assertEqual((preview["mcp"], preview["mcp_settings"]), ("core", str(target)))
                self.assertIn(str(target), preview["changes"])
                self.assertEqual(target.read_text(encoding="utf-8"), initial_text)

                configured = self.configure("--agent", agent, "--mcp", "core", "--no-path")
                self.assertEqual((configured["status"], configured["mcp"], configured["mcp_changed"]),
                                 ("configured", "core", True))
                command = configured["command"]
                if agent == "codex":
                    body = target.read_text(encoding="utf-8")
                    self.assertIn("# keep user comment", body)
                    self.assertIn('[mcp_servers.other]\ncommand = "other-mcp"', body)
                    self.assertIn('[mcp_servers.richi]\ncommand = ' + json.dumps(command) + '\nargs = ["mcp"]', body)
                else:
                    parsed = json.loads(target.read_text(encoding="utf-8"))
                    self.assertIn("other", parsed["mcpServers"])
                    expected = {"command": command, "args": ["mcp"]}
                    if agent == "claude":
                        expected["type"] = "stdio"
                        self.assertEqual(parsed["numStartups"], 7)
                    self.assertEqual(parsed["mcpServers"]["richi"], expected)

                # Omitting --mcp keeps the active mode with zero file writes.
                repeated = self.configure("--agent", agent)
                self.assertEqual((repeated["mcp"], repeated["changes"], repeated["mcp_changed"]), ("core", [], False))
                discovered = agent_setup.agents_command(["--status"])["agents"]
                row = next(item for item in discovered if item["agent"] == agent)
                self.assertEqual((row["status"], row["mcp"]), ("configured", "core"))

                # Upgrade to the full `all` profile.
                full = self.mcp(agent, "all")
                self.assertEqual((full["mcp"], full["previous_mcp"], full["mcp_changed"]), ("all", "core", True))
                if agent == "codex":
                    self.assertIn('args = ["mcp", "--tools", "all"]', target.read_text(encoding="utf-8"))
                else:
                    self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["richi"]["args"],
                                     ["mcp", "--tools", "all"])

        # Activation across all 4 connected agents keeps MCP intact without touching agent-setup.json schema.
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, self.next_state(), "updated")
        for agent, (target, initial_text) in seeds.items():
            with self.subTest(agent=agent, phase="deactivate"):
                status = agent_setup.command(["--agent", agent, "--status"])
                self.assertEqual((status["status"], status["mcp"], status["changes"]), ("configured", "all", []))

                # Turn MCP off: restores exact initial bytes and removes receipt.
                disabled = self.mcp(agent, "off")
                self.assertEqual((disabled["mcp"], disabled["previous_mcp"]), ("off", "all"))
                self.assertFalse(mcp_setup.receipt_path(self.root, agent).exists())
                self.assertEqual(target.read_text(encoding="utf-8"), initial_text)

    def test_created_mcp_file_is_removed_when_turned_off_if_empty(self):
        for agent in ("codex", "claude", "cursor", "antigravity"):
            with self.subTest(agent=agent):
                configured = self.configure("--agent", agent, "--mcp", "core", "--no-path")
                target = Path(configured["mcp_settings"])
                self.assertTrue(target.is_file())
                self.mcp(agent, "off")
                self.assertFalse(target.exists())

    def test_claude_config_dir_scopes_mcp_file_inside_custom_profile(self):
        custom = self.home / "custom-claude"
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom)}):
            configured = self.configure("--agent", "claude", "--mcp", "core", "--no-path")
            self.assertEqual(configured["mcp_settings"], str(custom / ".claude.json"))
            self.assertTrue((custom / ".claude.json").is_file())
            self.assertFalse((self.home / ".claude.json").exists())
            self.mcp("claude", "off")
            self.assertFalse((custom / ".claude.json").exists())

    def test_unmanaged_richi_entry_is_reported_on_status_and_protected_from_overwrite(self):
        codex_cfg = self.home / ".codex/config.toml"
        codex_cfg.parent.mkdir(parents=True)
        manual_toml = '[mcp_servers.richi]\ncommand = "/custom/richi"\nargs = ["mcp"]\n'
        codex_cfg.write_text(manual_toml, encoding="utf-8")
        # Ordinary setup without --mcp succeeds and leaves manual MCP untouched.
        connected = self.configure("--agent", "codex", "--no-path")
        self.assertEqual(connected["mcp"], "unmanaged")
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), manual_toml)
        status = agent_setup.command(["--agent", "codex", "--status"])
        self.assertEqual((status["status"], status["mcp"]), ("configured", "unmanaged"))
        # Explicit --mcp core or --mcp off refuses to clobber or ignore the unmanaged entry.
        for mode in ("core", "all", "off"):
            with self.assertRaisesRegex(ConfigError, "unmanaged|Unmanaged"):
                self.mcp("codex", mode)
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), manual_toml)

        cursor_cfg = self.home / ".cursor/mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        manual_json = json.dumps({"mcpServers": {"richi": {"command": "/custom/richi", "args": ["mcp"]}}})
        cursor_cfg.write_text(manual_json, encoding="utf-8")
        self.configure("--agent", "cursor", "--no-path")
        self.assertEqual(agent_setup.command(["--agent", "cursor", "--status"])["mcp"], "unmanaged")
        for mode in ("core", "off"):
            with self.assertRaisesRegex(ConfigError, "unmanaged|Unmanaged"):
                self.mcp("cursor", mode)
        self.assertEqual(cursor_cfg.read_text(encoding="utf-8"), manual_json)

    def test_edited_managed_entry_and_edited_instructions_keep_safe_recovery(self):
        configured = self.configure("--agent", "cursor", "--mcp", "core", "--no-path")
        target = Path(configured["mcp_settings"])
        target.write_text(json.dumps({"mcpServers": {"richi": {"command": "tampered", "args": []}}}))
        with self.assertRaisesRegex(ConfigError, "edited or removed"):
            self.mcp("cursor", "all")
        row = next(item for item in agent_setup.agents_command(["--status"])["agents"] if item["agent"] == "cursor")
        self.assertEqual(row["status"], "conflict")

        # When instructions were edited by hand, --mcp off can still remove a clean MCP registration.
        codex = self.configure("--agent", "codex", "--mcp", "core", "--no-path")
        Path(codex["instructions"]).write_text("user edit without markers\n", encoding="utf-8")
        disabled = self.mcp("codex", "off")
        self.assertEqual((disabled["status"], disabled["mcp"]), ("repair_required", "off"))
        self.assertIn("agent_setup_problem", disabled)
        self.assertFalse(Path(codex["mcp_settings"]).exists())

    def test_codex_rejects_bare_keys_after_managed_block_that_would_attach_to_richi_table(self):
        codex = self.configure("--agent", "codex", "--mcp", "core", "--no-path")
        cfg = Path(codex["mcp_settings"])
        base_text = cfg.read_text(encoding="utf-8")
        cfg.write_text('[mcp_servers.other]\ncommand = "other"\n\n' + base_text + 'stray_key = "oops"\n', encoding="utf-8")
        for mode in ("all", "off"):
            with self.assertRaisesRegex(ConfigError, "attaches to \\[mcp_servers\\.richi\\]"):
                self.mcp("codex", mode)
            with patch.object(mcp_setup, "_toml_reader", return_value=None):
                with self.assertRaisesRegex(ConfigError, "attaches to \\[mcp_servers\\.richi\\]"):
                    self.mcp("codex", mode)
        # A valid subsequent [table] header after # richi:mcp:end is preserved cleanly on --mcp off.
        cfg.write_text(base_text + '\n[another_section]\nflag = true\n', encoding="utf-8")
        self.mcp("codex", "off")
        self.assertEqual(cfg.read_text(encoding="utf-8").strip(), '[another_section]\nflag = true')

    def test_fallback_toml_scanner_and_status_with_mcp_off_and_default_claude_env(self):
        with patch.object(mcp_setup, "_toml_reader", return_value=None):
            for positive in (
                b'[mcp_servers.richi]\ncommand = "x"\n',
                b'[[mcp_servers.richi]]\ncommand = "x"\n',
                b'mcp_servers.richi.command = "x"\n',
                b'[mcp_servers]\n"richi" = { command = "x" }\n',
            ):
                self.assertTrue(mcp_setup._toml_has_richi(positive), positive)
            for negative in (
                b'# [mcp_servers.richi]\nlabel = "a # not comment [mcp_servers.richi]"\n',
                b'[other]\nrichi = "not mcp"\n',
            ):
                self.assertFalse(mcp_setup._toml_has_richi(negative), negative)
        # Read-only --mcp off --status reports disabled/unmanaged rather than planned or write-refusal ConfigError.
        self.configure("--agent", "cursor", "--no-path")
        clean_status = agent_setup.command(["--agent", "cursor", "--mcp", "off", "--status"])
        self.assertEqual((clean_status["status"], clean_status["mcp"]), ("disabled", "off"))
        cursor_cfg = self.home / ".cursor/mcp.json"
        cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
        cursor_cfg.write_text(json.dumps({"mcpServers": {"richi": {"command": "/custom/richi", "args": ["mcp"]}}}))
        unmanaged_status = agent_setup.command(["--agent", "cursor", "--mcp", "off", "--status"])
        self.assertEqual((unmanaged_status["status"], unmanaged_status["mcp"]), ("unmanaged", "unmanaged"))
        # CLAUDE_CONFIG_DIR pointing to default ~/.claude stays consistent with unset CLAUDE_CONFIG_DIR.
        self.configure("--agent", "claude", "--mcp", "core", "--no-path")
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")}):
            st = agent_setup.command(["--agent", "claude", "--status"])
            self.assertEqual((st["status"], st["mcp"]), ("configured", "core"))
            self.mcp("claude", "off")
        self.assertFalse((self.home / ".claude.json").exists())

    def test_installer_error_labels_when_disabling_hooks_and_mcp(self):
        prefix = self.home / "err-install"
        args = argparse.Namespace(no_path=True, replace_skill=False)
        console = prefix / "bin/richi"
        with patch.object(installer, "_run", side_effect=[
            "--checkpoint-hooks --mcp",
            '{"status":"repair_required","agent_setup_problem":"edited CLAUDE.md"}',
        ]):
            with self.assertRaisesRegex(ConfigError, "Checkpoint hooks and MCP server disabled"):
                installer._connect(console, args, "claude", "off", "off")

    def test_installer_previews_and_forwards_mcp_option(self):
        prefix = self.home / "fresh-install"
        args = argparse.Namespace(yes=True, dry_run=True, prefix=prefix, version=None, wheel=None,
                                  manifest=None, no_path=True, replace_skill=False,
                                  agent="antigravity", checkpoint_hooks="remind", mcp="core")
        with contextlib.redirect_stderr(io.StringIO()):
            plan = installer.install(args)
        self.assertEqual((plan["mcp"], plan["mcp_settings"]),
                         ("core", str(self.home / ".gemini/config/mcp_config.json")))
        console = prefix / "bin/richi"
        with patch.object(installer, "_run", side_effect=[
            "--checkpoint-hooks --mcp",
            '{"status":"configured","checkpoint_hooks":"remind","mcp":"core"}',
        ]) as run:
            result = installer._connect(console, args, "antigravity", "remind", "core")
        self.assertEqual(result["mcp"], "core")
        self.assertEqual(run.call_args_list[-1].args[0], [
            console, "setup", "--yes", "--agent", "antigravity", "--no-path",
            "--checkpoint-hooks", "remind", "--mcp", "core",
        ])


if __name__ == "__main__":
    unittest.main()
