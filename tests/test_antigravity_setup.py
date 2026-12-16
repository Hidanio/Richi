"""Exercise local Antigravity setup, detection and rule protection in disposable profiles."""
import copy
import json
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

import test_agent_setup
from richi_launcher import agent_setup, antigravity_setup, installation
from richi_launcher.config import ConfigError


class AntigravitySetupTests(test_agent_setup.AgentSetupFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.profile = self.home / ".gemini/config"
        self.rule = self.profile / "rules/richi.md"
        self.legacy_rule = self.profile / "rules/richi-project-memory.md"
        self.skill = self.profile / "skills/richi"

    def connect(self, *extra):
        return self.configure("--agent", "antigravity", *extra)

    def test_discovery_checks_antigravity_paths_and_mac_app_not_bare_gemini_cli(self):
        system = self.home / "system/Applications"
        # A bare ~/.gemini/skills profile belongs to Gemini CLI, not Antigravity.
        (self.home / ".gemini/skills").mkdir(parents=True)
        with patch.object(antigravity_setup, "SYSTEM_APPLICATIONS", system), \
             patch.object(shutil, "which", return_value=None), patch.object(sys, "platform", "darwin"):
            self.assertFalse(antigravity_setup.detected())
            for directory in (system, self.home / "Applications"):
                executable = directory / "Antigravity.app/Contents/MacOS/Antigravity"
                executable.parent.mkdir(parents=True)
                executable.touch(mode=0o644)
                self.assertFalse(antigravity_setup.detected())
                executable.chmod(0o755)
                self.assertTrue(antigravity_setup.detected())
                with patch.object(sys, "platform", "linux"):
                    self.assertFalse(antigravity_setup.detected())
                executable.unlink()
            wrapper = self.home / ".gemini/antigravity/bin/agy"
            wrapper.parent.mkdir(parents=True)
            # ~/.gemini/antigravity itself marks an Antigravity installation.
            self.assertTrue(antigravity_setup.detected())
            shutil.rmtree(self.home / ".gemini/antigravity")
            self.assertFalse(antigravity_setup.detected())
            app_dir = self.home / "custom-agy-data"
            app_dir.mkdir()
            with patch.dict("os.environ", {"ANTIGRAVITY_APP_DATA_DIR": str(app_dir)}):
                self.assertTrue(antigravity_setup.detected())
            loop = self.home / "loop-agy"
            loop.symlink_to(loop)
            for rejected in ("relative/path", "~", "~/.gemini/antigravity", "/", str(self.home), str(loop)):
                with self.subTest(rejected=rejected), patch.dict("os.environ", {"ANTIGRAVITY_APP_DATA_DIR": rejected}):
                    self.assertFalse(antigravity_setup.detected())
            with patch.object(antigravity_setup.os, "environ",
                              dict(antigravity_setup.os.environ, ANTIGRAVITY_APP_DATA_DIR="/bad\x00path")):
                self.assertFalse(antigravity_setup.detected())
            for target in (Path("/"), self.home):
                bad_link = self.home / ".gemini/antigravity-ide"
                bad_link.symlink_to(target)
                self.assertFalse(antigravity_setup.detected())
                bad_link.unlink()
        with patch.object(antigravity_setup, "SYSTEM_APPLICATIONS", system), \
             patch.object(shutil, "which", side_effect=lambda name: "/usr/bin/antigravity" if name == "antigravity" else None):
            self.assertTrue(antigravity_setup.detected())
        with patch.object(antigravity_setup, "SYSTEM_APPLICATIONS", system), \
             patch.object(shutil, "which", return_value=None), \
             patch.object(Path, "is_dir", side_effect=PermissionError("sandbox denied")):
            self.assertFalse(antigravity_setup.detected())
        self.assertFalse(self.profile.exists())

    def test_setup_preserves_user_rules_and_repeated_setup_is_idempotent(self):
        before = self.paths()
        agent_setup.command(["--agent", "antigravity", "--dry-run"])
        self.assertEqual(before, self.paths())
        self.profile.mkdir(parents=True)
        agents_md = self.profile / "AGENTS.md"
        gemini_md = self.profile / "GEMINI.md"
        agents_md.write_bytes(b"# Personal Antigravity rules\n")
        gemini_md.write_bytes(b"# Gemini rules\n")
        self.connect()
        self.assertEqual(agents_md.read_bytes(), b"# Personal Antigravity rules\n")
        self.assertEqual(gemini_md.read_bytes(), b"# Gemini rules\n")
        rule = self.rule.read_text(encoding="utf-8")
        self.assertTrue(rule.startswith("---\ntrigger: always_on\n---\n"))
        self.assertIn("ANTIGRAVITY_CONVERSATION_ID", rule)
        self.assertIn("antigravity:<conversation_id>", rule)
        self.assertIn("chat_id_required", rule)
        self.assertIn("swarm worker", rule)
        self.assertIn("/automation", rule)
        self.assertIn("worktree", rule)
        self.assertIn("unsandboxed execution", rule)
        self.assertIn("`richi` skill", rule)
        self.assertLessEqual(len(self.rule.read_bytes()), antigravity_setup.INSTRUCTION_LIMIT)
        self.assertTrue(self.skill.is_symlink())
        self.assertTrue((self.skill / "SKILL.md").is_file())
        stored = {p: p.read_bytes() for p in (self.rule, self.root / agent_setup.MANIFEST,
                                               self.profile / "hooks.json", self.profile / "richi/antigravity/checkpoint_bridge.py")}
        self.connect()
        for path, data in stored.items():
            self.assertEqual(path.read_bytes(), data, str(path))
        status = agent_setup.command(["--agent", "antigravity", "--status"])
        self.assertEqual((status["status"], status["changes"]), ("configured", []))
        discovered = agent_setup.agents_command(["--status"])["agents"]
        self.assertIn({"agent": "antigravity", "detected": True, "status": "configured",
                       "checkpoint_hooks": "remind"}, discovered)
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.home / ".cursor").exists())
        self.assertFalse(list(self.home.rglob("*.sqlite3")))

    def test_foreign_or_edited_rule_and_existing_skill_are_protected(self):
        self.rule.parent.mkdir(parents=True)
        original = b"---\ntrigger: manual\n---\nUser rule\n"
        self.rule.write_bytes(original)
        before = self.paths()
        with self.assertRaises(ConfigError):
            self.connect()
        self.assertEqual(self.rule.read_bytes(), original)
        self.assertEqual(self.paths(), before)
        self.rule.unlink()

        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("custom skill", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "--replace-skill"):
            self.connect()
        self.connect("--replace-skill")
        backup, = (self.profile / "richi-skill-backups").glob("richi-*")
        self.assertEqual((backup / "SKILL.md").read_text(encoding="utf-8"), "custom skill")

        edited = self.rule.read_bytes().replace(b"always_on", b"manual", 1)
        self.rule.write_bytes(edited)
        with self.assertRaises(ConfigError):
            self.connect()
        self.assertEqual(self.rule.read_bytes(), edited)

        with self.assertRaisesRegex(ConfigError, "24 KB"):
            antigravity_setup.instruction_file(b"x" * antigravity_setup.INSTRUCTION_LIMIT)

        # Even with an edited instruction, the user can still disable hook delivery.
        self.connect("--checkpoint-hooks", "off")
        self.assertFalse((self.profile / "richi/antigravity/checkpoint_bridge.py").exists())
        # Competing richi skill inside an enabled Antigravity plugin blocks setup until reconciled.
        self.rule.unlink()
        self.skill.unlink()
        records_path = self.root / agent_setup.MANIFEST
        records_path.unlink()
        plugin_skill = self.profile / "plugins/migrated/skills/richi"
        plugin_skill.mkdir(parents=True)
        (self.profile / "plugins/migrated/plugin.json").write_text('{"name": "migrated"}\n', encoding="utf-8")
        (plugin_skill / "SKILL.md").write_text("---\nname: richi\ndescription: Migrated\n---\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "Another skill named richi is visible to antigravity"):
            self.connect()
        shutil.rmtree(self.profile / "plugins")
        self.connect()
        self.assertEqual(agent_setup.rules_setup_notices(), [])
        import json
        manifest = json.loads(records_path.read_text(encoding="utf-8"))
        manifest["agents"]["antigravity"]["block_sha256"] = "0" * 64
        records_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual([n["agent"] for n in agent_setup.rules_setup_notices()], ["antigravity"])

    def test_release_updates_and_rollbacks_keep_antigravity_skill_in_sync(self):
        self.connect()
        rule_bytes = self.rule.read_bytes()
        previous = installation._state(self.ctx)
        candidate = self.next_state()
        new_site = Path(candidate["generations"][candidate["current"]]["site"])
        # Older releases whose catalogs lack Antigravity cannot drop its setup.
        with self.assertRaisesRegex(ConfigError, "cannot maintain"):
            installation._activate(self.ctx, candidate, "updated")
        for site in (self.site, new_site):
            launcher = site / "richi_launcher"
            shutil.copyfile(Path(antigravity_setup.__file__), launcher / "antigravity_setup.py")
            (launcher / "agent_adapters.py").write_text("AGENTS = {'antigravity': ('antigravity_setup', 1)}\n")
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, candidate, "updated")
            self.assertIn("Synthetic release 0.2.0", (self.skill / "SKILL.md").read_text(encoding="utf-8"))
            previous["generations"].update(candidate["generations"])
            previous["previous"] = candidate["current"]
            installation._activate(self.ctx, previous, "rolled_back")
        self.assertIn("Synthetic release 0.1.0", (self.skill / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(self.rule.read_bytes(), rule_bytes)

    def test_migrates_legacy_rule_path_on_refresh_and_next_update_while_protecting_edits(self):
        # Simulate Richi 1.4.0 (SCHEMA = 7, --with-rules, pre-ecosystem skill) connected at richi-project-memory.md.
        skill_140 = "---\nname: richi\ndescription: Richi 1.4.0\n---\n# Richi\nchat current --with-rules PATH\n"
        (self.site / "richi_launcher/agent_skill/SKILL.md").write_text(skill_140, encoding="utf-8")
        (self.site / "richi/memory.py").write_text("VERSION = 2\nSCHEMA = 7\n", encoding="utf-8")
        self.connect()
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())
        self.legacy_rule.chmod(0o640)
        self.assertIn(b"## Richi project memory\n", self.legacy_rule.read_bytes())

        # A frozen 1.4.0 updater activates 1.5.0 (SCHEMA = 8, ecosystem skill) while retaining the 1.4.0 rule file.
        candidate = self.next_state()
        new_site = Path(candidate["generations"][candidate["current"]]["site"])
        (new_site / "richi/memory.py").write_text("VERSION = 2\nSCHEMA = 8\n", encoding="utf-8")
        for site in (self.site, new_site):
            launcher = site / "richi_launcher"
            shutil.copyfile(Path(antigravity_setup.__file__), launcher / "antigravity_setup.py")
            (launcher / "agent_adapters.py").write_text("AGENTS = {'antigravity': ('antigravity_setup', 1)}\n")
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, candidate, "updated")
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())

        # Read-only status stays configured right after the frozen update, while chat current offers immediate refresh.
        status = agent_setup.command(["--agent", "antigravity", "--status"])
        self.assertEqual((status["status"], status["changes"]), ("configured", []))
        self.assertEqual([n["agent"] for n in agent_setup.rules_setup_notices()], ["antigravity"])

        # Hand-edited legacy rule and pre-existing foreign richi.md are both protected.
        original_legacy = self.legacy_rule.read_bytes()
        self.legacy_rule.write_bytes(original_legacy + b"\n# User note\n")
        with self.assertRaisesRegex(ConfigError, "edited or removed"):
            self.connect()
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())
        self.legacy_rule.write_bytes(original_legacy)

        self.rule.write_bytes(b"foreign rule")
        with self.assertRaisesRegex(ConfigError, "Another file owns"):
            self.connect()
        self.assertEqual(self.rule.read_bytes(), b"foreign rule")
        self.assertEqual(self.legacy_rule.read_bytes(), original_legacy)
        self.rule.unlink()

        # Explicit setup migrates richi-project-memory.md -> richi.md atomically and upgrades the block.
        planned = agent_setup.command(["--agent", "antigravity", "--dry-run"])
        self.assertIn(str(self.legacy_rule), planned["changes"])
        self.assertIn(str(self.rule), planned["changes"])
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())

        # Uncommitted journal recovery restores richi-project-memory.md (preserving 0o640) and unlinks richi.md.
        from richi_launcher import setup_files
        _, ops = agent_setup.plan(self.ctx, agent="antigravity")
        setup_files.begin(self.ctx, ops)
        self.assertFalse(self.legacy_rule.exists())
        self.assertTrue(self.rule.is_file())
        setup_files.recover(self.ctx)
        self.assertTrue(self.legacy_rule.is_file())
        self.assertFalse(self.rule.exists())
        self.assertEqual(self.legacy_rule.read_bytes(), original_legacy)
        self.assertEqual(self.legacy_rule.stat().st_mode & 0o777, 0o640)

        self.connect()
        self.assertFalse(self.legacy_rule.exists())
        self.assertTrue(self.rule.is_file())
        self.assertEqual(self.rule.stat().st_mode & 0o777, 0o640)
        migrated_text = self.rule.read_text(encoding="utf-8")
        self.assertIn("\n## Richi\n", migrated_text)
        self.assertIn("richi artifact put", migrated_text)
        self.assertIn("writing_skill", migrated_text)
        self.assertIn("richi cleanup start", migrated_text)
        self.assertIn("richi tracker", migrated_text)
        self.assertIn("task.md", migrated_text)
        self.assertIn("delegating Richi work (memory,\nartifacts, tasks or scenarios)", migrated_text)
        self.assertEqual(agent_setup.rules_setup_notices(), [])
        self.assertEqual((agent_setup.command(["--agent", "antigravity", "--status"])["status"],
                          agent_setup.command(["--agent", "antigravity", "--status"])["changes"]), ("configured", []))

        # Stray duplicate legacy rule alongside richi.md is rejected so two always_on rules cannot run together.
        self.legacy_rule.write_bytes(original_legacy)
        with self.assertRaisesRegex(ConfigError, "two Richi rules"):
            self.connect()
        self.legacy_rule.unlink()

    def test_mixed_multi_agent_migration_new_agent_setup_dev_switch_and_next_update(self):
        # Start on pre-PR 1.4/main skill (even with "richi artifact put" present, no ECOSYSTEM_PROTOCOL)
        # with codex and a custom CLAUDE_CONFIG_DIR connected.
        skill_140 = (
            "---\nname: richi\ndescription: Richi 1.4.0\n---\n# Richi\n"
            "chat current --with-rules PATH\nrichi artifact put\n"
        )
        (self.site / "richi_launcher/agent_skill/SKILL.md").write_text(skill_140, encoding="utf-8")
        (self.site / "richi/memory.py").write_text("VERSION = 2\nSCHEMA = 7\n", encoding="utf-8")
        (self.site / "richi_launcher/agent_setup.py").write_text("PROTOCOL = 1\nDEV_SKILL_PROTOCOL = 1\n")
        custom_claude = self.home / "custom-claude"
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(custom_claude)}):
            self.configure()
            self.configure("--agent", "claude")

        # Frozen 1.4.0 updater activates 1.5.0 (SCHEMA = 8, ECOSYSTEM_PROTOCOL = 1).
        first = self.next_state()
        first_site = Path(first["generations"][first["current"]]["site"])
        (first_site / "richi/memory.py").write_text("VERSION = 2\nSCHEMA = 8\n", encoding="utf-8")
        (first_site / "richi_launcher/agent_setup.py").write_text(
            "PROTOCOL = 1\nDEV_SKILL_PROTOCOL = 1\nECOSYSTEM_PROTOCOL = 1\n")
        for site in (self.site, first_site):
            launcher = site / "richi_launcher"
            for mod in ("codex_setup.py", "antigravity_setup.py"):
                shutil.copyfile(Path(antigravity_setup.__file__).parent / mod, launcher / mod)
            (launcher / "agent_adapters.py").write_text(
                "AGENTS = {'codex': ('codex_setup', 1), 'claude': ('claude_setup', 1), "
                "'antigravity': ('antigravity_setup', 1)}\n")
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, first, "updated")

        # Refresh codex only (creating a mixed migrated/unmigrated records state), then connect antigravity fresh.
        self.configure()
        self.connect()
        self.assertTrue(self.rule.is_file())
        self.assertFalse(self.legacy_rule.exists())
        self.assertIn("richi artifact put", self.rule.read_text(encoding="utf-8"))
        claude_notices = agent_setup.rules_setup_notices()
        self.assertEqual([n["agent"] for n in claude_notices], ["claude"])
        self.assertIn("CLAUDE_CONFIG_DIR=", claude_notices[0]["next_command"])
        self.assertIn(str(custom_claude), claude_notices[0]["next_command"])
        self.assertEqual(agent_setup.command(["--status"])["status"], "configured")
        self.assertEqual(agent_setup.command(["--agent", "antigravity", "--status"])["status"], "configured")
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(custom_claude)}):
            self.assertEqual(agent_setup.command(["--agent", "claude", "--status"])["status"], "configured")
            self.assertEqual(agent_setup.rules_setup_notices()[0]["next_command"],
                             "richi setup --agent claude --yes")

        # Damaged non-string instructions in manifest must not crash rules_setup_notices().
        manifest_path = self.root / agent_setup.MANIFEST
        saved_manifest = manifest_path.read_bytes()
        damaged = json.loads(saved_manifest)
        damaged["agents"]["antigravity"]["instructions"] = 123
        manifest_path.write_text(json.dumps(damaged), encoding="utf-8")
        self.assertEqual(agent_setup.rules_setup_notices(), [])
        with self.assertRaises(ConfigError):
            agent_setup._records(self.ctx)
        manifest_path.write_bytes(saved_manifest)

        # Dev skill switching preserves the mixed instruction states cleanly.
        checkout = self.home / "checkout"
        shutil.copytree(first_site / "richi_launcher/agent_skill", checkout / "skills/richi")
        (checkout / "src/richi").mkdir(parents=True)
        for name in ("pyproject.toml", "src/richi/__init__.py", "src/richi/memory.py", "src/richi/serve.py"):
            (checkout / name).write_text("", encoding="utf-8")
        self.assertEqual(agent_setup.switch_skills(True, checkout)["status"], "changed")
        self.assertEqual(agent_setup.switch_skills(False, None)["status"], "changed")
        self.assertTrue(self.rule.is_file())
        self.assertFalse(self.legacy_rule.exists())

        # Next update (1.5.0 -> 1.5.1) upgrades remaining unmigrated claude automatically even without CLAUDE_CONFIG_DIR
        # and even if SKILL.md rewords migration_required (thanks to ECOSYSTEM_PROTOCOL = 1).
        generation = "v0.3.0-test"
        prefix = self.root / "versions" / generation
        second_site = prefix / "site"
        self.package(second_site, "0.3.0")
        reworded = (second_site / "richi_launcher/agent_skill/SKILL.md").read_text(encoding="utf-8").replace(
            "migration_required", "schema_upgrade_needed"
        )
        (second_site / "richi_launcher/agent_skill/SKILL.md").write_text(reworded, encoding="utf-8")
        (second_site / "richi/memory.py").write_text("VERSION = 2\nSCHEMA = 8\n", encoding="utf-8")
        (second_site / "richi_launcher/agent_setup.py").write_text(
            "PROTOCOL = 1\nDEV_SKILL_PROTOCOL = 1\nECOSYSTEM_PROTOCOL = 1\n")
        for mod in ("codex_setup.py", "antigravity_setup.py"):
            shutil.copyfile(Path(antigravity_setup.__file__).parent / mod, second_site / "richi_launcher" / mod)
        (second_site / "richi_launcher/agent_adapters.py").write_text(
            "AGENTS = {'codex': ('codex_setup', 1), 'claude': ('claude_setup', 1), "
            "'antigravity': ('antigravity_setup', 1)}\n")
        prev_gen = first["current"]
        first["generations"][generation] = {"kind": "release", "version": "0.3.0",
                                            "prefix": str(prefix), "site": str(second_site)}
        first["previous"], first["current"] = prev_gen, generation
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.home / "ambient-other")}), \
             patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, first, "updated")
        self.assertIn("richi artifact put", (custom_claude / "CLAUDE.md").read_text(encoding="utf-8"))
        self.assertEqual(agent_setup.rules_setup_notices(), [])

        # Rollback from 1.5.1 back to 1.5.0 keeps richi.md and ecosystem blocks intact.
        rolled = copy.deepcopy(first)
        rolled["current"], rolled["previous"] = prev_gen, None
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, rolled, "rolled_back")
        self.assertTrue(self.rule.is_file())
        self.assertFalse(self.legacy_rule.exists())
        self.assertIn("richi artifact put", self.rule.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
