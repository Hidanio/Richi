"""Removal claims disposable filesystem fixtures and leaves later experiment output intact."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from richi import cleanup_inspect, cleanup_temp
from richi.errors import MemoryError


class IsolatedCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.scratch = self.root / "private scratch"
        self.scratch.mkdir(mode=0o700)
        info = self.scratch.stat()
        self.identity = [info.st_dev, info.st_ino]

    def proposal(self, path):
        item = cleanup_inspect.inspect_path(path, "temp")
        self.assertEqual(item["status"], "ready", item)
        return item

    def test_removes_approved_files_hardlinks_and_links_without_following_them(self):
        item = self.scratch / "data"
        item.mkdir()
        (item / "child").mkdir()
        (item / "child" / "data").write_text("approved")
        os.link(item / "child" / "data", item / "alias")
        outside = self.root / "outside"
        outside.write_text("keep")
        (item / "link").symlink_to(outside)
        os.link(outside, item / "hardlink to outside")
        cleanup_temp.remove_temp(self.scratch, self.identity, self.proposal(item))
        self.assertEqual(outside.read_text(), "keep")
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_does_not_remove_later_generation_at_original_name(self):
        item = self.scratch / "result"
        item.write_text("approved first result")
        proposal = self.proposal(item)
        inspect = cleanup_inspect.approved_temp_manifest

        def next_generation(*args):
            item.write_text("next generation")
            return inspect(*args)

        with patch.object(cleanup_inspect, "approved_temp_manifest", side_effect=next_generation):
            cleanup_temp.remove_temp(self.scratch, self.identity, proposal)
        self.assertEqual(item.read_text(), "next generation")
        self.assertEqual(list(self.scratch.iterdir()), [item])

    def test_replaced_item_held_for_review_at_reported_location(self):
        item = self.scratch / "result"
        item.write_text("approved")
        proposal = self.proposal(item)
        item.rename(self.root / "previous")
        item.write_text("different file")
        with self.assertRaises(MemoryError) as stopped:
            cleanup_temp.remove_temp(self.scratch, self.identity, proposal)
        hold, = self.scratch.iterdir()
        self.assertTrue(hold.name.startswith(cleanup_temp.HOLD_PREFIX))
        self.assertIn(str(hold), str(stopped.exception))
        self.assertEqual((hold / "item").read_text(), "different file")
        self.assertEqual((self.root / "previous").read_text(), "approved")

    def test_later_addition_to_open_directory_is_preserved(self):
        item = self.scratch / "working"
        item.mkdir()
        (item / "approved").write_text("results")
        proposal = self.proposal(item)
        inspect = cleanup_inspect.approved_temp_manifest

        def more_results(hold_fd, name, before, fingerprint):
            manifest = inspect(hold_fd, name, before, fingerprint)
            fd = os.open(name + "/new result", os.O_CREAT | os.O_WRONLY, mode=0o600, dir_fd=hold_fd)
            with os.fdopen(fd, "w") as new:
                new.write("later data")
            return manifest

        with patch.object(cleanup_inspect, "approved_temp_manifest", side_effect=more_results):
            with self.assertRaises(MemoryError):
                cleanup_temp.remove_temp(self.scratch, self.identity, proposal)
        hold, = self.scratch.iterdir()
        self.assertEqual((hold / "item" / "new result").read_text(), "later data")

    def test_preserves_an_updated_file_on_partial_cleanup(self):
        item = self.scratch / "logs"
        item.mkdir()
        (item / "a").write_text("first log")
        (item / "b").write_text("second log")
        proposal = self.proposal(item)
        inspect = cleanup_inspect.approved_temp_manifest

        def append_after_inventory(fd, name, before, fingerprint):
            manifest = inspect(fd, name, before, fingerprint)
            handle = os.open(name + "/b", os.O_WRONLY | os.O_APPEND, dir_fd=fd)
            with os.fdopen(handle, "a") as log:
                log.write(" plus later entry")
            return manifest

        with patch.object(cleanup_inspect, "approved_temp_manifest", side_effect=append_after_inventory):
            with self.assertRaises(MemoryError) as stopped:
                cleanup_temp.remove_temp(self.scratch, self.identity, proposal)
        hold, = self.scratch.iterdir()
        self.assertIn(str(hold / "item"), str(stopped.exception))
        self.assertFalse((hold / "item" / "a").exists())
        self.assertEqual((hold / "item" / "b").read_text(), "second log plus later entry")

    def test_refuses_foreign_scratch_or_recovery_item(self):
        item = self.scratch / "result"
        item.write_text("approved")
        proposal = self.proposal(item)
        with self.assertRaises(MemoryError):
            cleanup_temp.remove_temp(self.scratch, [0, 0], proposal)
        self.assertEqual(item.read_text(), "approved")
        hold = self.scratch / (cleanup_temp.HOLD_PREFIX + "previous")
        hold.mkdir(mode=0o700)
        with self.assertRaises(MemoryError):
            cleanup_temp.remove_temp(self.scratch, self.identity, self.proposal(hold))
        self.assertTrue(hold.is_dir())
