"""Exercise the installed terminal commands and durable read receipts."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cli_environment import cli_environment


class NotificationCLITests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.env = cli_environment(self.root)
        self.database = self.root / "example.sqlite3"

    def cli(self, *args, data=None, code=0):
        result = subprocess.run(
            [sys.executable, "-I", "-m", "richi", "--db", str(self.database), *args],
            cwd=self.root, env=self.env, input=data, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stderr if code else result.stdout)

    def test_completed_check_is_shared_across_command_invocations(self):
        self.cli("init")
        entry = {"id": "fact:demo", "kind": "fact", "title": "Trial", "summary": "Trial result",
                 "knowledge_state": "confirmed", "sources": [{"reference": "trial.md"}],
                 "expected_updated_at": None}
        self.cli("entry", "put", "--json", "-", data=json.dumps(entry))
        checked = self.cli("notifications", "list", "--check-punisher")
        notice, = [item for item in checked["active"] if item["source"] == "punisher"]
        self.assertIsNone(notice["read_at"])
        self.cli("notifications", "read", notice["id"])
        checked_again = self.cli("notifications", "list", "--check-punisher")
        self.assertEqual(checked_again["unread_count"], 0)
        self.assertEqual(checked_again["active"][0]["id"], notice["id"])
        self.assertIsNotNone(checked_again["active"][0]["read_at"])
        self.assertEqual(self.cli("notifications", "read", "--all")["unread_count"], 0)
        self.assertEqual(self.cli("notifications", "list")["active"], checked_again["active"])

    def test_directory_growth_is_readable_then_moves_to_history_without_an_open_map(self):
        self.env["TMPDIR"] = str(self.root)
        self.cli("init")
        self.cli("sanitizer", "configure", "--growth-gb", "0.00006", "--min-free-gb", "0", "--leftover-gb", "0")
        scratch = Path(self.cli("cleanup", "start")["scratch_dir"])
        output = scratch / "results"
        output.mkdir()
        self.assertIsNone(self.cli("sanitizer", "check")["alert"])
        payload = output / "measurement.bin"
        payload.write_bytes(os.urandom(128 * 1024))
        check = self.cli("sanitizer", "check")
        item, = check["growth"]["items"]
        self.assertEqual(item["path"], str(output))
        self.assertGreaterEqual(item["delta_bytes"], 60_000)
        notice, = self.cli("notifications", "list")["active"]
        self.assertEqual(notice["kind"], "directory_growth")
        self.assertEqual(notice["details"]["growth"], [item])
        marked, = self.cli("notifications", "read", notice["id"])["active"]
        payload.unlink()
        self.assertIsNone(self.cli("sanitizer", "check")["alert"])
        closed = self.cli("notifications", "list")
        self.assertEqual(closed["active"], [])
        self.assertTrue(marked["read_at"])
        self.assertEqual((closed["history"][0]["id"], closed["history"][0]["read_at"]),
                         (notice["id"], marked["read_at"]))

    def test_cold_map_and_cli_explain_a_newer_workspace_schema(self):
        from contextlib import closing
        import sqlite3
        from richi import memory

        self.cli("init")
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("PRAGMA user_version = %d" % (memory.SCHEMA + 1))
        snapshot = self.cli("notifications", "list")
        self.assertEqual(snapshot["storage"]["state"], "update_required")
        error = self.cli("map", "serve", code=1)["error"]
        self.assertIn("Обновите Richi", error)
        self.assertIn(snapshot["storage"]["config_command"], error)
        self.assertIn("notifications list", error)
        self.assertNotIn("migrate", error)

    def test_read_requires_a_single_target(self):
        for arguments in ((), ("one", "--all")):
            with self.subTest(arguments=arguments):
                result = self.cli("notifications", "read", *arguments, code=1)
                self.assertEqual(result["code"], "usage_error")
        self.assertFalse(self.database.exists())
