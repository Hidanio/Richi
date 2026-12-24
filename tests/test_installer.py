"""First-install failures must not claim or overwrite existing environments."""
import argparse
import contextlib
import io
from itertools import product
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

    def test_installer_update_modes_preview_and_compatibility(self):
        for options, expected in (([], "enable"), (["--auto-update"], "enable"),
                                  (["--no-auto-update"], "off"), (["--version", "1.5.1"], "off"),
                                  (["--wheel", "local.whl", "--manifest", "local.json"], "off")):
            with self.subTest(options=options), contextlib.redirect_stdout(io.StringIO()) as output, \
                    patch.object(installer, "_run") as run:
                self.assertEqual(installer.main(["--dry-run", *options]), 0)
                plan = json.loads(output.getvalue())
                self.assertEqual(plan["auto_update"], expected)
                self.assertEqual("schedule" in plan, expected == "enable")
                run.assert_not_called()
        for options in (["--auto-update", "--no-auto-update"], ["--auto-update", "--version", "1.5.1"],
                        ["--auto-update", "--wheel", "local.whl", "--manifest", "local.json"]):
            with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(installer, "_confirm") as confirm:
                if "--no-auto-update" in options:
                    with self.assertRaises(SystemExit) as conflict:
                        installer.main(["--yes", *options])
                    self.assertEqual(conflict.exception.code, 2)
                else:
                    self.assertEqual(installer.main(["--yes", *options]), 1)
                confirm.assert_not_called()
        self.assertFalse((self.home / ".local").exists())

    def test_interactive_confirmation_discloses_schedule_and_can_decline(self):
        from unittest.mock import mock_open
        self.args.yes = False
        terminal = mock_open(read_data="n\n")
        with patch("builtins.open", terminal), patch.object(installer, "_run") as run:
            self.assertEqual(self.run_install(), {"status": "cancelled"})
        self.assertIn("every 6 hours", terminal().write.call_args.args[0])
        run.assert_not_called()
        self.assertFalse(self.prefix.exists())

    def test_interactive_confirmation_on_a_nonseekable_terminal(self):
        import socket
        plan = {"agent": "codex", "auto_update": "enable"}
        user, tty = socket.socketpair()
        with user, tty, contextlib.redirect_stderr(io.StringIO()):
            user.settimeout(2)
            user.sendall(b"yes\n")
            def open_tty(path, mode):
                self.assertEqual(path, "/dev/tty")
                return open(tty.fileno(), mode, closefd=False)
            with patch.object(installer, "open", side_effect=open_tty, create=True):
                self.assertTrue(installer._confirm(plan, False))
            self.assertIn(b"every 6 hours", user.recv(1024))

    def test_initial_child_preserves_an_explicit_opt_out(self):
        from richi_launcher import auto_update, installation, update_scheduler
        root = self.home / "installation"
        root.mkdir()
        ctx = {"root": str(root), "original_prefix": str(self.prefix)}
        local = {"supported": True, "current": {"generation": "seed"}}
        def child(command):
            self.assertEqual(command[1:4], ["-I", "-B", "-c"])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                exec(command[4], {})
            return output.getvalue()
        with patch.object(installation, "_context", return_value=ctx), \
                patch.object(installation, "status", return_value=local), \
                patch.object(update_scheduler, "install") as register, patch.object(update_scheduler, "remove"), \
                patch.object(update_scheduler, "status", return_value={}), \
                patch.object(installer, "_run", side_effect=child):
            auto_update.disable()
            policy = (root / "auto.json").read_bytes()
            self.assertEqual(installer._schedule(self.prefix / "bin/python"), {"status": "preserved"})
            self.assertEqual((root / "auto.json").read_bytes(), policy)
            self.assertFalse((root / "auto-state.json").exists())
            register.assert_not_called()

    def test_rerun_preview_and_manual_activation_notice(self):
        self.prefix.mkdir()
        for phase in ("installed", "configured"):
            marker = {"format_version": 1, "prefix": str(self.prefix), "phase": phase}
            (self.prefix / installer.MARKER).write_text(json.dumps(marker))
            self.args.dry_run = True
            self.args.yes = False
            for mode in (None, True, False):
                self.args.auto_update = mode
                plan = self.run_install()
                self.assertEqual(plan["auto_update"], "preserve")
                self.assertNotIn("schedule", plan)
                self.assertIn("interrupted setup", plan["settings"])
                self.assertIn("can pause", plan["manual_update"])
            self.args.dry_run = False
            self.args.yes = True
            self.args.auto_update = True
            with patch.object(installer, "_run", side_effect=['{"status":"updated"}', "{}"]):
                result = self.run_install()
            self.assertEqual(result["auto_update"]["status"], "preserved")
            self.assertIn("richi update auto status", result["auto_update"]["settings"])
            self.assertIn("richi update auto enable --install", result["auto_update"]["notice"])

    @staticmethod
    def scheduled():
        return {"status": "enabled", "enabled": True, "auto_install": True, "interval_seconds": 21600,
                "scheduler": {"supported": True, "installed": True, "registered": True,
                              "active": True, "enabled": True}}

    def test_initial_consent_only_schedules_after_setup_with_installed_python(self):
        manifest = {"version": "1.5.2", "wheel": {"sha256": "a" * 64}}
        cases = (([], True), (["--yes"], False), (["--yes", "--auto-update"], True),
                 (["--no-auto-update"], False), (["--yes", "--no-auto-update"], False),
                 (["--version", "1.5.2"], False))
        for i, (target, (options, expected)) in enumerate(product((None, "cpython-3.15.3"), cases)):
            prefix = self.home / str(i)
            def run(command, **kwargs):
                if "auto_update.enable" in str(command):
                    self.assertEqual(command[:4], [prefix / "bin/python", "-I", "-B", "-c"])
                    self.assertEqual(json.loads((prefix / installer.MARKER).read_text())["phase"], "configured")
                    return json.dumps(self.scheduled())
                return "{}"
            with self.subTest(options=options, target=target), patch.object(installer.releases, "fetch_release",
                    return_value={"manifest": manifest}), patch.object(installer.releases, "download_wheel",
                    return_value=self.home / "wheel"), patch("richi_launcher.installation._compatible"), \
                    patch.object(installer.managed_runtime, "target", return_value=target), \
                    patch.object(installer.managed_runtime, "resolve", return_value=self.home / "private/python"), \
                    patch.object(installer, "_confirm", return_value=True), \
                    patch.object(installer, "_run", side_effect=run) as commands, \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(installer.main(["--prefix", str(prefix), *options]), 0)
                answer = json.loads(output.getvalue())
                self.assertEqual(answer["auto_update"]["status"], "enabled" if expected else "off")
                self.assertEqual(sum("auto_update.enable" in str(c) for c in commands.call_args_list), int(expected))
                self.assertTrue(json.loads((prefix / installer.MARKER).read_text())["auto_update_offered"])

    def test_optional_scheduler_failure_does_not_break_configured_installation(self):
        self.args.auto_update = True
        manifest = {"version": "1.5.2", "wheel": {"sha256": "a" * 64}}
        def run(command, **kwargs):
            if "auto_update.enable" in str(command):
                raise ConfigError("no systemd user bus")
            return "{}"
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", return_value=self.home / "wheel"), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer.managed_runtime, "target", return_value=None), \
                patch.object(installer, "_run", side_effect=run), contextlib.redirect_stderr(io.StringIO()) as err:
            result = installer.install(self.args)
        self.assertEqual(result["status"], "configured")
        self.assertEqual(result["auto_update"]["status"], "unconfirmed")
        self.assertIn("no systemd user bus", result["auto_update"]["error"])
        self.assertIn("richi update auto status", err.getvalue())
        self.assertTrue((self.prefix / installer.MARKER).is_file())

    def test_installer_rerun_preserves_existing_choices_even_with_recommended_command(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "configured"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        for mode in (None, True, False):
            self.args.auto_update = mode
            with self.subTest(mode=mode), patch.object(installer, "_schedule") as schedule, \
                    patch.object(installer, "_run", side_effect=['{"status":"already_current"}', "{}"]):
                policy = self.run_install()["auto_update"]
                self.assertEqual(policy["status"], "preserved")
                self.assertNotIn("notice", policy)
                schedule.assert_not_called()

    def test_new_owner_after_preview_requires_another_confirmation(self):
        self.args.auto_update = True
        def race(*args):
            self.prefix.mkdir()
            marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "configured"}
            (self.prefix / installer.MARKER).write_text(json.dumps(marker))
            return True
        with patch.object(installer, "_confirm", side_effect=race), patch.object(installer, "_run") as run:
            with self.assertRaisesRegex(ConfigError, "changed after preview"):
                self.run_install()
            run.assert_not_called()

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
        with patch.object(installer, "_run", side_effect=['{"status":"already_current"}',
                                                         "--checkpoint-hooks {remind,once,off}",
                                                         '{"status":"disabled","checkpoint_hooks":"off"}']) as run:
            self.assertEqual(self.run_install()["checkpoint_hooks"], "off")
            self.assertEqual(run.call_args_list[0].kwargs, {"timeout": 2400})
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

    def test_invalid_pin_never_falls_back_to_latest(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "configured"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        for prefix in (self.home / "new", self.prefix):
            for mode in ("--dry-run", "--yes"):
                for version in ("", " ", "latest", "1.5"):
                    with self.subTest(prefix=prefix, mode=mode, version=version), \
                            contextlib.redirect_stderr(io.StringIO()) as err, \
                            patch.object(installer, "_confirm") as confirm, patch.object(installer, "_run") as run:
                        self.assertEqual(installer.main(["--prefix", str(prefix), mode, "--version", version]), 1)
                        self.assertIn("X.Y.Z", err.getvalue())
                        confirm.assert_not_called()
                        run.assert_not_called()

    def test_repeated_pinned_install_requires_the_requested_active_release(self):
        self.prefix.mkdir()
        self.args.version = "1.5.2"
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "configured"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        for outcome in ({"status": "busy"}, {"status": "updated", "current": {"version": "1.5.1"}}):
            with self.subTest(outcome=outcome), patch.object(installer, "_run", return_value=json.dumps(outcome)) as run:
                with self.assertRaisesRegex(ConfigError, "Retry installation"):
                    self.run_install()
                run.assert_called_once()
        ok = {"status": "already_current", "current": {"version": self.args.version}}
        with patch.object(installer, "_run", side_effect=[json.dumps(ok), "{}"]) as run:
            self.assertEqual(self.run_install()["status"], "configured")
        self.assertEqual(run.call_args_list[0].args[0],
                         [self.prefix / "bin/richi", "update", "apply", "--version", self.args.version])
        self.assertGreater(run.call_args_list[0].kwargs["timeout"], 7 * installer.releases.TRANSFER_TIMEOUT + 8 * 180)
        self.assertNotIn("timeout", run.call_args_list[1].kwargs)

    def test_online_rerun_preview_discloses_possible_switch_without_invoking_console(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "configured"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        self.args.dry_run = True
        with patch.object(installer.managed_runtime, "target", return_value="cpython-3.15.3"), \
                patch.object(installer, "_run") as run, patch.object(installer.releases, "fetch_release") as fetch:
            plan = self.run_install()
        self.assertIn("may download", plan["private_python"])
        run.assert_not_called()
        fetch.assert_not_called()

    def test_online_install_uses_private_python_and_bundled_pip(self):
        manifest = {"version": "1.5.1", "wheel": {"sha256": "a" * 64}}
        private = self.home / "managed/bin/python3.15"
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", return_value=self.home / "wheel"), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer.managed_runtime, "target", return_value="cpython-3.15.3"), \
                patch.object(installer.managed_runtime, "resolve", return_value=private) as provision, \
                patch.object(installer, "_run", return_value="{}") as run:
            self.args.dry_run = True
            self.assertEqual(self.run_install()["private_python"], "cpython-3.15.3")
            provision.assert_not_called()
            self.args.dry_run = False
            self.assertEqual(self.run_install()["status"], "configured")
        self.assertEqual(run.call_args_list[0].args[0], [private, "-I", "-m", "venv", str(self.prefix)])
        self.assertFalse(any("--upgrade" in call.args[0] for call in run.call_args_list))
        provision.assert_called_once()
        self.assertEqual(json.loads((self.prefix / installer.MARKER).read_text())["managed_python"], str(private))

    def test_online_install_without_a_managed_build_keeps_the_bootstrap_python(self):
        import sys
        manifest = {"version": "1.5.1", "wheel": {"sha256": "a" * 64}}
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", return_value=self.home / "wheel"), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer.managed_runtime, "target", return_value=None), \
                patch.object(installer.managed_runtime, "resolve") as provision, \
                patch.object(installer, "_run", return_value="{}") as run:
            self.args.dry_run = True
            self.assertNotIn("private_python", self.run_install())
            self.args.dry_run = False
            self.assertEqual(self.run_install()["status"], "configured")
        provision.assert_not_called()
        base = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(calls[0], [base, "-I", "-m", "venv", str(self.prefix)])
        self.assertEqual(calls[1][0], self.prefix / "bin/python")
        self.assertEqual(calls[1][-3:], ["install", "--upgrade", "pip"])
        self.assertIn("--no-index", calls[2])
        self.assertNotIn("managed_python", json.loads((self.prefix / installer.MARKER).read_text()))

    def test_disappearing_python_target_stops_before_creating_venv(self):
        manifest = {"version": "1.5.1", "wheel": {"sha256": "a" * 64}}
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", return_value=self.home / "wheel"), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer.managed_runtime, "target", side_effect=["cpython-3.15.3", None]), \
                patch.object(installer, "_run") as run:
            with self.assertRaisesRegex(ConfigError, "target changed"):
                self.run_install()
        run.assert_not_called()
        marker = json.loads((self.prefix / installer.MARKER).read_text())
        self.assertEqual(marker["phase"], "creating")
        self.assertNotIn("managed_python", marker)

    def create_seed(self, managed=True):
        manifest = {"version": "1.5.2", "wheel": {"sha256": "a" * 64}}
        _, python = installer._create_seed(self.prefix, None, manifest, managed=managed)
        return python

    def test_schedule_requires_final_os_confirmation(self):
        for key in (*self.scheduled()["scheduler"], None):
            for value in (False, None, 1, "true", "missing"):
                answer = self.scheduled()
                target, field = (answer, "scheduler") if key is None else (answer["scheduler"], key)
                if value == "missing":
                    del target[field]
                else:
                    target[field] = value
                with self.subTest(key=key, value=value), patch.object(installer, "_run", return_value=json.dumps(answer)), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    result = installer._schedule(self.prefix / "bin/python")
                    self.assertEqual(result["status"], "unconfirmed")
                    self.assertIn("richi update auto status", err.getvalue())
        for fields in ({"enabled": False}, {"auto_install": False}, {"status": "paused"}):
            with self.subTest(fields=fields), contextlib.redirect_stderr(io.StringIO()), \
                    patch.object(installer, "_run", return_value=json.dumps(dict(self.scheduled(), **fields))):
                self.assertEqual(installer._schedule(self.prefix / "bin/python")["status"], "unconfirmed")

    def test_restarting_creation_uses_current_consent(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "creating", "auto_update_offered": True}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        self.args.dry_run = True
        for mode, expected in ((None, "off"), (False, "off"), (True, "enable")):
            self.args.auto_update = mode
            plan = self.run_install()
            self.assertEqual(plan["auto_update"], expected)
            self.assertIn("new environment", plan["settings"])
        self.args.yes = False
        self.args.auto_update = None
        self.assertEqual(self.run_install()["auto_update"], "enable")
        self.assertEqual(json.loads((self.prefix / installer.MARKER).read_text()), marker)

    def test_scheduler_requires_confirmation_of_the_requested_interval(self):
        for extra in ({}, {"interval_seconds": None}, {"interval_seconds": 900}):
            answer = self.scheduled()
            del answer["interval_seconds"]
            answer.update(extra)
            with self.subTest(extra=extra), patch.object(installer, "_run", return_value=json.dumps(answer)), \
                    contextlib.redirect_stderr(io.StringIO()):
                result = installer._schedule(self.prefix / "bin/python")
                self.assertEqual(result["status"], "unconfirmed")

    def test_missing_prefix_must_not_inherit_a_live_schedule_or_journal(self):
        import richi_bootstrap as bootstrap
        root = bootstrap.installation_root(self.prefix)
        root.mkdir(parents=True)
        for auto_install in (True, False):
            policy = json.dumps({"format_version": 2, "enabled": True, "auto_install": auto_install,
                                 "policy_id": "previous", "interval_seconds": 21600})
            (root / "auto.json").write_text(policy)
            for args in (["--no-auto-update"], ["--auto-update"], ["--yes"], ["--version", "1.5.1"],
                         ["--wheel", "local.whl", "--manifest", "local.json"]):
                with self.subTest(args=args, install=auto_install), \
                        contextlib.redirect_stderr(io.StringIO()) as err, \
                        patch.object(installer, "_confirm") as confirm, \
                        patch.object(installer.releases, "fetch_release") as fetch:
                    self.assertEqual(installer.main(["--prefix", str(self.prefix), *args]), 1)
                    self.assertIn("previous update schedule", err.getvalue())
                    confirm.assert_not_called()
                    fetch.assert_not_called()
                    self.assertFalse(self.prefix.exists())
                    self.assertEqual((root / "auto.json").read_text(), policy)
        (root / "auto.json").write_text(json.dumps({"format_version": 2, "enabled": False, "interval_seconds": 21600}))
        journal = root / installer.setup_files.JOURNAL
        journal.write_bytes(b"unfinished transaction")
        with self.assertRaisesRegex(ConfigError, "Previous installation metadata"):
            self.create_seed(managed=False)
        self.assertEqual(journal.read_bytes(), b"unfinished transaction")
        self.assertFalse(self.prefix.exists())

    def test_policy_enabled_during_download_blocks_replacing_interrupted_prefix(self):
        import richi_bootstrap as bootstrap
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "creating"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        manifest = {"version": "1.5.2", "wheel": {"sha256": "a" * 64}}
        def download(*_):
            root = bootstrap.installation_root(self.prefix)
            root.mkdir(parents=True)
            (root / "auto.json").write_text(json.dumps({"format_version": 2, "enabled": True,
                "auto_install": True, "policy_id": "old", "interval_seconds": 21600}))
            return self.home / "wheel"
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", side_effect=download), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer.managed_runtime, "target", return_value=None), \
                patch.object(installer, "_run") as run:
            with self.assertRaisesRegex(ConfigError, "previous update schedule"):
                self.run_install()
            run.assert_not_called()
        self.assertEqual(json.loads((self.prefix / installer.MARKER).read_text()), marker)
        self.assertFalse(list(self.home.glob("venv.interrupted-*")))

    def test_unmanaged_seed_keeps_disabled_choice_across_linux_data_roots(self):
        import sys
        import richi_bootstrap as bootstrap
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, XDG_DATA_HOME=str(self.home / "data")):
            root = bootstrap.installation_root(self.prefix)
            root.mkdir(parents=True)
            policy = json.dumps({"format_version": 2, "enabled": False, "interval_seconds": 1800})
            (root / "auto.json").write_text(policy)
            self.create_seed(managed=False)
            os.environ.pop("XDG_DATA_HOME")
            self.assertNotEqual(root, bootstrap.installation_root(self.prefix))
            with patch.object(sys, "prefix", str(self.prefix)), \
                    patch.object(bootstrap, "__file__", str(self.prefix / "lib/richi_bootstrap.py")):
                self.assertEqual(bootstrap.context()["root"], str(root))
            self.assertEqual((root / "auto.json").read_text(), policy)

    def test_persistent_bytecode_contention_is_a_retryable_install_error(self):
        import richi_bootstrap as bootstrap
        from richi_launcher import installation_files
        with patch.object(bootstrap, "installation_root", return_value=self.home / "installation"), \
                patch.object(installer.managed_runtime, "resolve",
                             side_effect=installation_files.InstallationBusy("cache busy")):
            with self.assertRaisesRegex(ConfigError, "cache busy"):
                self.create_seed()

    def test_previous_installation_state_blocks_provisioning_before_download(self):
        import richi_bootstrap as bootstrap
        root = self.home / "installation"
        root.mkdir()
        state = root / "state.json"
        state.write_bytes(b"existing metadata")
        with patch.object(bootstrap, "installation_root", return_value=root), \
                patch.object(installer.managed_runtime, "resolve") as provision:
            with self.assertRaisesRegex(ConfigError, "Previous installation metadata"):
                self.create_seed()
            provision.assert_not_called()
        self.assertEqual(state.read_bytes(), b"existing metadata")
        self.assertFalse((self.prefix / bootstrap.OWNER_FILE).exists())

    def test_private_seed_keeps_initial_linux_data_root_before_first_activation(self):
        import sys
        import richi_bootstrap as bootstrap
        original = self.home / "custom data"
        private = self.home / "private/bin/python3.15"
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, XDG_DATA_HOME=str(original)):
            root = bootstrap.installation_root(self.prefix)
            with patch.object(installer.managed_runtime, "resolve", return_value=private):
                self.assertEqual(self.create_seed(), private)
            self.assertFalse((root / "state.json").exists())
            os.environ.pop("XDG_DATA_HOME")
            self.assertNotEqual(root, bootstrap.installation_root(self.prefix))
            with patch.object(sys, "prefix", str(self.prefix)), \
                    patch.object(bootstrap, "__file__", str(self.prefix / "lib/richi_bootstrap.py")):
                self.assertEqual(bootstrap.context()["root"], str(root))

    def test_interrupted_owned_environment_is_kept_as_a_backup(self):
        self.prefix.mkdir()
        marker = {"format_version": 1, "prefix": str(self.prefix), "phase": "creating"}
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        (self.prefix / "partial.txt").write_text("earlier attempt")
        manifest = {"version": "0.1.0", "wheel": {"sha256": "a" * 64}}
        with patch.object(installer.releases, "fetch_release", return_value={"manifest": manifest}), \
                patch.object(installer.releases, "download_wheel", return_value=self.home / "wheel"), \
                patch.object(installer.managed_runtime, "target", return_value=None), \
                patch("richi_launcher.installation._compatible"), \
                patch.object(installer, "_run", side_effect=ConfigError("simulated venv failure")):
            with self.assertRaisesRegex(ConfigError, "simulated"):
                self.run_install()
        backup, = self.home.glob("venv.interrupted-*")
        self.assertEqual((backup / "partial.txt").read_text(), "earlier attempt")
        self.assertEqual(json.loads((self.prefix / installer.MARKER).read_text())["phase"], "creating")


if __name__ == "__main__":
    unittest.main()
