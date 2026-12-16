"""Global integration preserves unrelated bytes; every home and package is synthetic."""
import copy
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import richi_bootstrap
import richi_launcher
from richi_launcher import agent_setup, installation, setup_files
from richi_launcher.config import ConfigError


class AgentSetupFixture:
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-agent-setup-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.prefix = self.home / "venv"
        self.site = self.prefix / "lib/python3.9/site-packages"
        self.site.mkdir(parents=True)
        self.package(self.site, "0.1.0")
        (self.site / "richi_bootstrap.py").write_text("AGENT_SETUP_PROTOCOL = 1\n")
        (self.prefix / "bin").mkdir()
        (self.prefix / "bin/python").write_text("fixture")
        (self.prefix / "bin/richi").write_text("fixture")
        (self.prefix / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
        info = self.site / "richi-0.1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text("Name: richi\nVersion: 0.1.0\n")
        self.ctx = {"prefix": str(self.prefix), "original_prefix": str(self.prefix),
                    "site": str(self.site), "bootstrap": str(self.site / "richi_bootstrap.py"),
                    "root": str(self.home / "data/installations/setup-test")}
        self.root = Path(self.ctx["root"])
        environment = {"HOME": str(self.home), "SHELL": "/bin/zsh",
                       "CODEX_HOME": str(self.home / ".codex")}
        for item in (patch.dict(os.environ, environment, clear=True),
                     patch.object(installation, "_context", return_value=self.ctx),
                     patch.object(richi_bootstrap, "context", return_value=self.ctx)):
            item.start()
            self.addCleanup(item.stop)

    def package(self, site, version):
        (site / "richi").mkdir(parents=True)
        (site / "richi/__init__.py").write_text('__version__ = "' + version + '"\n')
        (site / "richi/memory.py").write_text("VERSION = 2\n")
        launcher = site / "richi_launcher"
        launcher.mkdir()
        (launcher / "cli.py").write_text("# fixture\n")
        (launcher / "agent_setup.py").write_text("PROTOCOL = 1\n")
        shutil.copyfile(Path(richi_launcher.__file__).parent / "claude_setup.py", launcher / "claude_setup.py")
        source = Path(richi_launcher.__file__).parent / "agent_skill"
        shutil.copytree(source, launcher / "agent_skill")
        with (launcher / "agent_skill/SKILL.md").open("a") as stream:
            stream.write("\nSynthetic release " + version + "\n")

    def configure(self, *args):
        return agent_setup.command(["--yes", *args])

    def paths(self):
        return set(self.home.rglob("*"))

    def next_state(self):
        state = copy.deepcopy(installation._state(self.ctx))
        generation = "v0.2.0-test"
        prefix = self.root / "versions" / generation
        site = prefix / "site"
        self.package(site, "0.2.0")
        state["generations"][generation] = {"kind": "release", "version": "0.2.0", "prefix": str(prefix), "site": str(site)}
        state["previous"], state["current"] = state["current"], generation
        return state


class AgentSetupTests(AgentSetupFixture, unittest.TestCase):
    def test_existing_managed_codex_block_can_be_refreshed_after_frozen_update(self):
        configured = self.configure()
        path = Path(configured["instructions"])
        current = path.read_bytes()
        record = agent_setup._load(self.ctx)
        modern = agent_setup._block(record["command"])
        old = agent_setup._block(record["command"], name=agent_setup.LEGACY_NAME).replace(
            b"`project-memory` skill", b"`richi` skill")
        path.write_bytes(current.replace(modern, old))
        manifest = self.root / agent_setup.MANIFEST
        data = json.loads(manifest.read_bytes())
        data["block_sha256"] = setup_files.digest(old)
        manifest.write_text(json.dumps(data))
        notice, = agent_setup.rules_setup_notices()
        self.assertEqual(notice["next_command"], "richi setup --agent codex --yes")
        self.configure()
        self.assertIn(b"chat current --with-rules PATH", path.read_bytes())
        self.assertIn(b"chat bind NAME --with-rules PATH", path.read_bytes())
        self.assertIn(b"richi --project-path PATH rules check branch-name NAME", path.read_bytes())
        self.assertIn(b"richi artifact put", path.read_bytes())
        self.assertIn(b"writing_skill", path.read_bytes())
        self.assertIn(b"richi cleanup start", path.read_bytes())
        self.assertEqual(agent_setup.rules_setup_notices(), [])

    def test_task_rule_instructions_follow_the_skill_across_a_frozen_update(self):
        configured = self.configure()
        path = Path(configured["instructions"])
        before = path.read_bytes()
        skill = Path(configured["skill"]) / "SKILL.md"
        self.assertIn("Synthetic release 0.1.0", skill.read_text())
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, self.next_state(), "updated")
        self.assertEqual(path.read_bytes(), before)
        instructions = skill.read_text()
        self.assertIn("Synthetic release 0.2.0", instructions)
        self.assertIn("rules show --task TASK --revision N --claim-id CLAIM_ID", instructions)
        self.assertIn("task_rules.rules", instructions)
        self.assertIn("other_task_rules_disabled", instructions)
        status = agent_setup.command(["--status"])
        self.assertEqual((status["status"], status["changes"]), ("configured", []))
        self.assertEqual(agent_setup.rules_setup_notices(), [])

    def test_pre_rules_branded_rollback_window_keeps_status_configured_until_next_update(self):
        # Simulate v1.2.1 (branded richi skill, pre-rules instructions) -> v1.2.2 -> v1.2.3.
        pre_rules_skill = "---\nname: richi\ndescription: Richi 1.2.1\n---\n# Richi\n"
        (self.site / "richi_launcher/agent_skill/SKILL.md").write_text(pre_rules_skill, encoding="utf-8")
        configured = self.configure()
        instructions = Path(configured["instructions"])
        self.assertNotIn(b"--with-rules", instructions.read_bytes())
        self.assertIn(b"`richi` skill", instructions.read_bytes())

        first = self.next_state()
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, first, "updated")
        # While previous is v1.2.1, instructions stay rollback-compatible and status is configured.
        self.assertEqual(agent_setup.command(["--status"])["status"], "configured")
        self.assertEqual(agent_setup.command(["--status"])["changes"], [])
        self.assertEqual(agent_setup.rules_setup_notices(), [])
        self.assertNotIn(b"--with-rules", instructions.read_bytes())

        # Once both current and previous support --with-rules, activation upgrades the block.
        generation = "v0.3.0-test"
        prefix = self.root / "versions" / generation
        site = prefix / "site"
        self.package(site, "0.3.0")
        first["generations"][generation] = {"kind": "release", "version": "0.3.0",
                                            "prefix": str(prefix), "site": str(site)}
        first["previous"], first["current"] = first["current"], generation
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, first, "updated")
        self.assertIn(b"chat current --with-rules PATH", instructions.read_bytes())
        self.assertEqual(agent_setup.command(["--status"])["status"], "configured")
        self.assertEqual(agent_setup.command(["--status"])["changes"], [])
        self.assertEqual(agent_setup.rules_setup_notices(), [])

    def test_preserves_exact_user_bytes_and_repeated_setup_is_idempotent(self):
        instructions = self.home / ".codex/AGENTS.md"
        instructions.parent.mkdir()
        original = b"# Personal\r\nUse my conventions.\r\nNo final newline"
        instructions.write_bytes(original)
        instructions.chmod(0o640)
        result = self.configure()
        self.assertEqual(result["status"], "configured")
        first = instructions.read_bytes()
        self.assertTrue(first.startswith(original))
        self.assertEqual(first.count(agent_setup.START), 1)
        before = self.paths()
        self.configure()
        self.assertEqual(instructions.read_bytes(), first)
        self.assertEqual(self.paths(), before)
        self.assertEqual(instructions.stat().st_mode & 0o777, 0o640)
        self.assertFalse(list(self.home.rglob("*.sqlite3")))
        self.assertEqual(agent_setup.command(["--status"])["status"], "configured")

    def test_nonempty_override_is_the_effective_instruction_file(self):
        directory = self.home / ".codex"
        directory.mkdir()
        (directory / "AGENTS.md").write_text("base")
        (directory / "AGENTS.override.md").write_text("override")
        result = self.configure()
        self.assertEqual(result["instructions"], str(directory / "AGENTS.override.md"))
        self.assertEqual((directory / "AGENTS.md").read_text(), "base")

    def test_bash_login_setup_does_not_shadow_existing_user_settings(self):
        profile = self.home / ".bash_login"
        profile.write_bytes(b"# User startup\nexport EXAMPLE=1\n")
        with patch.dict(os.environ, SHELL="/bin/bash"):
            self.configure()
        self.assertFalse((self.home / ".bash_profile").exists())
        self.assertTrue(profile.read_bytes().startswith(b"# User startup\nexport EXAMPLE=1\n"))
        self.assertIn(agent_setup.PATH_START, profile.read_bytes())

    def test_dry_run_has_no_filesystem_side_effects(self):
        before = self.paths()
        result = agent_setup.command(["--dry-run"])
        self.assertEqual(result["status"], "planned")
        self.assertIn(str(self.home / ".codex/hooks.json"), result["changes"])
        self.assertIn(str(self.home / ".codex/richi/codex/checkpoint_bridge.py"), result["changes"])
        self.assertEqual(self.paths(), before)

    def test_readers_wait_for_first_setup_and_report_an_interrupted_transaction(self):
        from concurrent.futures import ThreadPoolExecutor
        import fcntl
        from threading import Event

        waiting = Event()
        flock = fcntl.flock

        def observe_lock(fd, mode):
            if mode == fcntl.LOCK_SH:
                waiting.set()
            return flock(fd, mode)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(fcntl, "flock", observe_lock):
            with installation._locked(self.ctx), installation._locked(self.ctx, state=True):
                _, ops = agent_setup.plan(self.ctx, agent="cursor")
                # Leave user files and their journal as after a crash before the manifest.
                setup_files.begin(self.ctx, ops)
                manifest = next(op for op in ops if Path(op["path"]).name == agent_setup.MANIFEST)
                setup_files.replace(manifest["path"], manifest["after"], manifest["before"])
                reader = pool.submit(agent_setup.command, ["--agent", "cursor", "--status"])
                self.assertTrue(waiting.wait(5))
                self.assertFalse(reader.done())
            self.assertEqual(reader.result(timeout=5)["status"], "recovery_required")
        self.assertEqual(agent_setup.command(["--agent", "cursor", "--dry-run"])["status"], "recovery_required")
        items = agent_setup.agents_command(["--status"])["agents"]
        self.assertEqual(next(item["status"] for item in items if item["agent"] == "cursor"), "recovery_required")
        self.assertTrue((self.root / setup_files.JOURNAL).is_file())
        self.assertEqual(self.configure("--agent", "cursor")["status"], "configured")

    def test_conflicting_command_does_not_modify_instructions(self):
        command = self.home / ".local/bin/richi"
        command.parent.mkdir(parents=True)
        command.write_text("not Richi")
        before = self.paths()
        with self.assertRaisesRegex(ConfigError, "Another command"):
            self.configure()
        self.assertEqual(self.paths(), before)
        self.assertEqual(command.read_text(), "not Richi")

    def test_existing_skill_requires_explicit_backup_and_preserves_edits(self):
        skill = self.home / ".agents/skills/richi"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("personal skill")
        with self.assertRaisesRegex(ConfigError, "--replace-skill"):
            self.configure()
        self.configure("--replace-skill")
        backup, = (self.home / ".agents/richi-skill-backups").glob("richi-*")
        self.assertEqual((backup / "SKILL.md").read_text(), "personal skill")
        self.assertTrue(skill.is_symlink())

    def test_external_skill_symlink_is_backed_up_without_touching_target(self):
        external = self.home / "source-skill"
        external.mkdir()
        (external / "SKILL.md").write_text("source")
        skill = self.home / ".agents/skills/richi"
        skill.parent.mkdir(parents=True)
        skill.symlink_to(external)
        self.configure("--replace-skill")
        self.assertEqual((external / "SKILL.md").read_text(), "source")
        backup, = (self.home / ".agents/richi-skill-backups").glob("richi-*")
        self.assertEqual(backup.resolve(), external)

    def test_symlinked_instructions_are_not_overwritten(self):
        destination = self.home / "personal.md"
        destination.write_text("preserve me")
        instruction = self.home / ".codex/AGENTS.md"
        instruction.parent.mkdir()
        instruction.symlink_to(destination)
        with self.assertRaisesRegex(ConfigError, "regular files"):
            self.configure()
        self.assertEqual(destination.read_text(), "preserve me")

    def test_duplicate_and_edited_managed_blocks_are_rejected(self):
        self.configure()
        instruction = self.home / ".codex/AGENTS.md"
        data = instruction.read_bytes()
        instruction.write_bytes(data.replace(b"project continuity", b"custom continuity"))
        with self.assertRaisesRegex(ConfigError, "edited"):
            self.configure()
        instruction.write_bytes(data + data)
        with self.assertRaisesRegex(ConfigError, "duplicate"):
            self.configure()

    def test_changed_profile_and_new_override_are_not_silently_ignored(self):
        self.configure()
        other_home = self.home / "different-home"
        with patch.dict(os.environ, HOME=str(other_home)), self.assertRaisesRegex(ConfigError, "skill directory"):
            self.configure()
        self.assertFalse(other_home.exists())
        shell = self.home / ".zshrc"
        shell.write_text("my own PATH")
        with self.assertRaisesRegex(ConfigError, "removed"):
            self.configure()
        (self.home / ".codex/AGENTS.override.md").write_text("new policy")
        with self.assertRaisesRegex(ConfigError, "shadows"):
            self.configure()

    def test_legacy_duplicate_skill_is_reported(self):
        legacy = self.home / ".codex/skills/project-memory"
        legacy.mkdir(parents=True)
        with self.assertRaisesRegex(ConfigError, "legacy"):
            self.configure()
        self.assertFalse((self.home / ".agents/skills/richi").exists())
        (legacy / "SKILL.md").write_text("legacy customization")
        self.configure("--replace-skill")
        self.assertFalse(legacy.exists())
        backup, = (self.home / ".codex/richi-skill-backups").glob("project-memory-*")
        self.assertEqual((backup / "SKILL.md").read_text(), "legacy customization")

    def test_instruction_discovery_budget_is_not_silently_exceeded(self):
        instructions = self.home / ".codex/AGENTS.md"
        instructions.parent.mkdir()
        original = b"x" * 32768
        instructions.write_bytes(original)
        with self.assertRaisesRegex(ConfigError, "32 KiB"):
            self.configure()
        self.assertEqual(instructions.read_bytes(), original)

    def test_oversized_journal_is_rejected_before_any_changes(self):
        path = self.home / "large-profile"
        path.write_bytes(b"x" * 400000)
        op = setup_files.change(path, setup_files.file_value(b"y" * 400000))
        with self.assertRaisesRegex(ConfigError, "journal exceeds"):
            setup_files.begin(self.ctx, [op])
        self.assertEqual(path.read_bytes(), b"x" * 400000)
        self.assertFalse(self.root.exists())

    def test_many_agent_files_can_be_committed_or_recovered(self):
        paths = [self.home / ("agent-file-" + str(index)) for index in range(25)]
        operations = [setup_files.change(path, setup_files.file_value(b"managed")) for path in paths]
        setup_files.begin(self.ctx, operations)
        setup_files.recover(self.ctx)
        self.assertFalse(any(path.exists() for path in paths))
        transaction = setup_files.begin(self.ctx, operations)
        setup_files.finish(self.ctx, transaction)
        self.assertTrue(all(path.read_bytes() == b"managed" for path in paths))
        self.assertFalse((self.root / setup_files.JOURNAL).exists())

    def test_activation_rechecks_a_link_even_when_its_target_stays_the_same(self):
        skill = self.home / "skill"
        skill.symlink_to(self.home / "checkout")
        link = setup_files.change(skill, setup_files.snapshot(skill))
        skill.unlink()
        skill.write_text("user replacement")
        with self.assertRaisesRegex(ConfigError, "plan changed"):
            setup_files.begin(self.ctx, [link], generation="next")
        self.assertEqual(skill.read_text(), "user replacement")
        self.assertFalse((self.root / setup_files.JOURNAL).exists())

    def test_candidate_without_setup_protocol_cannot_activate(self):
        self.configure()
        state = self.next_state()
        site = Path(state["generations"][state["current"]]["site"])
        (site / "richi_launcher/agent_setup.py").write_text("PROTOCOL = 2\n")
        with self.assertRaisesRegex(ConfigError, "cannot maintain"):
            installation._activate(self.ctx, state, "updated")
        self.assertFalse((self.root / "state.json").exists())

    def test_edited_skill_blocks_runtime_activation(self):
        self.configure()
        state = self.next_state()
        skill = self.home / ".agents/skills/richi/SKILL.md"
        skill.write_text("edited locally")
        with self.assertRaises(ConfigError):
            installation._activate(self.ctx, state, "updated")
        self.assertFalse((self.root / "state.json").exists())
        self.assertEqual(skill.read_text(), "edited locally")

    def test_activation_and_rollback_select_matching_skill_versions(self):
        self.configure()
        old = installation._state(self.ctx)
        new = self.next_state()
        instruction = (self.home / ".codex/AGENTS.md").read_bytes()
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, new, "updated")
            skill = self.home / ".agents/skills/richi/SKILL.md"
            self.assertIn("Synthetic release 0.2.0", skill.read_text())
            old["generations"].update(new["generations"])
            old["previous"] = new["current"]
            installation._activate(self.ctx, old, "rolled_back")
            self.assertIn("Synthetic release 0.1.0", skill.read_text())
        self.assertEqual((self.home / ".codex/AGENTS.md").read_bytes(), instruction)

    def test_codex_record_keeps_the_shape_that_1_0_1_compares(self):
        # 1.0.1 writes format-1 records without adapter_version and, after a
        # rollback, reports any other byte in this file as drift. The launcher
        # reads such a record as adapter 1 and keeps writing that shape.
        self.configure()
        path = self.root / agent_setup.MANIFEST
        # Exactly the fields 1.0.1 writes; any other one is drift to 1.0.1.
        self.assertEqual(set(json.loads(path.read_text())), {
            "format_version", "original_prefix", "skill", "skill_target", "skill_hashes", "command",
            "instructions", "block_sha256", "profiles", "path_block_sha256", "generation"})
        status = agent_setup.command(["--status"])
        self.assertEqual((status["status"], status["changes"], status["adapter_version"]), ("configured", [], 1))
        command = Path(status["command"])
        target = os.readlink(command)
        command.unlink()
        broken = agent_setup.command(["--status"])
        self.assertEqual((broken["status"], broken["changes"]), ("repair_required", [str(command)]))
        command.symlink_to(target)
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, self.next_state(), "updated")
        self.assertNotIn("adapter_version", json.loads(path.read_text()))
        self.assertEqual(agent_setup.command(["--status"])["changes"], [])

    def test_codex_record_written_by_1_1_0_returns_to_the_1_0_1_shape(self):
        # 1.1.0 stored adapter_version 1 explicitly; 1.0.1 then reported its
        # setup as repair_required after a rollback.
        self.configure()
        path = self.root / agent_setup.MANIFEST
        path.write_text(json.dumps(dict(json.loads(path.read_text()), adapter_version=1),
                                   sort_keys=True, indent=2) + "\n")
        self.assertEqual(agent_setup.command(["--status"])["status"], "configured")
        with patch.object(installation, "_collect", return_value={}):
            installation._activate(self.ctx, self.next_state(), "updated")
        self.assertNotIn("adapter_version", json.loads(path.read_text()))
        self.assertEqual(agent_setup.command(["--status"])["changes"], [])

    def test_failed_state_commit_restores_skill_and_keeps_old_runtime(self):
        self.configure()
        state = self.next_state()
        original_write = installation._atomic_json
        def fail_state(path, value):
            if path.name == "state.json":
                raise OSError("disk full")
            return original_write(path, value)
        with patch.object(installation, "_atomic_json", side_effect=fail_state):
            with self.assertRaisesRegex(OSError, "disk full"):
                installation._activate(self.ctx, state, "updated")
        self.assertIn("Synthetic release 0.1.0", (self.home / ".agents/skills/richi/SKILL.md").read_text())
        self.assertFalse((self.root / setup_files.JOURNAL).exists())

    def test_crash_before_and_after_runtime_commit_recovers_from_authority(self):
        self.configure()
        new = self.next_state()
        ops = agent_setup.activation_operations(self.ctx, new)
        setup_files.begin(self.ctx, ops, generation=new["current"])
        setup_files.recover(self.ctx)
        self.assertEqual(agent_setup._load(self.ctx)["generation"], "seed")
        ops = agent_setup.activation_operations(self.ctx, new)
        setup_files.begin(self.ctx, ops, generation=new["current"])
        installation._atomic_json(self.root / "state.json", new)
        setup_files.recover(self.ctx)
        self.assertEqual(agent_setup._load(self.ctx)["generation"], new["current"])
        # A setup already launched by the previous generation must re-enter
        # through the launcher before it can modify the recovered profiles.
        with patch.dict(os.environ, {richi_bootstrap.GENERATION_ENV: "seed"}):
            with self.assertRaisesRegex(ConfigError, "release changed"):
                self.configure()

    def test_recovery_does_not_overwrite_concurrent_user_edits(self):
        self.configure()
        instruction = self.home / ".codex/AGENTS.md"
        op = setup_files.change(instruction, setup_files.file_value(b"temporary"))
        setup_files.begin(self.ctx, [op])
        instruction.write_text("user edited after crash")
        with self.assertRaisesRegex(ConfigError, "changed"):
            setup_files.recover(self.ctx)
        self.assertEqual(instruction.read_text(), "user edited after crash")
        self.assertTrue((self.root / setup_files.JOURNAL).exists())

    def test_planning_keeps_the_bytes_that_were_actually_merged(self):
        path = self.home / ".profile"
        path.write_bytes(b"original\n")
        merge = agent_setup.merge_block

        def concurrent_edit(*args):
            path.write_bytes(b"saved by user\n")
            return merge(*args)

        with patch.object(agent_setup, "merge_block", side_effect=concurrent_edit):
            op = agent_setup._file_op(path, b"managed")
        with self.assertRaisesRegex(ConfigError, "changed"):
            setup_files.begin(self.ctx, [op])
        self.assertEqual(path.read_bytes(), b"saved by user\n")

    def test_interrupted_initial_skill_adoption_restores_original_directory(self):
        skill = self.home / ".agents/skills/richi"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("original")
        _, ops = agent_setup.plan(self.ctx, replace_skill=True)
        self.root.mkdir(parents=True)
        setup_files.begin(self.ctx, ops)
        setup_files.recover(self.ctx)
        self.assertFalse(skill.is_symlink())
        self.assertEqual((skill / "SKILL.md").read_text(), "original")

    def test_old_seed_launcher_requires_explicit_upgrade(self):
        Path(self.ctx["bootstrap"]).write_text("# old bootstrap\n")
        with self.assertRaisesRegex(ConfigError, "predates"):
            self.configure()


if __name__ == "__main__":
    unittest.main()
