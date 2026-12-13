"""Threshold transitions and delivery use local, disposable workspace data."""
import argparse
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi import cleanup, sanitizer, sanitizer_discovery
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

    def test_growth_compares_consecutive_five_hour_checks_and_allows_for_delay(self):
        def check(stamp, size):
            measured = dict(checked_at=stamp, partial=False, free_bytes=self.disk.free,
                            known_bytes=0, items=[], item_count=0)
            row = dict(path="/sample/run", directory_id=[1, 2], size_complete=True, bytes_allocated=size)
            return sanitizer._publish(self.settings, measured, True, None, [row])

        baseline = check("2026-03-01T10:00:00+00:00", 100)
        self.assertEqual(baseline["growth"]["window_seconds"], 7200)
        sanitizer.configure(self.settings, enabled=True, interval_hours=5)
        current = check("2026-03-01T15:02:00+00:00", 100 + sanitizer.GB)
        self.assertEqual(current["growth"]["window_seconds"], 6 * 3600)
        self.assertEqual(current["growth"]["compared"], 1)
        change, = current["growth"]["items"]
        self.assertEqual(change["elapsed_seconds"], 5 * 3600 + 120)
        self.assertEqual(change["delta_bytes"], sanitizer.GB)
        self.assertEqual(current["alert"]["reasons"], ["rapid_growth"])
        self.notify.assert_called_once()
        expired = check("2026-03-01T21:02:01+00:00", 100 + 2 * sanitizer.GB)
        self.assertEqual(expired["growth"]["compared"], 0)
        self.assertIsNone(expired["alert"])
        sanitizer.configure(self.settings, interval_hours=1)
        hourly = check("2026-03-02T02:02:01+00:00", 100 + 3 * sanitizer.GB)
        self.assertEqual(hourly["growth"]["window_seconds"], 7200)
        self.assertIsNone(hourly["alert"])

    def test_invalid_intervals_do_not_change_either_workspace(self):
        other = SimpleNamespace(workspace="other", database=self.root / "other.sqlite")
        other.database.touch()
        saved = sanitizer.configure(self.settings, interval_hours=5)
        for value in (True, False, 0, -1, 1.5, "1", 10 ** 10):
            with self.subTest(value=value), self.assertRaises(MemoryError):
                sanitizer.configure(self.settings, enabled=True, interval_hours=value)
        self.assertEqual(sanitizer.status(self.settings), saved)
        self.assertEqual(sanitizer.status(other)["interval_hours"], 1)
        self.schedule.assert_not_called()
        sanitizer._save(self.settings, dict(saved, interval_hours=False))
        with self.assertRaisesRegex(MemoryError, "interval_hours"):
            sanitizer.status(self.settings)

    def test_registered_directory_supersedes_stale_manual_discovery_measurements(self):
        sanitizer.configure(self.settings, growth_bytes=100)
        path = str(self.root / "agent-cache")
        def publish(minute, size, registered):
            stamp = "2026-03-01T10:{:02}:00+00:00".format(minute)
            row = dict(path=path, directory_id=[1, 2], size_complete=True, bytes_allocated=size)
            measured = dict(checked_at=stamp, partial=False, free_bytes=self.disk.free,
                            known_bytes=0, items=[], item_count=0)
            manual = None if registered else dict(checked_at=stamp, partial=False, items=[row])
            return sanitizer._publish(self.settings, measured, False, manual, [row] if registered else [])

        self.assertIsNone(publish(0, 0, False)["alert"])
        self.assertEqual(publish(10, 1000, False)["alert"]["reasons"], ["rapid_growth"])
        latest = publish(20, 0, True)
        self.assertEqual(latest["growth"]["items"], [])
        self.assertIsNone(latest["alert"])
        current, = publish(30, 200, True)["growth"]["items"]
        self.assertEqual((current["after_bytes"], current["checked_at"]), (200, "2026-03-01T10:30:00+00:00"))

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

    def test_agent_scan_preserves_growth_from_a_shared_cache_outside_its_scope(self):
        home = self.root / "home"
        cache = home / ".cache/go-build"
        cache.mkdir(parents=True)
        original = sanitizer_discovery.discover

        def discovery(**options):
            return original(roots=(home,), home=home, mounts={"/": True}, environ={}, **options)

        self.enter(patch.object(sanitizer_discovery, "discover", side_effect=discovery))
        sanitizer.configure(self.settings, min_free_bytes=0, leftover_bytes=0, growth_bytes=4096)
        self.assertFalse(sanitizer.check(self.settings, discover=True)["growth"]["items"])
        self.assertFalse(sanitizer.check(self.settings, discover=True, agent_only=True)["disk_scan"]["items"])
        data = cache / "output"
        data.write_bytes(os.urandom(16384))
        grown = sanitizer.check(self.settings, discover=True)
        change, = grown["growth"]["items"]
        self.assertEqual(change["path"], str(cache))
        self.assertGreaterEqual(change["delta_bytes"], 4096)
        narrow = sanitizer.check(self.settings, discover=True, agent_only=True)
        self.assertEqual(narrow["alert"]["id"], grown["alert"]["id"])
        data.unlink()
        self.assertIsNone(sanitizer.check(self.settings, discover=True)["alert"])

    def test_known_bytes_count_one_inode_across_experiment_roots(self):
        run = cleanup.run(self.settings, argparse.Namespace(action="start"))
        scratch = Path(run["scratch_dir"])
        first = scratch / "first"
        first.write_bytes(os.urandom(16384))
        size = first.stat().st_blocks * 512
        os.link(first, scratch / "second")
        os.link(first, self.root / "outside")
        sanitizer.configure(self.settings, min_free_bytes=0, leftover_bytes=size + 1)
        result = sanitizer.check(self.settings)
        self.assertEqual(result["last_check"]["known_bytes"], size)
        self.assertIsNone(result["alert"])
        (scratch / "independent").write_bytes(first.read_bytes())
        result = sanitizer.check(self.settings)
        self.assertEqual(result["last_check"]["known_bytes"], size + (scratch / "independent").stat().st_blocks * 512)
        self.assertEqual(result["alert"]["reasons"], ["large_leftovers"])

    def test_partial_inventory_keeps_the_same_leftover_episode_until_a_complete_check(self):
        run = cleanup.run(self.settings, argparse.Namespace(action="start"))
        data = Path(run["scratch_dir"]) / "results"
        data.write_bytes(os.urandom(16384))
        sanitizer.configure(self.settings, enabled=True, min_free_bytes=0, leftover_bytes=4096)
        initial = sanitizer.check(self.settings, notify=True)["alert"]
        with patch.object(cleanup, "workspace_inventory", side_effect=PermissionError("temporarily unavailable")):
            for _ in range(2):
                result = sanitizer.check(self.settings, notify=True)
                self.assertTrue(result["last_check"]["partial"])
                self.assertEqual(result["last_check"]["known_bytes"], 0)
                self.assertEqual(result["alert"]["id"], initial["id"])
                self.assertEqual(result["alert"]["confirmed_leftover_bytes"], data.stat().st_blocks * 512)
        self.assertEqual(sanitizer.check(self.settings, notify=True)["alert"]["id"], initial["id"])
        self.notify.assert_called_once()
        data.unlink()
        self.assertIsNone(sanitizer.check(self.settings, notify=True)["alert"])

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

    def test_explicit_machine_scan_survives_regular_checks_and_configuration(self):
        cache = {"path": "/sample/.cache/Codex/Cache", "kind": "cache", "bytes_allocated": 4096,
                 "counted_bytes": 4096, "size_complete": True, "recommendation": "candidate", "reason": "cache"}
        found = {"items": [cache], "partial": False, "errors": [], "roots": ["/sample"]}
        self.assertIsNone(sanitizer.status(self.settings)["disk_scan"])
        with patch("richi.sanitizer_discovery.discover", return_value=found) as discover:
            sanitizer.check(self.settings, notify=True)
            discover.assert_not_called()
            scan = sanitizer.check(self.settings, discover=True)["disk_scan"]
            self.assertEqual(scan["candidate_bytes"], 4096)
            self.assertEqual(scan["bytes_allocated"], 4096)
            self.assertEqual(scan["item_count"], 1)
            self.assertTrue(scan["prompt"])
            self.assertEqual(scan, sanitizer.configure(self.settings, leftover_bytes=1)["disk_scan"])
            self.assertEqual(scan, sanitizer.check(self.settings, notify=True)["disk_scan"])
            discover.assert_called_once_with(registered_paths=set(), hardlinks={}, agent_only=False, progress=None)
            self.notify.assert_not_called()

    def test_discovery_receives_registered_paths_beyond_preview_and_protects_active_checkout(self):
        self.settings.dev = True
        self.settings.development_source = self.root / "current"
        rows = [dict(experiment="run", path=str(self.root / str(i)), kind="temp", status="review",
                     reason="", bytes_allocated=i + 1) for i in range(102)]
        def row(path, size, counted, complete=True):
            return {"path": str(path), "kind": "worktree", "bytes_allocated": size, "counted_bytes": counted,
                    "size_complete": complete, "recommendation": "candidate", "reason": "example"}
        items = [row(self.root / "current", 20, 20), row(self.root / "old", 30, 30),
                 row(self.root / "old/inside", 10, 0), row(self.root / "uncertain", 5, 5, False)]
        with patch.object(cleanup, "workspace_inventory", return_value=(rows, [])), \
                patch("richi.sanitizer_discovery.discover",
                      return_value=dict(items=items, partial=True, roots=[], errors=["unavailable"])) as scan:
            state = sanitizer.check(self.settings, discover=True)
        self.assertEqual(state["last_check"]["items_omitted"], 2)
        scan.assert_called_once_with(registered_paths={r["path"] for r in rows}, hardlinks={}, agent_only=False, progress=None)
        manual = state["disk_scan"]
        self.assertTrue(manual["partial"])
        self.assertEqual((manual["item_count"], manual["bytes_allocated"], manual["candidate_bytes"]), (4, 55, 30))
        recommendations = {Path(r["path"]).name: r["recommendation"] for r in manual["items"]}
        self.assertEqual(recommendations, dict(old="candidate", inside="candidate", current="keep", uncertain="review"))

    def test_candidate_bytes_require_last_link_and_skip_overlapping_directories(self):
        roots = ["/example/a", "/example/b", "/example/b/subdir"]
        rows = [dict(path=root, bytes_allocated=4096) for root in roots]
        links = {root: {(1, 23): (4096, 2, 1)} for root in roots}
        self.assertEqual(sanitizer._allocated(rows, links), 4096)
        self.assertEqual(sanitizer._allocated(rows[1:], links), 0)
