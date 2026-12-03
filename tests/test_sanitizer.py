"""Threshold transitions and delivery use local, disposable workspace data."""
import argparse
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi import cleanup, sanitizer
from richi.errors import MemoryError


class SanitizerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.settings = SimpleNamespace(workspace="sample", database=self.root / "sample.sqlite")
        self.settings.database.touch()
        self.disk = SimpleNamespace(free=30 * sanitizer.GB, total=100 * sanitizer.GB)
        self.enter(patch.object(sanitizer.shutil, "disk_usage", return_value=self.disk))
        self.schedule = self.enter(patch.object(sanitizer.sanitizer_schedule, "set_enabled", return_value={"enabled": True}))
        self.notify = self.enter(patch.object(sanitizer.sanitizer_schedule, "notify",
                                              return_value={"status": "submitted", "backend": "test"}))
        self.enter(patch.object(cleanup.tempfile, "gettempdir", return_value=str(self.root)))

    def enter(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def test_idle_status_and_manual_scan_do_not_notify(self):
        state = sanitizer.status(self.settings)
        self.assertFalse(state["enabled"])
        self.assertIsNone(state["last_check"])
        self.assertIsNone(sanitizer.check(self.settings, notify=True)["alert"])
        self.disk.free = 1024
        state = sanitizer.check(self.settings, notify=True)
        self.assertEqual(state["alert"]["delivery"], "pending")
        self.assertIn("согласие", state["alert"]["prompt"])
        self.assertEqual(state, sanitizer.status(self.settings))
        self.notify.assert_not_called()

    def test_one_notification_per_episode_and_retry_on_delivery_failure(self):
        sanitizer.configure(self.settings, enabled=True)
        self.disk.free = 1024
        self.notify.side_effect = MemoryError("no desktop")
        alert = sanitizer.check(self.settings, notify=True)["alert"]
        self.assertEqual(alert["delivery"], "failed")
        self.assertEqual(alert["delivery_error"], "no desktop")
        self.notify.side_effect = None
        retry = sanitizer.check(self.settings, notify=True)["alert"]
        self.assertEqual(retry["id"], alert["id"])
        self.assertEqual(retry["delivery"], "submitted")
        self.assertNotIn("delivery_error", retry)
        sanitizer.check(self.settings, notify=True)
        self.assertEqual(self.notify.call_count, 2)
        self.disk.free = 20 * sanitizer.GB
        self.assertIsNone(sanitizer.check(self.settings)["alert"])
        self.disk.free -= 1
        self.assertNotEqual(sanitizer.check(self.settings, notify=True)["alert"]["id"], alert["id"])

    def test_leftovers_charge_one_path_even_with_two_receipts(self):
        ext = self.root / "file"
        ext.write_bytes(b"sample" * 10000)
        size = ext.stat().st_blocks * 512
        for _ in range(2):
            run = cleanup.run(self.settings, argparse.Namespace(action="start"))
            cleanup.run(self.settings, argparse.Namespace(action="track", experiment=run["experiment"],
                                                          path=str(ext), kind="temp"))
        sanitizer.configure(self.settings, min_free_bytes=0, leftover_bytes=size)
        state = sanitizer.check(self.settings)
        self.assertEqual(state["alert"]["reasons"], ["large_leftovers"])
        checked = state["last_check"]
        self.assertEqual((checked["item_count"], checked["known_bytes"]), (1, size))
        self.assertEqual(checked["items"][0]["status"], "review")
        self.assertTrue(ext.exists())
        sanitizer.configure(self.settings, leftover_bytes=0)
        self.assertIsNone(sanitizer.check(self.settings)["alert"])
        other = SimpleNamespace(workspace="other", database=self.root / "other.sqlite")
        other.database.touch()
        self.assertEqual(sanitizer.check(other)["last_check"]["item_count"], 0)

    def test_config_error_preserves_settings(self):
        saved = sanitizer.configure(self.settings, min_free_bytes=10)
        self.schedule.side_effect = MemoryError("cannot register")
        with self.assertRaises(MemoryError):
            sanitizer.configure(self.settings, enabled=True, leftover_bytes=12)
        self.assertEqual(saved, sanitizer.status(self.settings))
        for bad in (True, -1, 0.1, "1"):
            with self.assertRaises(MemoryError):
                sanitizer.configure(self.settings, leftover_bytes=bad)

    def test_denied_inventory_still_returns_disk_pressure(self):
        self.disk.free = 1024
        with patch.object(cleanup, "workspace_inventory", side_effect=PermissionError("unreadable registry")):
            state = sanitizer.check(self.settings)
        self.assertEqual(state["alert"]["reasons"], ["low_disk"])
        self.assertEqual(state["last_check"]["errors"], ["unreadable registry"])
        self.assertEqual(sanitizer.status(self.settings), state)

    def test_bad_receipt_does_not_hide_other_experiments(self):
        run = cleanup.run(self.settings, argparse.Namespace(action="start"))
        (Path(run["scratch_dir"]) / "results").write_bytes(b"result")
        (cleanup._registry(self.settings) / ("a" * 32 + ".json")).write_text("{")
        measured = sanitizer.check(self.settings)["last_check"]
        self.assertEqual(measured["item_count"], 1)
        self.assertEqual(len(measured["errors"]), 1)
