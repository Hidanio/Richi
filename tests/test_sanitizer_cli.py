import tempfile
import unittest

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
        args = self.parse("configure", "--disable", "--min-free-gb", "1.000000001")
        self.assertIs(args.enabled, False)
        self.assertEqual(args.min_free_bytes, 1_000_000_001)
        self.assertIsNone(args.leftover_bytes)
        args = self.parse("configure", "--enable", "--leftover-gb", "0.0000000001")
        self.assertIs(args.enabled, True)
        self.assertEqual(args.leftover_bytes, 1)

    def test_notifications_require_a_flag(self):
        self.assertEqual(self.parse("status").action, "status")
        self.assertIs(self.parse("check").notify, False)
        self.assertIs(self.parse("check", "--notify").notify, True)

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
