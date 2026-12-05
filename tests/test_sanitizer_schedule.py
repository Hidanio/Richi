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
from richi import sanitizer_schedule as schedule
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
