"""First-install failures must not claim or overwrite existing environments."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from richi_launcher import installer
from richi_launcher.config import ConfigError


class FirstInstallFailureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-installer-test-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        environment = patch.dict(os.environ, {"HOME": str(self.home)}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.prefix = self.home / "venv"
        self.args = argparse.Namespace(yes=True, dry_run=False, prefix=self.prefix,
                                       version=None, wheel=None, manifest=None,
                                       no_path=True, replace_skill=False)

    def run_install(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return installer.install(self.args)

    def test_claude_preview_selects_profile_without_writing(self):
        self.args.agent = "claude"
        self.args.dry_run = True
        result = self.run_install()
        self.assertEqual(result["agent"], "claude")
        self.assertEqual(result["checkpoint_hooks"], "auto")
        self.assertIn("remind", result["checkpoint_policy"])
        self.assertIn("off", result["checkpoint_policy"])
        self.assertIn("If Claude Code asks for permission", result["checkpoint_trust"])
        self.assertEqual(result["checkpoint_settings"], str(self.home / ".claude/settings.json"))
        self.assertEqual(result["instructions"], str(self.home / ".claude/CLAUDE.md"))
        self.assertFalse(self.prefix.exists())
        self.assertFalse((self.home / ".claude").exists())

    def test_hook_modes_are_previewed_before_confirmation_without_running_setup(self):
        for mode, explanation in (("off", "remove"), ("remind", "without extending"), ("once", "model call")):
            with self.subTest(mode=mode), patch.object(installer, "_run") as run:
                self.args.checkpoint_hooks = mode
                self.args.dry_run = True
                plan = self.run_install()
                self.assertEqual(plan["checkpoint_hooks"], mode)
                self.assertIn(explanation, plan["checkpoint_policy"])
                self.assertEqual("checkpoint_trust" in plan, mode != "off")
                self.args.dry_run = False
                with patch.object(installer, "_confirm", return_value=False) as confirm:
                    self.assertEqual(self.run_install()["status"], "cancelled")
                    confirm.assert_called_once_with({k: v for k, v in plan.items() if k != "status"}, self.args.yes)
                run.assert_not_called()
                self.assertFalse(self.prefix.exists())

    def test_existing_install_passes_an_explicit_mode_to_setup_only(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "configured"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        self.args.agent = "cursor"
        self.args.replace_skill = True
        self.args.checkpoint_hooks = "off"
        self.args.dry_run = True
        preview = self.run_install()
        self.assertNotIn("checkpoint_script", preview)
        self.assertNotIn("checkpoint_trust", preview)
        self.assertEqual(preview["checkpoint_directory"], str(self.home / ".cursor/richi"))
        self.assertIn("richi setup --agent cursor --checkpoint-hooks off --dry-run",
                      preview["checkpoint_path_selection"])
        self.args.dry_run = False
        console = self.prefix / "bin/richi"
        with patch.object(installer, "_run", side_effect=["", "--checkpoint-hooks {remind,once,off}",
                                                         '{"status":"disabled","checkpoint_hooks":"off"}']) as run:
            self.assertEqual(self.run_install()["checkpoint_hooks"], "off")
            self.assertEqual([item.args[0] for item in run.call_args_list], [
                [console, "update", "apply"], [console, "setup", "--help"],
                [console, "setup", "--yes", "--agent", "cursor", "--replace-skill", "--no-path",
                 "--checkpoint-hooks", "off"],
            ])

    def test_installer_prints_the_permission_step_after_a_confirmed_change(self):
        result = dict(status="configured", agent="codex", checkpoint_hooks="remind",
                      checkpoint_hooks_changed=True)
        output, errors = io.StringIO(), io.StringIO()
        errors.isatty = lambda: True
        with patch.object(installer, "install", return_value=result), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            self.assertEqual(installer.main(["--yes"]), 0)
        self.assertEqual(json.loads(output.getvalue()), result)
        self.assertIn("/hooks", errors.getvalue())
        self.assertIn("Start a new chat", errors.getvalue())

    def test_hook_removal_alone_does_not_claim_to_repair_the_installation(self):
        response = '{"checkpoint_hooks":"off","agent_setup_problem":"edited instructions"}'
        with patch.object(installer, "_run", side_effect=["--checkpoint-hooks", response]):
            with self.assertRaisesRegex(ConfigError, "needs repair: edited instructions"):
                installer._connect(self.prefix / "bin/richi", self.args, "codex", "off")

    def test_old_release_uses_ordinary_setup_unless_mode_was_requested(self):
        console = self.prefix / "bin/richi"
        with patch.object(installer, "_run", return_value='{"status":"configured"}') as run:
            installer._connect(console, self.args, "codex", None)
            run.assert_called_once_with([console, "setup", "--yes", "--no-path"])
        with patch.object(installer, "_run", return_value="usage: richi setup [--yes]") as run:
            with self.assertRaisesRegex(ConfigError, "does not support --checkpoint-hooks"):
                installer._connect(console, self.args, "codex", "once")
            run.assert_called_once_with([console, "setup", "--help"])
        with patch.object(installer, "_run", side_effect=["--checkpoint-hooks", '{"checkpoint_hooks":"remind"}']):
            with self.assertRaisesRegex(ConfigError, "did not confirm --checkpoint-hooks once"):
                installer._connect(console, self.args, "codex", "once")

    def test_pinned_release_preview_does_not_guess_the_target_skill_name(self):
        self.args.version = "1.2.0"
        self.args.dry_run = True
        with patch.object(installer.releases, "fetch_release") as fetch:
            plan = self.run_install()
        fetch.assert_not_called()
        self.assertEqual(plan["skills_directory"], str(self.home / ".agents/skills"))
        self.assertNotIn("skill", plan)
        self.assertFalse(self.prefix.exists())

    def test_unowned_environment_is_preserved(self):
        self.prefix.mkdir()
        (self.prefix / "important.txt").write_text("mine")
        with self.assertRaisesRegex(ConfigError, "not created by this installer"):
            self.run_install()
        self.assertEqual(list(self.prefix.iterdir()), [self.prefix / "important.txt"])

    def test_symlink_prefix_is_rejected_without_following_it(self):
        original = self.home / "existing"
        original.mkdir()
        self.prefix.symlink_to(original)
        with self.assertRaisesRegex(ConfigError, "symlink"):
            self.run_install()
        self.assertEqual(list(original.iterdir()), [])

    def test_unpublished_or_failed_release_never_creates_environment(self):
        for failure in (None, ConfigError("TLS failed")):
            with patch.object(installer.releases, "fetch_release", return_value=None,
                              side_effect=failure):
                with self.assertRaises(ConfigError):
                    self.run_install()
            self.assertFalse(self.prefix.exists())

    def test_invalid_offline_pair_fails_before_confirming_or_writing(self):
        self.args.wheel = self.home / "missing.whl"
        with patch.object(installer, "_confirm") as confirm:
            with self.assertRaisesRegex(ConfigError, "--wheel with --manifest"):
                self.run_install()
            confirm.assert_not_called()
        self.assertFalse(self.prefix.exists())

    def test_interrupted_owned_environment_is_kept_as_a_backup(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "creating"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        (self.prefix / "partial.txt").write_text("earlier attempt")
        manifest = {"version": "0.1.0", "wheel": {"sha256": "a" * 64}}
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", return_value=self.home / "wheel"), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer, "_run", side_effect=ConfigError("simulated venv failure")):
            with self.assertRaisesRegex(ConfigError, "simulated"):
                self.run_install()
        backup, = self.home.glob("venv.interrupted-*")
        self.assertEqual((backup / "partial.txt").read_text(), "earlier attempt")
        self.assertEqual(json.loads((self.prefix / installer.MARKER).read_text())["phase"], "creating")


if __name__ == "__main__":
    unittest.main()
