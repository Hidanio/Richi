"""Background policy uses isolated installation metadata, never user workspaces."""
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from richi_launcher import auto_update, installation, releases, update_scheduler
from richi_launcher.config import ConfigError


class AutoUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-auto-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "installation"
        self.ctx = {"root": str(self.root), "prefix": str(self.base / "venv"),
                    "original_prefix": str(self.base / "venv")}
        self.current = {"version": "0.1.0", "generation": "seed"}
        self.clock = 100000
        for module, name, kwargs in [
                (installation, "_context", {"return_value": self.ctx}),
                (installation, "status", {"side_effect": self.local}),
                (installation, "current_record", {"side_effect": lambda: (self.ctx, dict(self.current))}),
                (auto_update, "_now", {"side_effect": lambda: self.clock}),
                (update_scheduler, "install", {"return_value": {"status": "installed"}}),
                (update_scheduler, "remove", {"return_value": {"status": "removed"}}),
                (update_scheduler, "status", {"return_value": {"supported": True, "installed": True}}),
                (releases, "fetch_release", {"return_value": self.release()}),
                (installation, "apply_release", {"side_effect": self.apply})]:
            patcher = patch.object(module, name, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def local(self):
        return {"supported": True, "root": str(self.root), "current": dict(self.current)}

    def release(self, version="0.2.0", checksum="a" * 64):
        return {"version": version, "manifest": {"format_version": 1, "version": version,
                "updater_protocol": 1, "python_min": [3, 9], "database_schemas": [1, 2], "map_schema": 2,
                "wheel": {"filename": "richi-" + version + "-py3-none-any.whl", "size": 1,
                          "sha256": checksum}}}

    def apply(self, release, *, expected_generation, blocking, before_apply, activation_guard, require_auto, before_stage=None):
        self.assertFalse(blocking)
        self.assertTrue(require_auto)
        if expected_generation != self.current["generation"]:
            return {"status": "superseded"}
        if not before_apply() or (before_stage and not before_stage()):
            return {"status": "cancelled"}
        with activation_guard() as allowed:
            if not allowed:
                return {"status": "cancelled"}
            self.current = {"version": release["version"], "generation": "release-" + release["version"],
                            "wheel_sha256": release["manifest"]["wheel"]["sha256"]}
            return dict(self.local(), status="updated")

    def state(self):
        return json.loads((self.root / "auto-state.json").read_text())

    def save(self, state):
        installation._atomic_json(self.root / "auto-state.json", state)

    def due(self):
        self.clock = max(self.clock + 1, self.state()["next_due"])

    def start_tick(self):
        result = []
        def tick():
            try:
                result.append(auto_update.run())
            except BaseException as exc:
                result.append(exc)
        thread = threading.Thread(target=tick)
        thread.start()
        self.addCleanup(lambda: thread.join(5))
        return thread, result

    def test_first_install_only_initializes_fresh_policy(self):
        result = auto_update.enable(auto_install=True, initial=True)
        self.assertTrue(result["auto_install"])
        self.assertEqual(result["interval_seconds"], 21600)
        self.assertEqual(self.state()["approved_generation"], "seed")
        self.assertEqual(auto_update.enable(auto_install=True, initial=True)["status"], "preserved")
        update_scheduler.install.assert_called_once_with(self.ctx)
        releases.fetch_release.assert_not_called()

    def test_first_install_keeps_prior_policy_pause_and_history(self):
        for setup in (lambda: auto_update.enable(900), auto_update.disable,
                      lambda: auto_update.enable(1800, auto_install=True)):
            setup()
            before = self.files()
            update_scheduler.install.reset_mock()
            self.assertEqual(auto_update.enable(auto_install=True, initial=True)["status"], "preserved")
            self.assertEqual(self.files(), before)
            update_scheduler.install.assert_not_called()
        with self.assertRaises(ConfigError):
            auto_update.enable(initial=True)

    def test_initial_scheduler_does_not_reset_partial_or_reused_installations(self):
        self.root.mkdir()
        for name in ("auto-pause.json", "auto-state.json", "auto-offer", "state.json"):
            path = self.root / name
            path.write_bytes(b"other installation")
            self.addCleanup(path.unlink, missing_ok=True)
            with self.subTest(name=name):
                self.assertEqual(auto_update.enable(auto_install=True, initial=True)["status"], "preserved")
                self.assertEqual(path.read_bytes(), b"other installation")
                path.unlink()
        update_scheduler.install.assert_not_called()

    def legacy_installer(self):
        from richi_launcher.installation_files import MARKER
        prefix = Path(self.ctx["original_prefix"])
        prefix.mkdir()
        marker = prefix / MARKER
        installation._atomic_json(marker, {"prefix": str(prefix), "phase": "configured", "format_version": 1})
        self.root.mkdir()
        installation._atomic_json(self.root / "state.json", {"current": "bridge"})
        return marker

    def test_legacy_offer_requires_completed_setup_and_upgrade(self):
        marker = self.legacy_installer()
        old = json.loads(marker.read_text())
        with patch.object(installation, "_state", return_value={"current": "bridge"}) as read:
            for phase in ("creating", "installed"):
                installation._atomic_json(marker, dict(old, phase=phase))
                self.assertIsNone(auto_update.offer_once())
            installation._atomic_json(marker, old)
            (self.root / "state.json").unlink()
            self.assertIsNone(auto_update.offer_once())
            read.assert_not_called()
        self.assertFalse((self.root / "auto-offer").exists())

    def test_an_explicit_choice_before_lock_acquisition_suppresses_offer(self):
        self.legacy_installer()
        lock = auto_update._lock
        def choose(ctx, **kwargs):
            installation._atomic_json(self.root / "auto.json", {"format_version": 2, "enabled": False,
                                                                 "interval_seconds": 21600})
            return lock(ctx, **kwargs)
        with patch.object(auto_update, "_lock", side_effect=choose) as acquire, \
                patch.object(installation, "_state", return_value={"current": "bridge"}) as read:
            self.assertIsNone(auto_update.offer_once())
            acquire.assert_called_once_with(self.ctx, blocking=False)
            read.assert_not_called()
        self.assertFalse((self.root / "auto-offer").exists())

    def test_legacy_offer_is_per_installation_never_a_policy(self):
        marker = self.legacy_installer()
        with patch.object(installation, "_state", return_value={"current": "bridge"}):
            with auto_update._lock(self.ctx):
                self.assertIsNone(auto_update.offer_once())
            self.assertIn("richi update auto enable --install", auto_update.offer_once())
            self.assertIsNone(auto_update.offer_once())
        self.assertTrue(marker.exists())
        self.assertFalse((self.root / "auto.json").exists())
        self.assertFalse((self.root / "auto-state.json").exists())
        self.assertFalse(auto_update.status()["enabled"])
        update_scheduler.install.assert_not_called()
        releases.fetch_release.assert_not_called()
        self.assertTrue(auto_update.enable(auto_install=True)["auto_install"])

    def test_no_offer_for_new_seed_or_known_decision_including_early_disable(self):
        marker = self.legacy_installer()
        with patch.object(installation, "_state", return_value={"current": "seed"}):
            self.assertIsNone(auto_update.offer_once())
        old = json.loads(marker.read_text())
        with patch.object(installation, "_state", return_value={"current": "bridge"}):
            installation._atomic_json(marker, dict(old, auto_update_offered=True))
            self.assertIsNone(auto_update.offer_once())
            installation._atomic_json(marker, old)
            auto_update.disable()
            self.assertFalse(json.loads((self.root / "auto.json").read_text())["enabled"])
            self.assertIsNone(auto_update.offer_once())
            auto_update.enable(900)
            self.assertIsNone(auto_update.offer_once())
            auto_update.enable(auto_install=True)
            self.assertIsNone(auto_update.offer_once())
        self.assertFalse((self.root / "auto-offer").exists())

    def test_disabled_status_and_tick_are_read_only(self):
        before = list(self.base.rglob("*"))
        self.assertEqual(auto_update.status()["status"], "disabled")
        self.assertEqual(auto_update.run(), {"status": "disabled"})
        self.assertEqual(list(self.base.rglob("*")), before)
        releases.fetch_release.assert_not_called()

    def test_enable_installs_scheduler_default_interval_and_current_baseline(self):
        result = auto_update.enable()
        self.assertTrue(result["enabled"])
        self.assertFalse(result["auto_install"])
        self.assertEqual(result["interval_seconds"], 21600)
        self.assertEqual(self.state()["approved_generation"], "seed")
        update_scheduler.install.assert_called_once_with(self.ctx)
        self.assertEqual((self.root / "auto.json").stat().st_mode & 0o777, 0o600)
        releases.fetch_release.assert_not_called()

    def test_default_mode_reports_update_without_downloading_or_installing(self):
        auto_update.enable()
        with patch.object(releases, "download_wheel") as download, \
                patch("richi_launcher.config.resolve_settings", side_effect=AssertionError("workspace access")):
            result = auto_update.run()
        self.assertEqual(result["status"], "update_available")
        self.assertEqual(result["action"], "richi update apply --version 0.2.0")
        self.assertEqual(self.state()["last_outcome"]["action"], result["action"])
        self.assertEqual(self.current["generation"], "seed")
        self.assertFalse((self.root / "state.json").exists())
        download.assert_not_called()
        installation.apply_release.assert_not_called()

    def files(self):
        return {path: path.read_bytes() for path in self.base.rglob("*") if path.is_file()}

    def test_chat_start_notice_reads_only_the_stored_check(self):
        before = list(self.base.rglob("*"))
        self.assertIsNone(auto_update.notice())
        self.assertEqual(list(self.base.rglob("*")), before)
        auto_update.enable()
        auto_update.run()
        stored = self.files()
        with patch.object(releases, "fetch_release", side_effect=AssertionError("network")), \
                patch.object(installation, "apply_release", side_effect=AssertionError("install")):
            pending = auto_update.notice()
        self.assertEqual(self.files(), stored)
        self.assertEqual({key: pending[key] for key in ("status", "version", "current_version", "command")},
                         {"status": "update_available", "version": "0.2.0", "current_version": "0.1.0",
                          "command": "richi update apply --version 0.2.0"})
        self.due()
        releases.fetch_release.side_effect = OSError("offline")
        self.assertEqual(auto_update.run()["status"], "check_failed")
        self.assertEqual(auto_update.notice()["version"], "0.2.0")
        self.current = {"version": "0.2.0", "generation": "release-0.2.0"}
        self.assertIsNone(auto_update.notice())

    def test_newer_up_to_date_check_clears_an_older_notice(self):
        auto_update.enable()
        auto_update.run()
        self.assertEqual(auto_update.notice()["version"], "0.2.0")
        self.current["wheel_sha256"] = "a" * 64
        releases.fetch_release.return_value = self.release("0.1.0")
        self.due()
        self.assertEqual(auto_update.run()["status"], "up_to_date")
        self.assertIsNone(auto_update.notice())

    def test_notice_never_advertises_a_release_a_later_check_found_unusable(self):
        auto_update.enable()
        auto_update.run()
        # 0.3.0 needs a newer Python: a plain update apply would fail, so the
        # notice keeps naming the compatible 0.2.0 explicitly.
        incompatible = self.release("0.3.0")
        incompatible["manifest"]["python_min"] = [99, 0]
        releases.fetch_release.return_value = incompatible
        self.due()
        self.assertEqual(auto_update.run()["status"], "incompatible_release")
        pending = auto_update.notice()
        self.assertEqual((pending["version"], pending["command"]), ("0.2.0", "richi update apply --version 0.2.0"))
        state = self.state()
        state["history"].append(dict(state["history"][0], status="candidate_failed", version="0.2.0"))
        self.save(state)
        self.assertIsNone(auto_update.notice())

    def test_rollback_pause_can_be_restored_when_rollback_fails(self):
        auto_update.enable(auto_install=True)
        restore = auto_update.pause_for_rollback(self.ctx, "seed")
        self.assertTrue((self.root / "auto-pause.json").exists())
        restore()
        self.assertFalse((self.root / "auto-pause.json").exists())
        earlier = {"format_version": 1, "reason": "installation_changed", "time": 1, "generation": "seed"}
        installation._atomic_json(self.root / "auto-pause.json", earlier)
        auto_update.pause_for_rollback(self.ctx, "release-0.2.0")()
        self.assertEqual(json.loads((self.root / "auto-pause.json").read_text()), earlier)
        auto_update.disable()
        auto_update.pause_for_rollback(self.ctx, "seed")()

    def test_notice_is_absent_for_unmanaged_or_unreadable_installations(self):
        for error in (ConfigError("unmanaged"), SyntaxError("corrupt richi/__init__.py")):
            with patch.object(installation, "current_record", side_effect=error):
                self.assertIsNone(auto_update.notice())
        self.root.mkdir(parents=True)
        (self.root / "auto-state.json").write_text("{broken")
        self.assertIsNone(auto_update.notice())

    def test_chat_current_carries_notice_only_when_present(self):
        from richi_launcher import workspace_commands
        for pending in (None, {"status": "update_available", "version": "0.2.0"}):
            with self.subTest(pending=pending), patch.object(auto_update, "notice", return_value=pending), \
                    patch.object(workspace_commands, "current_chat", return_value={"chat_id": "c", "bound": True}), \
                    patch("builtins.print") as printed:
                workspace_commands.chat_command(["current"], {}, "c")
            result = json.loads(printed.call_args[0][0])
            self.assertEqual(result.get("update"), pending)

    def test_default_mode_distinguishes_unverified_same_version_release(self):
        auto_update.enable()
        releases.fetch_release.return_value = self.release("0.1.0")
        result = auto_update.run()
        self.assertEqual(result["status"], "release_available")
        self.assertEqual(result["action"], "richi update apply --version 0.1.0")
        installation.apply_release.assert_not_called()

    def test_check_only_does_not_recommend_incompatible_release(self):
        auto_update.enable()
        for changes in ({"python_min": [99, 0]}, {"database_schemas": [2, 3], "map_schema": 3}):
            with self.subTest(changes=changes):
                release = self.release()
                release["manifest"].update(changes)
                releases.fetch_release.return_value = release
                with patch.object(releases, "download_wheel") as download:
                    result = auto_update.run()
                self.assertEqual(result["status"], "incompatible_release")
                self.assertIn("error", result)
                self.assertNotIn("action", result)
                self.assertNotIn("action", self.state()["last_outcome"])
                self.assertIsNone(self.state()["in_progress"])
                self.assertIsNone(self.state()["quarantine"])
                self.assertEqual(self.state()["failure_count"], 0)
                download.assert_not_called()
                self.due()
        installation.apply_release.assert_not_called()

    def test_check_only_rejects_changed_wheel_for_verified_current_version(self):
        self.current["wheel_sha256"] = "b" * 64
        auto_update.enable()
        releases.fetch_release.return_value = self.release("0.1.0")
        with patch.object(releases, "download_wheel") as download:
            result = auto_update.run()
        self.assertEqual(result["status"], "release_changed")
        self.assertNotIn("action", result)
        self.assertIn("error", result)
        self.assertEqual(self.current["wheel_sha256"], "b" * 64)
        download.assert_not_called()
        installation.apply_release.assert_not_called()

    def legacy_policy(self):
        path = self.root / "auto.json"
        config = json.loads(path.read_text())
        config["format_version"] = 1
        config.pop("auto_install")
        installation._atomic_json(path, config)
        return path

    def test_legacy_policy_defaults_to_checks_and_migrates_without_installation(self):
        auto_update.enable(auto_install=True)
        path = self.legacy_policy()
        installation._atomic_json(self.root / "auto-pause.json",
                                  {"format_version": 1, "reason": "manual_rollback"})
        before = path.read_bytes()
        snapshot = auto_update.status()
        self.assertFalse(snapshot["auto_install"])
        self.assertEqual(snapshot["status"], "enabled")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(auto_update.run()["status"], "update_available")
        migrated = json.loads(path.read_text())
        self.assertEqual(migrated["format_version"], 2)
        self.assertFalse(migrated["auto_install"])
        # Previous launchers accept only format 1; they must not reinterpret
        # an enabled check-only policy as permission to install after rollback.
        with self.assertRaisesRegex(ConfigError, "Unsupported"):
            auto_update._read(self.ctx, "auto.json", None)
        installation.apply_release.assert_not_called()

    def test_legacy_policy_migrates_even_when_next_check_is_not_due(self):
        auto_update.enable()
        releases.fetch_release.return_value = None
        auto_update.run()
        path = self.legacy_policy()
        self.assertEqual(auto_update.run()["status"], "not_due")
        self.assertEqual(json.loads(path.read_text())["format_version"], 2)

    def test_legacy_rollback_migrates_before_old_launcher_can_read_policy(self):
        auto_update.enable()
        path = self.legacy_policy()
        with installation._locked(self.ctx):
            auto_update.pause_for_rollback(self.ctx, "seed")
        self.assertEqual(json.loads(path.read_text())["format_version"], 2)
        self.assertEqual(auto_update.status()["status"], "enabled")
        self.assertEqual(auto_update.run()["status"], "update_available")

    def test_checking_continues_after_manual_install_and_rollback(self):
        auto_update.enable()
        self.current = {"version": "0.2.0", "generation": "manual-release", "wheel_sha256": "a" * 64}
        self.assertEqual(auto_update.run()["status"], "up_to_date")
        self.due()
        with installation._locked(self.ctx):
            auto_update.pause_for_rollback(self.ctx, "seed")
        self.current = {"version": "0.1.0", "generation": "seed"}
        self.assertEqual(auto_update.run()["status"], "update_available")
        self.assertEqual(auto_update.status()["status"], "enabled")
        installation.apply_release.assert_not_called()

    def test_reenable_and_disable_revoke_installation_consent(self):
        self.assertTrue(auto_update.enable(auto_install=True)["auto_install"])
        self.assertFalse(auto_update.enable()["auto_install"])
        self.assertEqual(auto_update.run()["status"], "update_available")
        auto_update.enable(auto_install=True)
        self.assertFalse(auto_update.disable()["auto_install"])
        config = json.loads((self.root / "auto.json").read_text())
        self.assertFalse(config["auto_install"])
        installation.apply_release.assert_not_called()

    def test_plain_enable_revokes_before_waiting_for_a_real_installation_lock(self):
        auto_update.enable(auto_install=True)
        staged, continue_stage, revoked, enabled = [threading.Event() for unused in range(4)]
        self.addCleanup(continue_stage.set)
        failures = []
        write = auto_update._write
        def record_write(ctx, name, value):
            write(ctx, name, value)
            if name == "auto.json" and value.get("enabled") and value.get("auto_install") is False:
                revoked.set()
        def apply(release, **kwargs):
            with installation._locked(self.ctx):
                self.assertTrue(kwargs["before_apply"]())
                staged.set()
                self.assertTrue(continue_stage.wait(5))
                return self.apply(release, **kwargs)
        def enable_checks():
            try:
                auto_update.enable()
                enabled.set()
            except BaseException as exc:
                failures.append(exc)
        installation.apply_release.side_effect = apply
        with patch.object(auto_update, "_write", side_effect=record_write):
            tick, result = self.start_tick()
            self.assertTrue(staged.wait(5))
            control = threading.Thread(target=enable_checks)
            control.start()
            self.assertTrue(revoked.wait(5))
            self.assertFalse(enabled.wait(0.05))
            continue_stage.set()
            tick.join(5)
            control.join(5)
        self.assertFalse(tick.is_alive() or control.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(result[0]["status"], "cancelled")
        self.assertEqual(self.current["generation"], "seed")
        self.assertFalse(auto_update.status()["auto_install"])

    def test_failed_reenable_keeps_revocation_and_retires_old_attempt(self):
        self.prepare_activation()
        marker = self.prepared_files()
        journal = self.root / "setup-pending.json"
        original = journal.read_bytes()
        update_scheduler.install.side_effect = ConfigError("OS registration unavailable")
        with self.assertRaises(ConfigError):
            auto_update.enable()
        self.assertFalse(auto_update.status()["auto_install"])
        with patch.object(installation, "_state", return_value={"current": self.current["generation"]}):
            self.assertEqual(auto_update.run()["status"], "cancelled")
        self.assertIsNone(self.state()["in_progress"])
        self.due()
        self.assertEqual(auto_update.run()["status"], "update_available")
        self.assertEqual(marker.read_bytes(), b"prepared")
        self.assertEqual(journal.read_bytes(), original)
        installation.apply_release.assert_not_called()

    def test_legacy_interrupted_installation_is_retired_without_resuming_it(self):
        auto_update.enable(auto_install=True)
        self.pending()
        self.legacy_policy()
        self.assertEqual(auto_update.run()["status"], "cancelled")
        self.assertIsNone(self.state()["in_progress"])
        self.assertIsNone(self.state()["quarantine"])
        self.assertEqual(self.state()["approved_generation"], "seed")
        self.due()
        self.assertEqual(auto_update.run()["status"], "update_available")
        installation.apply_release.assert_not_called()

    def test_invalid_installation_consent_never_registers_scheduler(self):
        for value in ("true", 1, None):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                auto_update.enable(auto_install=value)
        update_scheduler.install.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_enable_failure_preserves_previous_policy_and_pause(self):
        auto_update.enable(auto_install=True)
        auto_update.pause_for_rollback(self.ctx, "seed")
        before = {name: (self.root / name).read_bytes() for name in
                  ("auto.json", "auto-state.json", "auto-pause.json")}
        update_scheduler.install.side_effect = ConfigError("OS registration unavailable")
        with self.assertRaises(ConfigError):
            auto_update.enable(3600, auto_install=True)
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in before})

    def test_interval_validation_never_registers_or_writes(self):
        for value in (True, "3600", 0, 899, 604801):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                auto_update.enable(value)
        update_scheduler.install.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_no_release_records_normal_outcome_then_due_check_is_read_only(self):
        auto_update.enable(3600)
        releases.fetch_release.return_value = None
        result = auto_update.run()
        self.assertEqual(result["status"], "no_release")
        self.assertEqual(result["next_due"], self.clock + 3600)
        before = {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}
        self.assertEqual(auto_update.run()["status"], "not_due")
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()})
        installation.apply_release.assert_not_called()

    def test_successful_update_tracks_generation_without_changing_workspaces(self):
        workspace = self.base / "workspace"
        workspace.mkdir()
        (workspace / "config.json").write_text('{"dev":true,"development":{"source":"/source"}}')
        (workspace / "memory.sqlite3").write_bytes(b"private synthetic database sentinel")
        before = {path: path.read_bytes() for path in workspace.iterdir()}
        with patch.dict(os.environ, {"RICHI_DB": str(workspace / "memory.sqlite3"),
                                     "RICHI_CONFIG": str(workspace / "config.json"),
                                     "RICHI_WORKSPACE": "absent", "CODEX_THREAD_ID": "unbound"}), \
                patch("richi_launcher.config.resolve_settings", side_effect=AssertionError("workspace access")):
            auto_update.enable(auto_install=True)
            result = auto_update.run()
            self.assertEqual(result["status"], "updated")
            self.assertEqual(self.state()["approved_generation"], self.current["generation"])
            self.due()
            self.assertEqual(auto_update.run()["status"], "up_to_date")
        self.assertEqual(before, {path: path.read_bytes() for path in workspace.iterdir()})
        self.assertEqual(installation.apply_release.call_count, 1)

    def test_feed_errors_back_off_exponentially_and_reset_after_success(self):
        auto_update.enable(3600)
        releases.fetch_release.side_effect = ConfigError("offline")
        for expected in (900, 1800, 3600, 3600):
            result = auto_update.run()
            self.assertEqual(result["status"], "check_failed")
            self.assertEqual(result["next_due"] - self.clock, expected)
            self.due()
        releases.fetch_release.side_effect = None
        releases.fetch_release.return_value = None
        auto_update.run()
        self.assertEqual(self.state()["failure_count"], 0)

    def test_rate_limit_during_rollback_lookup_waits_for_the_later_deadline(self):
        auto_update.enable(900, auto_install=True)
        from email.utils import formatdate
        for delay, reset in ((1200, 0), (0, 6000), (7200, 6000), (6000, 7200), ("date", 3600)):
            headers = {}
            if reset:
                headers.update({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(self.clock + reset)})
            if delay == "date":
                delay = 8000
                headers["Retry-After"] = formatdate(self.clock + delay, usegmt=True)
            elif delay:
                headers["retry-after"] = str(delay)
            with self.subTest(headers=headers), patch.object(releases, "build_opener") as opener, \
                    patch.object(releases.time, "time", return_value=self.clock):
                url = releases._API + "tags/v0.1.0"
                opener.return_value.open.side_effect = HTTPError(url, 403, "limited", headers, io.BytesIO())
                def limited(*args, **kwargs):
                    releases._stream_response(url, 1024, lambda block: True)
                installation.apply_release.side_effect = limited
                result = auto_update.run()
                self.assertEqual(result["status"], "download_failed")
                self.assertIsNone(self.state()["quarantine"])
                deadline = self.clock + max(reset, delay)
                self.assertGreaterEqual(result["next_due"], deadline)
                self.clock = deadline - 1
                self.assertEqual(auto_update.run()["status"], "not_due")
                self.due()
        installation.apply_release.side_effect = self.apply
        self.assertEqual(auto_update.run()["status"], "updated")

    def test_local_io_before_wheel_staging_retries_the_same_release(self):
        from richi_launcher import managed_runtime
        auto_update.enable(auto_install=True)
        installation.apply_release.side_effect = managed_runtime.ProvisioningIOError("directory sync")
        result = auto_update.run()
        self.assertEqual(result["status"], "check_failed")
        self.assertEqual(result["next_due"] - self.clock, 900)
        self.assertIsNone(self.state()["quarantine"])
        self.due()
        installation.apply_release.side_effect = self.apply
        self.assertEqual(auto_update.run()["status"], "updated")

    def test_download_network_failure_retries_without_quarantine(self):
        auto_update.enable(auto_install=True)
        installation.apply_release.side_effect = releases.TransientReleaseError("connection reset")
        result = auto_update.run()
        self.assertEqual(result["status"], "download_failed")
        self.assertEqual(result["next_due"] - self.clock, 900)
        self.assertIsNone(self.state()["quarantine"])
        self.due()
        installation.apply_release.side_effect = self.apply
        self.assertEqual(auto_update.run()["status"], "updated")

    def test_an_installation_reports_why_running_maps_were_not_handed_off(self):
        from richi_launcher import maps
        auto_update.enable(auto_install=True)
        with patch.object(maps.reconcile, "hand_off", side_effect=OSError("synthetic map search failure")):
            result = auto_update.run()
        self.assertEqual((result["status"], result["maps"], result["restart_maps_required"], result["maps_error"]),
                         ("updated", [], True, "synthetic map search failure"))

    def test_bad_candidate_quarantined_until_newer_release_or_explicit_enable(self):
        auto_update.enable(auto_install=True)
        installation.apply_release.side_effect = ConfigError("self-check failed")
        self.assertEqual(auto_update.run()["status"], "candidate_failed")
        self.due()
        # Replacing bytes within the same version does not silently bypass the
        # quarantine. An explicit enable can request retrying that release.
        releases.fetch_release.return_value = self.release(checksum="b" * 64)
        self.assertEqual(auto_update.run()["status"], "quarantined")
        self.assertEqual(installation.apply_release.call_count, 1)
        auto_update.enable(auto_install=True)
        installation.apply_release.side_effect = self.apply
        self.assertEqual(auto_update.run()["status"], "updated")
        self.due()
        releases.fetch_release.return_value = self.release("0.3.0")
        installation.apply_release.side_effect = ConfigError("self-check failed")
        self.assertEqual(auto_update.run()["status"], "candidate_failed")
        self.due()
        releases.fetch_release.return_value = self.release("0.4.0")
        installation.apply_release.side_effect = self.apply
        self.assertEqual(auto_update.run()["status"], "updated")
        self.assertIsNone(self.state()["quarantine"])

    def test_older_published_version_does_not_downgrade(self):
        self.current = {"version": "0.9.0", "generation": "release-0.9.0"}
        auto_update.enable(auto_install=True)
        self.assertEqual(auto_update.run()["status"], "older_release")
        installation.apply_release.assert_not_called()

    def test_disable_persists_even_when_service_removal_fails(self):
        auto_update.enable(auto_install=True)
        update_scheduler.remove.side_effect = ConfigError("OS removal unavailable")
        with self.assertRaises(ConfigError):
            auto_update.disable()
        self.assertEqual(auto_update.run()["status"], "disabled")
        self.assertFalse(auto_update.status()["enabled"])
        releases.fetch_release.assert_not_called()

    def test_disable_during_fetch_prevents_installation_and_overlap_is_busy(self):
        auto_update.enable(auto_install=True)
        entered, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        def fetch():
            entered.set()
            self.assertTrue(resume.wait(5))
            return self.release()
        releases.fetch_release.side_effect = fetch
        thread, result = self.start_tick()
        self.assertTrue(entered.wait(5))
        before = (self.root / "auto-state.json").read_bytes()
        self.assertEqual(auto_update.run()["status"], "busy")
        self.assertEqual((self.root / "auto-state.json").read_bytes(), before)
        self.assertFalse(auto_update.disable()["enabled"])
        resume.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0]["status"], "cancelled")
        installation.apply_release.assert_not_called()

    def test_reenable_during_fetch_owns_new_policy_and_old_tick_cannot_overwrite(self):
        auto_update.enable(auto_install=True)
        entered, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)
        def fetch():
            entered.set()
            self.assertTrue(resume.wait(5))
            return self.release()
        releases.fetch_release.side_effect = fetch
        thread, result = self.start_tick()
        self.assertTrue(entered.wait(5))
        auto_update.enable(1800)
        before = self.state()
        resume.set()
        thread.join(5)
        self.assertEqual(result[0]["status"], "cancelled")
        self.assertEqual(self.state(), before)

    def test_disable_after_staging_is_atomic_with_activation(self):
        auto_update.enable(auto_install=True)
        staged, activate = threading.Event(), threading.Event()
        self.addCleanup(activate.set)
        def apply(release, **kwargs):
            self.assertTrue(kwargs["before_apply"]())
            staged.set()
            self.assertTrue(activate.wait(5))
            return self.apply(release, **kwargs)
        installation.apply_release.side_effect = apply
        thread, result = self.start_tick()
        self.assertTrue(staged.wait(5))
        auto_update.disable()
        activate.set()
        thread.join(5)
        self.assertEqual(result[0]["status"], "cancelled")
        self.assertEqual(self.current["generation"], "seed")

    def test_enable_waits_until_concurrent_disable_finishes_removing_scheduler(self):
        auto_update.enable(auto_install=True)
        removing, resume, enabling, enabled = [threading.Event() for unused in range(4)]
        self.addCleanup(resume.set)
        order, failures = [], []
        def remove(ctx):
            removing.set()
            if not resume.wait(5):
                raise AssertionError("remove barrier expired")
            order.append("removed")
        def install(ctx):
            order.append("installed")
        def disable():
            try:
                auto_update.disable()
            except BaseException as exc:
                failures.append(exc)
        def enable():
            enabling.set()
            try:
                auto_update.enable(auto_install=True)
                enabled.set()
            except BaseException as exc:
                failures.append(exc)
        update_scheduler.remove.side_effect = remove
        update_scheduler.install.side_effect = install
        stopping = threading.Thread(target=disable)
        starting = threading.Thread(target=enable)
        stopping.start()
        self.assertTrue(removing.wait(5))
        starting.start()
        self.assertTrue(enabling.wait(5))
        self.assertFalse(enabled.wait(0.05))
        resume.set()
        stopping.join(5)
        starting.join(5)
        self.assertFalse(stopping.is_alive() or starting.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(order, ["removed", "installed"])
        self.assertTrue(auto_update.status()["enabled"])

    def test_rollback_pause_and_external_generation_change_require_reenable(self):
        auto_update.enable(auto_install=True)
        auto_update.pause_for_rollback(self.ctx, "seed")
        self.assertEqual(auto_update.run()["status"], "paused")
        releases.fetch_release.assert_not_called()
        auto_update.enable(auto_install=True)
        self.current = {"version": "0.3.0", "generation": "manual-release"}
        self.assertEqual(auto_update.run()["status"], "paused")
        self.assertEqual(auto_update.status()["pause"]["reason"], "installation_changed")
        releases.fetch_release.assert_not_called()
        auto_update.enable(auto_install=True)
        self.assertEqual(auto_update.run()["status"], "older_release")

    def pending(self, phase="applying"):
        state = self.state()
        state["in_progress"] = {"attempt_id": "crashed", "phase": phase, "started_at": self.clock,
                "expected_generation": "seed", "version": "0.2.0", "wheel_sha256": "a" * 64,
                "policy_id": json.loads((self.root / "auto.json").read_text())["policy_id"]}
        self.save(state)

    def prepare_activation(self):
        auto_update.enable(auto_install=True)
        self.pending()
        attempt = self.state()["in_progress"]
        with auto_update._activation_guard(self.ctx, attempt) as prepare:
            prepare("staged-release")
            self.assertEqual(self.state()["in_progress"]["target_generation"], "staged-release")
        self.assertEqual(self.state()["approved_generation"], "seed")

    def test_activation_rechecks_approval_for_the_expected_generation(self):
        auto_update.enable(auto_install=True)
        self.pending()
        state = self.state()
        state["approved_generation"] = "another-release"
        self.save(state)
        with auto_update._activation_guard(self.ctx, state["in_progress"]) as prepare:
            self.assertIs(prepare, False)
        self.assertEqual(self.state(), state)

    def test_recover_exact_target_before_final_approval(self):
        self.prepare_activation()
        self.current = {"version": "0.2.0", "generation": "staged-release", "wheel_sha256": "a" * 64}
        self.assertEqual(auto_update.run()["status"], "recovered_updated")
        self.assertEqual(self.state()["approved_generation"], "staged-release")
        self.assertIsNone(self.state()["in_progress"])
        releases.fetch_release.assert_not_called()

    def test_reject_manual_activation_even_if_prepared_bytes_match(self):
        self.prepare_activation()
        self.current = {"version": "0.2.0", "generation": "manual-release", "wheel_sha256": "a" * 64}
        marker = self.prepared_files("manual-release")
        journal = self.root / "setup-pending.json"
        original = journal.read_bytes()
        with patch.object(installation, "_state", return_value={"current": self.current["generation"]}):
            self.assertEqual(auto_update.run()["status"], "superseded")
        self.assertEqual(marker.read_bytes(), b"prepared")
        self.assertEqual(journal.read_bytes(), original)
        self.assertEqual(self.state()["approved_generation"], "seed")
        self.assertEqual(auto_update.run()["status"], "paused")

    def prepared_files(self, generation="staged-release"):
        from richi_launcher import setup_files
        marker = self.root / "staged-file"
        change = setup_files.change(marker, setup_files.file_value(b"prepared"))
        setup_files.begin(self.ctx, [change], generation=generation)
        self.assertTrue(marker.exists())
        return marker

    def test_restart_before_pointer_recovers_files_and_retries(self):
        self.prepare_activation()
        marker = self.prepared_files()
        with patch.object(installation, "_state", return_value={"current": self.current["generation"]}):
            self.assertEqual(auto_update.run()["status"], "interrupted_check")
        self.assertFalse(marker.exists())
        self.assertFalse(installation.files_pending(self.ctx))
        self.assertIsNone(self.state()["quarantine"])
        self.due()
        self.assertEqual(auto_update.run()["status"], "updated")

    def test_same_wheel_reports_a_damaged_rollback_without_blocking_a_new_release(self):
        self.current = {"version": "0.2.0", "generation": "release", "wheel_sha256": "a" * 64}
        local = dict(self.local(), previous={"python_error": "wrong Python"})
        with patch.object(installation, "status", return_value=local), \
                patch("richi_launcher.runtime_transition.pending", return_value=False):
            auto_update.enable(auto_install=True)
            result = auto_update.run()
            self.assertEqual((result["status"], result["error"]), ("unsupported", "wrong Python"))
            installation.apply_release.assert_not_called()
            self.due()
            releases.fetch_release.return_value = self.release("0.3.0")
            self.assertEqual(auto_update.run()["status"], "updated")

    def test_same_wheel_needs_explicit_install_consent_for_python_switch(self):
        self.current = {"version": "0.2.0", "generation": "release", "wheel_sha256": "a" * 64}
        with patch("richi_launcher.runtime_transition.pending", return_value=True) as pending:
            auto_update.enable()
            self.assertEqual(auto_update.run()["status"], "up_to_date")
            pending.assert_not_called()
            installation.apply_release.assert_not_called()
            auto_update.enable(auto_install=True)
            self.assertEqual(auto_update.run()["status"], "updated")
            installation.apply_release.assert_called_once()

    def test_withdrawing_a_failed_release_does_not_lift_quarantine(self):
        self.current = {"version": "0.1.0", "generation": "release", "wheel_sha256": "a" * 64}
        auto_update.enable(auto_install=True)
        installation.apply_release.side_effect = ConfigError("failed switch")
        self.assertEqual(auto_update.run()["status"], "candidate_failed")
        blocked = self.state()["quarantine"]
        for version in ("0.1.0", "0.2.0"):
            releases.fetch_release.return_value = self.release(version)
            self.due()
            expected = "up_to_date" if version == self.current["version"] else "quarantined"
            self.assertEqual(auto_update.run()["status"], expected)
            self.assertEqual(self.state()["quarantine"], blocked)
            installation.apply_release.assert_called_once()

    def test_ineligible_seed_does_not_unblock_a_failed_same_wheel_switch(self):
        self.current = {"version": "0.2.0", "generation": "release", "wheel_sha256": "a" * 64}
        auto_update.enable(auto_install=True)
        with patch("richi_launcher.runtime_transition.pending", return_value=True) as pending:
            installation.apply_release.side_effect = ConfigError("failed switch")
            self.assertEqual(auto_update.run()["status"], "candidate_failed")
            blocked = self.state()["quarantine"]
            installation.apply_release.side_effect = self.apply
            for eligible in (False, True):
                pending.return_value = eligible
                self.due()
                self.assertEqual(auto_update.run()["status"], "quarantined" if eligible else "up_to_date")
                self.assertEqual(self.state()["quarantine"], blocked)
                installation.apply_release.assert_called_once()
            auto_update.enable(auto_install=True)
            self.assertEqual(auto_update.run()["status"], "updated")
            self.assertIsNone(self.state()["quarantine"])

    def test_interrupted_runtime_download_retries_current_wheel(self):
        self.current = {"version": "0.2.0", "generation": "release", "wheel_sha256": "a" * 64}
        auto_update.enable(auto_install=True)
        with patch("richi_launcher.runtime_transition.pending", return_value=True):
            with patch.object(installation, "apply_release", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    auto_update.run()
            self.assertEqual(self.state()["in_progress"]["phase"], "checking")
            self.assertEqual(auto_update.run()["status"], "interrupted_check")
            self.assertIsNone(self.state()["quarantine"])
            self.due()
            self.assertEqual(auto_update.run()["status"], "updated")

    def test_recover_earlier_transfer_marker_without_quarantine(self):
        auto_update.enable(auto_install=True)
        self.pending()
        state = self.state()
        state["in_progress"]["python_transfer"] = True
        self.save(state)
        self.assertEqual(auto_update.run()["status"], "interrupted_check")
        self.assertIsNone(auto_update.status()["quarantine"])
        installation.apply_release.assert_not_called()

    def test_interruption_after_runtime_transfer_quarantines_candidate(self):
        def stop_after_transfer(*args, **kwargs):
            self.assertTrue(kwargs["before_stage"]())
            self.assertEqual(self.state()["in_progress"]["phase"], "applying")
            raise KeyboardInterrupt

        auto_update.enable(auto_install=True)
        with patch("richi_launcher.runtime_transition.pending", return_value=True), \
                patch.object(installation, "apply_release", side_effect=stop_after_transfer):
            with self.assertRaises(KeyboardInterrupt):
                auto_update.run()
        self.assertEqual(auto_update.run()["status"], "interrupted_candidate")
        self.assertEqual(self.state()["quarantine"]["version"], "0.2.0")

    def test_crash_after_verified_activation_recovers_without_reinstalling(self):
        auto_update.enable(auto_install=True)
        self.pending()
        self.current = {"version": "0.2.0", "generation": "release-0.2.0", "wheel_sha256": "a" * 64}
        state = self.state()
        # The activation guard approved this generation before interruption;
        # only the final outcome journal write was lost.
        state["approved_generation"] = self.current["generation"]
        self.save(state)
        self.assertEqual(auto_update.run()["status"], "recovered_updated")
        self.assertEqual(self.state()["approved_generation"], "release-0.2.0")
        releases.fetch_release.assert_not_called()
        installation.apply_release.assert_not_called()

    def test_manual_same_wheel_after_interruption_requires_explicit_reenable(self):
        auto_update.enable(auto_install=True)
        self.pending()
        self.current = {"version": "0.2.0", "generation": "manual-same-wheel", "wheel_sha256": "a" * 64}
        self.assertEqual(auto_update.run()["status"], "superseded")
        self.assertEqual(auto_update.status()["status"], "paused")
        self.assertEqual(self.state()["approved_generation"], "seed")
        self.assertEqual(auto_update.run()["status"], "paused")
        releases.fetch_release.assert_not_called()
        installation.apply_release.assert_not_called()

    def test_crash_before_activation_quarantines_incomplete_candidate(self):
        auto_update.enable(auto_install=True)
        self.pending()
        self.assertEqual(auto_update.run()["status"], "interrupted_candidate")
        self.due()
        self.assertEqual(auto_update.run()["status"], "quarantined")
        installation.apply_release.assert_not_called()

    def test_crash_during_feed_check_uses_retry_schedule(self):
        auto_update.enable(auto_install=True)
        self.pending("checking")
        result = auto_update.run()
        self.assertEqual(result["status"], "interrupted_check")
        self.assertEqual(result["next_due"] - self.clock, 900)
        self.assertIsNone(self.state()["quarantine"])

    def test_interrupted_attempt_does_not_override_manual_generation_change(self):
        auto_update.enable(auto_install=True)
        self.pending()
        self.current = {"version": "0.1.0", "generation": "manually-restored", "wheel_sha256": "b" * 64}
        self.assertEqual(auto_update.run()["status"], "superseded")
        self.assertEqual(auto_update.status()["status"], "paused")
        installation.apply_release.assert_not_called()

    def test_malformed_attempt_journal_fails_closed(self):
        auto_update.enable(auto_install=True)
        state = self.state()
        state["in_progress"] = {"phase": "applying"}
        self.save(state)
        with self.assertRaisesRegex(ConfigError, "journal"):
            auto_update.run()
        releases.fetch_release.assert_not_called()

    def test_recovery_cannot_overwrite_policy_after_explicit_reenable(self):
        auto_update.enable(auto_install=True)
        self.pending()
        stale = self.state()["in_progress"]
        self.current = {"version": "0.2.0", "generation": "release-0.2.0", "wheel_sha256": "a" * 64}
        auto_update.enable(3600)
        before = self.state()
        self.assertEqual(auto_update._recovery(self.ctx, stale)["status"], "cancelled")
        self.assertEqual(self.state(), before)

    def test_recovery_rechecks_manual_rollback_pause_before_approving_generation(self):
        auto_update.enable(auto_install=True)
        self.pending()
        stale = self.state()["in_progress"]
        self.current = {"version": "0.2.0", "generation": "release-0.2.0", "wheel_sha256": "a" * 64}
        auto_update.pause_for_rollback(self.ctx, "seed")
        before = self.state()
        self.assertEqual(auto_update._recovery(self.ctx, stale)["status"], "cancelled")
        self.assertEqual(self.state(), before)

    def test_history_and_error_messages_are_bounded(self):
        auto_update.enable(900)
        releases.fetch_release.side_effect = ConfigError("x" * 2000)
        for unused in range(25):
            auto_update.run()
            self.due()
        state = self.state()
        self.assertEqual(len(state["history"]), 20)
        self.assertLessEqual(len(state["last_outcome"]["error"]), 500)
        self.assertLess((self.root / "auto-state.json").stat().st_size, 20000)

    def test_corrupt_or_symlinked_policy_fails_closed(self):
        self.root.mkdir()
        target = self.base / "foreign.json"
        target.write_text('{"format_version":1,"enabled":true}')
        (self.root / "auto.json").symlink_to(target)
        with self.assertRaises(ConfigError):
            auto_update.run()
        self.assertEqual(target.read_text(), '{"format_version":1,"enabled":true}')
        releases.fetch_release.assert_not_called()


class TransientReleaseTests(unittest.TestCase):
    def test_http_and_transport_failures_are_classified(self):
        url = "https://api.github.com/repos/Hidanio/Richi/releases/latest"

        def http_error(code, message):
            # Python 3.14 warns about an unclosed HTTPError when it is collected,
            # maybe inside another test's captured stderr; with a body 3.9 closes it too.
            error = HTTPError(url, code, message, {}, io.BytesIO())
            self.addCleanup(error.close)
            return error
        for error, expected in ((URLError("offline"), releases.TransientReleaseError),
                (http_error(429, "rate limit"), releases.TransientReleaseError),
                (http_error(503, "unavailable"), releases.TransientReleaseError),
                (http_error(403, "forbidden"), ConfigError)):
            with self.subTest(error=error), patch.object(releases, "build_opener") as opener:
                opener.return_value.open.side_effect = error
                with self.assertRaises(expected) as caught:
                    releases._stream_response(url, 1024, lambda block: True)
                if expected is ConfigError:
                    self.assertNotIsInstance(caught.exception, releases.TransientReleaseError)


if __name__ == "__main__":
    unittest.main()
