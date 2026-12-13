import tempfile
import unittest
from unittest.mock import patch

from cli_environment import isolate_cli
from richi import memory


class SanitizerCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = memory.parser()

    def parse(self, *args):
        return self.cli.parse_args(["sanitizer", *args])

    def test_partial_configuration_preserves_omitted_options(self):
        args = self.parse("configure", "--leftover-gb", "0")
        self.assertEqual(args.leftover_bytes, 0)
        self.assertIsNone(args.min_free_bytes)
        self.assertIsNone(args.enabled)
        self.assertIsNone(args.interval_hours)
        args = self.parse("configure", "--disable", "--min-free-gb", "1.000000001")
        self.assertIs(args.enabled, False)
        self.assertEqual(args.min_free_bytes, 1_000_000_001)
        self.assertIsNone(args.leftover_bytes)
        args = self.parse("configure", "--enable", "--leftover-gb", "0.0000000001")
        self.assertIs(args.enabled, True)
        self.assertEqual(args.leftover_bytes, 1)

    def test_interval_changes_preserve_thresholds_and_enablement(self):
        with tempfile.TemporaryDirectory() as root:
            isolate_cli(self, root)
            memory.run(self.cli.parse_args(["init"]))
            self.assertEqual(memory.run(self.parse("status"))["interval_hours"], 1)
            with patch("richi.sanitizer_schedule.set_enabled", return_value={}) as schedule:
                saved = memory.run(self.parse("configure", "--interval-hours", "3"))
                self.assertFalse(saved["enabled"])
                self.assertEqual(saved["interval_hours"], 3)
                schedule.assert_not_called()
                memory.run(self.parse("configure", "--min-free-gb", "0", "--leftover-gb", "6", "--growth-gb", "0.5"))
                enabled = memory.run(self.parse("configure", "--enable", "--interval-hours", "5"))
                self.assertTrue(enabled["enabled"])
                self.assertEqual(enabled["interval_hours"], 5)
                memory.run(self.parse("configure", "--interval-hours", "8"))
                current = memory.run(self.parse("status"))
                self.assertTrue(current["enabled"])
                self.assertEqual(current["interval_hours"], 8)
                self.assertEqual(current["min_free_bytes"], 0)
                self.assertEqual(current["leftover_bytes"], 6_000_000_000)
                self.assertEqual(current["growth_bytes"], 500_000_000)
                disabled = memory.run(self.parse("configure", "--disable"))
                self.assertEqual(disabled["interval_hours"], 8)

    def test_interval_requires_whole_hours_within_scheduler_range(self):
        for value in ("0", "-1", "1.5", "nan", "596524"):
            with self.subTest(value=value), self.assertRaises(memory.UsageError):
                self.parse("configure", "--interval-hours", value)
        self.assertEqual(self.parse("configure", "--interval-hours", "596523").interval_hours, 596523)

    def test_discovery_and_notifications_are_separate_explicit_modes(self):
        self.assertEqual(self.parse("status").action, "status")
        self.assertIs(self.parse("check").notify, False)
        self.assertIs(self.parse("check").discover, False)
        notify = self.parse("check", "--notify")
        self.assertTrue(notify.notify)
        self.assertFalse(notify.discover)
        discover = self.parse("check", "--discover")
        self.assertFalse(discover.notify)
        self.assertTrue(discover.discover)
        with self.assertRaises(memory.UsageError):
            self.parse("check", "--notify", "--discover")

    def test_only_manual_discovery_refreshes_the_saved_report(self):
        with tempfile.TemporaryDirectory() as root:
            isolate_cli(self, root)
            memory.run(self.cli.parse_args(["init"]))
            report = {"checked_at": "2026-03-01T10:00:00+00:00",
                      "items": [{"path": root, "recommendation": "review"}],
                      "prompt": "Review the measured paths."}
            with patch("richi.sanitizer._disk_report", return_value=report) as scanner:
                for flags in [(), ("--notify",)]:
                    self.assertIsNone(memory.run(self.parse("check", *flags)).get("disk_scan"))
                scanner.assert_not_called()
                self.assertEqual(memory.run(self.parse("check", "--discover"))["disk_scan"], report)
                for command in [("status",), ("check",), ("check", "--notify")]:
                    self.assertEqual(memory.run(self.parse(*command))["disk_scan"], report)
                scanner.assert_called_once()

    def test_workspace_commands_save_and_retrieve_the_same_check(self):
        with tempfile.TemporaryDirectory() as root:
            isolate_cli(self, root)
            memory.run(self.cli.parse_args(["init"]))
            initial = memory.run(self.parse("status"))
            self.assertFalse(initial["enabled"])
            self.assertEqual(initial["min_free_bytes"], 20_000_000_000)
            self.assertIsNone(initial["last_check"])
            updated = memory.run(self.parse("configure", "--min-free-gb", "0"))
            self.assertEqual(updated["min_free_bytes"], 0)
            self.assertEqual(updated["leftover_bytes"], 5_000_000_000)
            measured = memory.run(self.parse("check", "--notify"))
            self.assertGreater(measured["last_check"]["total_bytes"], 0)
            self.assertEqual(measured["last_check"], memory.run(self.parse("status"))["last_check"])

    def test_invalid_thresholds_and_conflicting_flags_are_usage_errors(self):
        for value in ("-1", "nan", "Infinity", "99999999999", "abc"):
            with self.subTest(value=value), self.assertRaises(memory.UsageError):
                self.parse("configure", "--min-free-gb", value)
        with self.assertRaises(memory.UsageError):
            self.parse("configure", "--enable", "--disable")
        with self.assertRaisesRegex(memory.UsageError, "Choose"):
            memory.run(self.parse("configure"))

    def test_project_path_cannot_scope_a_workspace_monitor(self):
        args = self.cli.parse_args(["--project-path", ".", "sanitizer", "status"])
        with self.assertRaisesRegex(memory.UsageError, "whole workspace"):
            memory.run(args)
