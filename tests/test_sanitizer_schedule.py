"""User-timer and notification integration without touching the actual OS session."""
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cli_environment import isolate_cli
from richi import sanitizer, sanitizer_schedule as schedule
from richi.errors import MemoryError
from richi_launcher import config, workspaces


class SanitizerScheduleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-sanitizer-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        isolate_cli(self, self.root)
        self.console = self.root / 'installation $d %n "x"' / "bin" / "richi"
        self.console.parent.mkdir(parents=True)
        self.console.write_text("fixture")
        self.console.chmod(0o700)
        context = patch.object(schedule.richi_bootstrap, "context",
                               return_value={"original_prefix": str(self.console.parent.parent)})
        context.start()
        self.addCleanup(context.stop)
        self.manager_query = schedule.os_jobs._query
        self.registered = set()
        self.calls = []
        for name, effect in (("_query", self.query), ("_run", self.run_manager)):
            mock = patch.object(schedule.os_jobs, name, side_effect=effect)
            mock.start()
            self.addCleanup(mock.stop)

    def workspace(self, name="default"):
        if name != "default":
            workspaces.create_workspace(name)
        settings = config.resolve_settings(workspace=name)
        settings.database.parent.mkdir(parents=True, exist_ok=True)
        return settings

    def query(self, plan):
        loaded = plan["label"] in self.registered
        return dict(registered=loaded, active=loaded, enabled=loaded,
                    service_registered=loaded and plan["backend"] == "systemd")

    def run_manager(self, plan, args):
        self.calls.append(args)
        if "bootstrap" in args or "enable" in args:
            self.registered.add(plan["label"])
        if "bootout" in args or "disable" in args:
            self.registered.discard(plan["label"])

    def test_macos_hourly_job_uses_permanent_console_and_does_not_remove_other_workspace(self):
        with patch.object(schedule.sys, "platform", "darwin"):
            first, second = self.workspace(), self.workspace("other")
            job = schedule.set_enabled(first, True)
            other = schedule.set_enabled(second, True)
            self.assertNotEqual(job["label"], other["label"])
            directory = Path.home() / "Library" / "LaunchAgents"
            path = directory / (job["label"] + ".plist")
            plist = plistlib.loads(path.read_bytes())
            self.assertEqual(plist["Label"], job["label"])
            self.assertTrue(plist["RunAtLoad"])
            self.assertEqual(plist["StartInterval"], 3600)
            self.assertEqual(plist["ProgramArguments"][-6:],
                             [str(self.console), "-w", "default", "sanitizer", "check", "--notify"])
            self.assertEqual(plist["ProgramArguments"][:2], ["/usr/bin/env", "-i"])
            self.assertEqual(schedule.set_enabled(first, True)["status"], "already_installed")
            self.assertEqual(schedule.set_enabled(first, False)["status"], "removed")
            self.assertFalse(path.exists())
            self.assertEqual(self.registered, {other["label"]})
            self.assertTrue((directory / (other["label"] + ".plist")).is_file())

    def test_linux_units_preserve_arguments_profile_and_notification_bus(self):
        config_home = self.root / 'config %d $x'
        with patch.object(schedule.sys, "platform", "linux"), patch.dict(os.environ, XDG_CONFIG_HOME=str(config_home)):
            settings = self.workspace()
            result = schedule.set_enabled(settings, True)
            directory = config_home / "systemd" / "user"
            service = directory / (result["label"] + ".service")
            timer = directory / (result["label"] + ".timer")
            line = next(s for s in service.read_text().splitlines() if s.startswith("ExecStart="))
            argv = [arg.replace("%%", "%").replace("$$", "$") for arg in shlex.split(line.split("=", 1)[1])]
            self.assertEqual(argv[-6:], [str(self.console), "-w", "default", "sanitizer", "check", "--notify"])
            self.assertIn("XDG_CONFIG_HOME=" + str(config_home), argv)
            self.assertIn("DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus", argv)
            self.assertIn("config %%d $$x", line)
            self.assertIn("OnActiveSec=1s", timer.read_text())
            self.assertIn("OnUnitInactiveSec=1h", timer.read_text())
            self.assertIn(["--user", "enable", "--now", result["label"] + ".timer"], self.calls)
            schedule.set_enabled(settings, False)
            self.assertFalse(timer.exists())
            self.assertFalse(service.exists())

    def test_unavailable_manager_on_first_enable_does_not_block_offline_interval_edits(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(schedule.sys, "platform", platform):
                settings = self.workspace(platform)
                with patch.object(schedule.os_jobs, "_query", side_effect=config.ConfigError("offline")):
                    with self.assertRaisesRegex(MemoryError, "offline"):
                        sanitizer.configure(settings, enabled=True)
                    self.assertNotIn("schedule_pending", sanitizer.status(settings))
                    current = sanitizer.configure(settings, interval_hours=5, growth_bytes=42)
                    self.assertFalse(sanitizer.configure(settings, enabled=False)["enabled"])
                self.assertEqual(self.calls, [])
                self.assertFalse(current["enabled"])
                self.assertEqual((current["interval_hours"], current["growth_bytes"]), (5, 42))
                self.assertTrue(sanitizer.configure(settings, enabled=True)["enabled"])
                self.assertTrue(schedule.os_jobs._inventory(schedule._plan(settings, 5)))
                self.calls.clear()

    def test_existing_hourly_jobs_can_be_rescheduled_and_disabled_in_place(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(schedule.sys, "platform", platform):
                settings = self.workspace(platform)
                legacy = sanitizer.configure(settings, enabled=True, growth_bytes=42)
                del legacy["interval_hours"]
                sanitizer._save(settings, legacy)
                self.assertEqual(sanitizer.status(settings)["interval_hours"], 1)
                plan = schedule._plan(settings)
                timer = next(path for path in plan["files"] if path.suffix in {".timer", ".plist"})
                if platform == "linux":
                    self.assertIn("Description=Check Richi sanitizer at login and hourly\n", timer.read_text())
                original = timer.read_bytes()
                self.calls.clear()
                changed = sanitizer.configure(settings, interval_hours=5)
                self.assertEqual(changed["schedule"]["label"], plan["label"])
                self.assertIn(plan["label"], self.registered)
                self.assertEqual(changed["growth_bytes"], 42)
                if platform == "darwin":
                    self.assertEqual(plistlib.loads(timer.read_bytes())["StartInterval"], 18000)
                    self.assertEqual([args[0] for args in self.calls], ["bootout", "bootstrap"])
                else:
                    self.assertIn("OnUnitInactiveSec=5h\n", timer.read_text())
                    self.assertIn(["--user", "disable", "--now", timer.name], self.calls)
                    self.assertIn(["--user", "daemon-reload"], self.calls)
                    self.assertIn(["--user", "enable", "--now", timer.name], self.calls)
                self.calls.clear()
                sanitizer.configure(settings, enabled=True, interval_hours=5)
                sanitizer.configure(settings, leftover_bytes=0)
                self.assertEqual(self.calls, [])
                sanitizer.configure(settings, enabled=False, interval_hours=1)
                self.assertFalse(timer.exists())
                self.assertNotIn(plan["label"], self.registered)
                sanitizer.configure(settings, enabled=True)
                self.assertEqual(timer.read_bytes(), original)

    def test_reschedule_restores_the_old_timer_after_registration_or_save_failure(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(schedule.sys, "platform", platform):
                settings = self.workspace(platform)
                saved = sanitizer.configure(settings, enabled=True, interval_hours=5)
                plan = schedule._plan(settings, 5)

                def reject_new_interval(job, args):
                    if job["files"] != plan["files"] and ("bootstrap" in args or "enable" in args):
                        raise config.ConfigError("registration failed")
                    self.run_manager(job, args)

                with patch.object(schedule.os_jobs, "_run", side_effect=reject_new_interval):
                    with self.assertRaisesRegex(MemoryError, "registration failed"):
                        sanitizer.configure(settings, enabled=True, interval_hours=3, growth_bytes=0)
                self.assertEqual(sanitizer.status(settings), saved)
                self.assertIn(plan["label"], self.registered)
                self.assertEqual(schedule.os_jobs._inventory(plan), list(plan["files"]))
                save = sanitizer._save

                def fail_commit(settings, state):
                    if state["interval_hours"] == 8:
                        raise OSError("cannot save")
                    save(settings, state)

                with patch.object(sanitizer, "_save", side_effect=fail_commit):
                    with self.assertRaisesRegex(OSError, "cannot save"):
                        sanitizer.configure(settings, interval_hours=8)
                self.assertEqual(sanitizer.status(settings), saved)
                self.assertIn(plan["label"], self.registered)
                self.assertEqual(schedule.os_jobs._inventory(plan), list(plan["files"]))

    def test_uncertain_registration_can_be_retried_or_disabled_after_reconnect(self):
        for platform in ("darwin", "linux"):
            for action in ("retry", "disable", "other", "tampered", "first", "rollback"):
                with self.subTest(platform=platform, action=action), patch.object(schedule.sys, "platform", platform):
                    settings = self.workspace(platform + action)
                    saved = sanitizer.configure(settings, enabled=action != "first", growth_bytes=42)
                    plan = schedule._plan(settings, 5)

                    def disconnected(job):
                        if job["files"] == plan["files"] and job["label"] in self.registered:
                            raise config.ConfigError("lost connection")
                        return self.query(job)

                    with patch.object(schedule.os_jobs, "_query", side_effect=disconnected):
                        with self.assertRaisesRegex(MemoryError, "lost connection"):
                            sanitizer.configure(settings, enabled=True, interval_hours=5, growth_bytes=0)
                    self.assertEqual(sanitizer.status(settings), dict(saved, schedule_pending=True))
                    self.assertEqual(schedule.os_jobs._inventory(plan), list(plan["files"]))
                    self.assertIn(plan["label"], self.registered)
                    self.calls.clear()
                    if action == "tampered":
                        timer = next(path for path in plan["files"] if path.suffix in {".timer", ".plist"})
                        timer.write_text("custom timer")
                        with self.assertRaisesRegex(MemoryError, "modified"):
                            sanitizer.configure(settings, enabled=False)
                        self.assertEqual(self.calls, [])
                        self.assertEqual(timer.read_text(), "custom timer")
                        continue
                    if action == "rollback":
                        save = sanitizer._save

                        def fail_commit(settings, state):
                            if state["interval_hours"] == 3:
                                raise OSError("no space")
                            save(settings, state)

                        with patch.object(sanitizer, "_save", side_effect=fail_commit):
                            with self.assertRaisesRegex(OSError, "no space"):
                                sanitizer.configure(settings, interval_hours=3)
                        self.assertTrue(schedule.os_jobs._inventory(schedule._plan(settings, 1)))
                    if action in ("disable", "first", "rollback"):
                        if action == "first":
                            current = sanitizer.configure(settings, retry_schedule=True)
                        else:
                            current = sanitizer.configure(settings, enabled=False)
                        self.assertFalse(current["enabled"])
                        self.assertNotIn(plan["label"], self.registered)
                        self.assertFalse(schedule.os_jobs._inventory(plan))
                    else:
                        target = 5 if action == "retry" else 3
                        current = sanitizer.configure(settings, interval_hours=target)
                        self.assertEqual(current["interval_hours"], target)
                        self.assertTrue(schedule.os_jobs._inventory(schedule._plan(settings, target)))
                        self.assertIn(plan["label"], self.registered)
                    self.assertEqual(current["growth_bytes"], 42)
                    self.assertNotIn("schedule_change", sanitizer._state(settings))

    def test_save_failure_does_not_reload_an_unloaded_launch_agent(self):
        for variant in ("unloaded", "absent", "pending", "retry", "revert"):
            with self.subTest(variant=variant), patch.object(schedule.sys, "platform", "darwin"):
                settings = self.workspace(variant)
                saved = sanitizer.configure(settings, enabled=True)
                plan = schedule._plan(settings)
                self.registered.remove(plan["label"])
                plist, = plan["files"]
                if variant == "absent":
                    plist.unlink()
                elif variant in ("pending", "retry", "revert"):
                    sanitizer._save(settings, dict(saved, schedule_change=[1, 5]))
                    if variant != "retry":
                        plist.write_bytes(schedule._plan(settings, 5)["files"][plist])
                save = sanitizer._save

                def fail_commit(settings, state):
                    if state["growth_bytes"] == 99:
                        raise OSError("no space")
                    save(settings, state)

                self.calls.clear()
                with patch.object(sanitizer, "_save", side_effect=fail_commit):
                    with self.assertRaisesRegex(OSError, "no space"):
                        if variant in ("retry", "revert"):
                            sanitizer.configure(settings, retry_schedule=True, growth_bytes=99)
                        else:
                            sanitizer.configure(settings, interval_hours=5, growth_bytes=99)
                self.assertEqual(sanitizer.status(settings)["growth_bytes"], saved["growth_bytes"])
                self.assertEqual([args[0] for args in self.calls], ["bootstrap", "bootout"])
                self.assertNotIn(plan["label"], self.registered)
                self.assertEqual(schedule.os_jobs._inventory(plan), [] if variant == "absent" else [plist])
                self.assertTrue(sanitizer.status(settings)["schedule_pending"])
                self.assertTrue(sanitizer.configure(settings, retry_schedule=True)["enabled"])
                self.assertIn(plan["label"], self.registered)

    def test_systemd_rollback_restores_activity_and_autostart_independently(self):
        for active in (False, True):
            for failure in ("register", "save", "retrysave", "revert"):
                with self.subTest(active=active, failure=failure), patch.object(schedule.sys, "platform", "linux"):
                    settings = self.workspace(failure + str(int(active)))
                    saved = sanitizer.configure(settings, enabled=True, interval_hours=5)
                    previous = schedule._plan(settings, 5)
                    if failure in ("retrysave", "revert"):
                        sanitizer._save(settings, dict(saved, schedule_change=[5, 3]))
                        for path, content in schedule._plan(settings, 3)["files"].items():
                            path.write_bytes(content)
                    flags = dict(active=active, enabled=not active)
                    save = sanitizer._save

                    def query(job):
                        return dict(flags, registered=all(p.exists() for p in job["files"]), service_registered=True)

                    def run(job, args):
                        if failure == "register" and job["files"] != previous["files"] and "enable" in args:
                            raise config.ConfigError("registration failed")
                        if "disable" in args:
                            flags.update(active=False, enabled=False)
                        if "enable" in args:
                            flags["enabled"] = True
                        if "start" in args or ("enable" in args and "--now" in args):
                            flags["active"] = True

                    def commit(settings, state):
                        if failure != "register" and state["growth_bytes"] == 99:
                            raise OSError("no space")
                        save(settings, state)

                    with patch.object(schedule.os_jobs, "_query", side_effect=query), \
                            patch.object(schedule.os_jobs, "_run", side_effect=run), \
                            patch.object(sanitizer, "_save", side_effect=commit):
                        with self.assertRaisesRegex((MemoryError, OSError), "registration failed|no space"):
                            sanitizer.configure(settings, interval_hours=5 if failure == "revert" else 3,
                                                growth_bytes=99)
                    self.assertEqual(flags, dict(active=active, enabled=not active))
                    self.assertEqual(schedule.os_jobs._inventory(previous), list(previous["files"]))

    def test_failed_systemd_retry_undoes_only_the_activation_it_started(self):
        for active, enabled in ((False, False), (True, False), (False, True)):
            with self.subTest(active=active, enabled=enabled), patch.object(schedule.sys, "platform", "linux"):
                settings = self.workspace("retry" + str(int(active)) + str(int(enabled)))
                saved = sanitizer.configure(settings, interval_hours=1)
                sanitizer._save(settings, dict(saved, schedule_change=[5]))
                plan = schedule._plan(settings, 5)
                for path, content in plan["files"].items():
                    schedule.os_jobs._write(path, content)
                flags = dict(active=active, enabled=enabled)

                def query(job):
                    return dict(flags, registered=True, service_registered=True)

                def run(job, args):
                    if "enable" in args:
                        flags["enabled"] = True
                        if enabled:
                            flags["active"] = True
                        raise config.ConfigError("activation failed")
                    if "disable" in args:
                        flags["enabled"] = False
                    if "stop" in args:
                        flags["active"] = False

                with patch.object(schedule.os_jobs, "_query", side_effect=query), \
                        patch.object(schedule.os_jobs, "_run", side_effect=run):
                    with self.assertRaisesRegex(MemoryError, "activation failed"):
                        sanitizer.configure(settings, enabled=True, interval_hours=5)
                self.assertEqual(flags, dict(active=active, enabled=enabled))
                self.assertTrue(sanitizer.status(settings)["schedule_pending"])
                self.assertEqual(schedule.os_jobs._inventory(plan), list(plan["files"]))

    def test_failed_retry_never_activates_an_unfinished_first_install(self):
        for platform, partial in (("darwin", False), ("linux", False), ("linux", True)):
            with self.subTest(platform=platform, partial=partial), patch.object(schedule.sys, "platform", platform):
                settings = self.workspace(platform + ("partial" if partial else "complete"))
                saved = sanitizer.configure(settings, interval_hours=1)
                plan = schedule._plan(settings, 5)
                sanitizer._save(settings, dict(saved, schedule_change=[5]))
                for path, content in plan["files"].items():
                    if not partial or path.suffix == ".service":
                        schedule.os_jobs._write(path, content)

                def reject_retry(job, args):
                    if job["files"] != plan["files"] and ("enable" in args or "bootstrap" in args):
                        raise config.ConfigError("registration failed")
                    self.run_manager(job, args)

                with patch.object(schedule.os_jobs, "_run", side_effect=reject_retry):
                    with self.assertRaisesRegex(MemoryError, "registration failed"):
                        sanitizer.configure(settings, enabled=True, interval_hours=3)
                self.assertNotIn(plan["label"], self.registered)
                self.assertFalse(sanitizer.status(settings)["enabled"])
                sanitizer.configure(settings, enabled=False)
                self.assertFalse(schedule.os_jobs._inventory(plan))

    def test_restoring_files_does_not_confirm_a_stopped_job_is_running(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(schedule.sys, "platform", platform):
                settings = self.workspace(platform)
                saved = sanitizer.configure(settings, enabled=True)
                plan = schedule._plan(settings)

                def offline_after_stop(job):
                    if job["label"] not in self.registered:
                        raise config.ConfigError("lost connection")
                    return self.query(job)

                with patch.object(schedule.os_jobs, "_query", side_effect=offline_after_stop):
                    with self.assertRaisesRegex(MemoryError, "lost connection"):
                        sanitizer.configure(settings, interval_hours=5)
                self.assertEqual(schedule.os_jobs._inventory(plan), list(plan["files"]))
                self.assertNotIn(plan["label"], self.registered)
                self.assertEqual(sanitizer.status(settings), dict(saved, schedule_pending=True))
                self.assertEqual(sanitizer.configure(settings, interval_hours=1), saved)
                self.assertIn(plan["label"], self.registered)
                self.calls.clear()
                sanitizer.configure(settings, retry_schedule=True)
                self.assertEqual(self.calls, [])

    def test_reschedule_refuses_a_timer_edited_outside_richi(self):
        with patch.object(schedule.sys, "platform", "linux"):
            settings = self.workspace()
            saved = sanitizer.configure(settings, enabled=True)
            plan = schedule._plan(settings)
            timer = plan["directory"] / (plan["label"] + ".timer")
            timer.write_text("custom timer")
            self.calls.clear()
            with self.assertRaisesRegex(MemoryError, "modified"):
                sanitizer.configure(settings, interval_hours=5)
            self.assertEqual(self.calls, [])
            self.assertEqual(timer.read_text(), "custom timer")
            self.assertEqual(sanitizer.status(settings), saved)

    def test_partial_unlink_leaves_a_service_that_systemd_can_verify(self):
        with patch.object(schedule.sys, "platform", "linux"):
            settings = self.workspace()
            sanitizer.configure(settings, enabled=True)
            plan = schedule._plan(settings)
            unlink = Path.unlink

            def fail_second(path):
                if len(schedule.os_jobs._inventory(plan)) == 1:
                    raise OSError("unlink interrupted")
                unlink(path)

            with patch.object(Path, "unlink", fail_second):
                with self.assertRaisesRegex(MemoryError, "unlink interrupted"):
                    sanitizer.configure(settings, enabled=False)
            remaining, = schedule.os_jobs._inventory(plan)
            self.assertEqual(remaining.suffix, ".service")

            def manager(job, args, checked=True):
                if "show" not in args:
                    return self.run_manager(job, args)
                path = job["directory"] / args[2]
                status = (f"LoadState=loaded\nFragmentPath={path}\nDropInPaths=\n"
                          if path.exists() else "LoadState=not-found\n")
                return subprocess.CompletedProcess(args, 0, status, "")

            with patch.object(schedule.os_jobs, "_query", self.manager_query), \
                    patch.object(schedule.os_jobs, "_run", side_effect=manager):
                result = sanitizer.configure(settings, enabled=False)
            self.assertFalse(result["enabled"])
            self.assertNotIn("schedule_pending", result)
            self.assertFalse(remaining.exists())

    def test_retry_reloads_stale_systemd_units_after_interrupted_removal(self):
        class Interrupted(BaseException):
            pass

        for action in ("disable", "replace"):
            for retry in ("restore", "disable", "replace"):
                with self.subTest(action=action, retry=retry), patch.object(schedule.sys, "platform", "linux"):
                    settings = self.workspace(action + retry)
                    saved = sanitizer.configure(settings, enabled=True)
                    plan = schedule._plan(settings)
                    reload = ["--user", "daemon-reload"]

                    def interrupt(job, args):
                        if args == reload:
                            if action == "disable":
                                raise config.ConfigError("reload failed")
                            # Abrupt exit bypasses the in-process rollback.
                            raise Interrupted()
                        self.run_manager(job, args)

                    with patch.object(schedule.os_jobs, "_run", side_effect=interrupt):
                        with self.assertRaises(MemoryError if action == "disable" else Interrupted):
                            sanitizer.configure(settings, enabled=action == "replace", interval_hours=5)
                    self.assertEqual(sanitizer.status(settings), dict(saved, schedule_pending=True))
                    self.assertNotIn(plan["label"], self.registered)
                    self.assertEqual(len(schedule.os_jobs._inventory(plan)), int(action == "replace"))
                    self.calls.clear()

                    def stale(job):
                        if reload not in self.calls:
                            return dict(registered=True, active=False, enabled=False, service_registered=True)
                        return self.query(job)

                    options = {"restore": dict(retry_schedule=True), "disable": dict(enabled=False),
                               "replace": dict(interval_hours=5)}
                    with patch.object(schedule.os_jobs, "_query", side_effect=stale):
                        result = sanitizer.configure(settings, **options[retry])
                    self.assertEqual(self.calls[0], reload)
                    self.assertNotIn("schedule_pending", result)
                    self.assertEqual(result["enabled"], retry != "disable")
                    self.assertEqual(result["interval_hours"], 5 if retry == "replace" else 1)
                    self.assertEqual(plan["label"] in self.registered, result["enabled"])

    def test_failed_reload_can_leave_the_stopped_timer_loaded(self):
        with patch.object(schedule.sys, "platform", "linux"):
            settings = self.workspace()
            saved = sanitizer.configure(settings, enabled=True)
            plan = schedule._plan(settings)
            service = plan["directory"] / (plan["label"] + ".service")
            service_inode = service.stat().st_ino
            self.calls.clear()

            def loaded(job):
                return dict(self.query(job), registered=True, service_registered=True)

            def fail_first_reload(job, args):
                reload = ["--user", "daemon-reload"]
                first = args == reload and reload not in self.calls
                self.run_manager(job, args)
                if first:
                    raise config.ConfigError("reload failed")

            with patch.object(schedule.os_jobs, "_query", side_effect=loaded), \
                    patch.object(schedule.os_jobs, "_run", side_effect=fail_first_reload):
                with self.assertRaisesRegex(MemoryError, "reload failed"):
                    sanitizer.configure(settings, interval_hours=5)
            self.assertEqual(sanitizer.status(settings), saved)
            self.assertIn(plan["label"], self.registered)
            self.assertEqual(schedule.os_jobs._inventory(plan), list(plan["files"]))
            self.assertEqual(service.stat().st_ino, service_inode)

    def test_modified_unit_survives_disable_and_failed_registration_is_retryable(self):
        with patch.object(schedule.sys, "platform", "darwin"):
            settings = self.workspace()
            with patch.object(schedule.os_jobs, "_run", side_effect=config.ConfigError("no GUI session")):
                with self.assertRaisesRegex(MemoryError, "no GUI session"):
                    schedule.set_enabled(settings, True)
            self.assertFalse(list((Path.home() / "Library/LaunchAgents").glob("*.plist")))
            result = schedule.set_enabled(settings, True)
            path = Path.home() / "Library/LaunchAgents" / (result["label"] + ".plist")
            path.write_text("unrelated content")
            with self.assertRaises(MemoryError):
                schedule.set_enabled(settings, False)
            self.assertEqual(path.read_text(), "unrelated content")
            self.assertIn(result["label"], self.registered)

    def test_notifications_only_submit_static_messages_and_surface_delivery_failures(self):
        alert = {"reasons": ["low_disk", "large_leftovers", "arbitrary text"], "path": "user provided path"}
        for platform, binary in (("darwin", "/usr/bin/osascript"), ("linux", "/fixture/notify-send")):
            with self.subTest(platform=platform), patch.object(schedule.sys, "platform", platform), \
                    patch.object(schedule.shutil, "which", return_value=binary), \
                    patch.object(schedule.subprocess, "run") as send:
                send.return_value = subprocess.CompletedProcess([], 0, "", "")
                self.assertEqual(schedule.notify(None, alert)["status"], "submitted")
                args = send.call_args.args[0]
                self.assertEqual(args[0], binary)
                self.assertNotIn("arbitrary text", " ".join(args))
                self.assertNotIn("user provided path", " ".join(args))
                self.assertIn("Санитайзер", " ".join(args))
                send.return_value = subprocess.CompletedProcess([], 1, "", "session unavailable")
                with self.assertRaisesRegex(MemoryError, "session unavailable"):
                    schedule.notify(None, alert)
        with patch.object(schedule.sys, "platform", "linux"), patch.object(schedule.shutil, "which", return_value=None):
            with self.assertRaisesRegex(MemoryError, "notify-send"):
                schedule.notify(None, alert)


if __name__ == "__main__":
    unittest.main()
