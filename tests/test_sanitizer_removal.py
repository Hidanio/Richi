"""A saved finding only authorizes the exact directory the user confirmed."""
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi import sanitizer
from richi.errors import MemoryError


class RemovalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name).resolve()
        self.settings = SimpleNamespace(workspace="sample", database=home / "workspace.db")
        self.settings.database.touch()
        self.cache = home / ".codex/cache"
        self.cache.mkdir(parents=True)
        self.file = self.cache / "data.bin"
        self.file.write_bytes(b"synthetic cache")
        self.age()
        for context in (patch.dict(os.environ, {"HOME": str(home)}),
                        patch("richi.sanitizer_discovery._mounts", return_value={Path("/"): True}),
                        patch("richi.sanitizer_tasks._working_directories", return_value=[])):
            context.start()
            self.addCleanup(context.stop)
        self.record()

    def age(self):
        old = time.time() - 9 * 86400
        for path in (self.file, self.cache):
            os.utime(path, (old, old))

    def record(self, **overrides):
        info = self.cache.stat()
        row = dict(path=str(self.cache), kind="cache", agent="Codex", directory_id=[info.st_dev, info.st_ino],
                   recommendation="candidate", size_complete=True)
        row.update(overrides)
        sanitizer._save(self.settings, {"disk_scan": {"checked_at": "one", "items": [row]}})

    def remove(self, fingerprint=None):
        return sanitizer.removal(self.settings, str(self.cache), "one", fingerprint)

    def test_cancel_change_confirm_and_reload(self):
        first = self.remove()
        self.assertEqual(self.file.read_bytes(), b"synthetic cache")
        self.file.write_bytes(b"new")
        with self.assertRaises(MemoryError):
            self.remove(first["fingerprint"])
        self.age()
        with self.assertRaises(MemoryError):
            self.remove(first["fingerprint"])
        self.assertEqual(self.file.read_bytes(), b"new")
        self.remove(self.remove()["fingerprint"])
        self.assertFalse(self.cache.exists())
        scan = sanitizer.status(self.settings)["disk_scan"]
        self.assertEqual(scan["removed_paths"], [str(self.cache)])
        self.assertTrue(scan["items"][0]["removed"])
        self.assertFalse(scan["items"][0]["can_delete"])
        self.cache.mkdir()
        with self.assertRaises(MemoryError):
            self.remove(first["fingerprint"])
        self.assertTrue(self.cache.is_dir())

    def test_report_membership_identity_verdict_and_active_process_are_required(self):
        for changes in ({"recommendation": "review"}, {"agent": "Other"}, {"directory_id": [0, 0]},
                        {"path": str(self.file)}, {"size_complete": False}):
            self.record(**changes)
            with self.assertRaises(MemoryError):
                self.remove()
        self.record()
        with self.assertRaises(MemoryError):
            sanitizer.removal(self.settings, str(self.cache), "other")
        with patch("richi.sanitizer_tasks._working_directories", return_value=[(self.cache, {})]):
            with self.assertRaises(MemoryError):
                self.remove()
        self.assertTrue(self.file.exists())

    def test_clean_worktree_keeps_its_branch_and_respects_new_experiment_claim(self):
        import subprocess
        from richi import cleanup_claims

        home = self.cache.parent.parent
        source = home / "source"
        source.mkdir()
        target = home / ".codex/worktrees/preview"
        def git(*args):
            return subprocess.check_output(["git", "-C", str(source), *map(str, args)], stderr=subprocess.PIPE)
        git("init", "-q")
        git("-c", "user.name=Sample", "-c", "user.email=sample@example.invalid",
            "commit", "--allow-empty", "-qm", "seed")
        git("worktree", "add", "-qb", "preview", target)
        admin = Path(git("-C", target, "rev-parse", "--absolute-git-dir").decode().strip())
        old = time.time() - 9 * 86400
        for path in (target / ".git", target, admin / "HEAD"):
            os.utime(path, (old, old))
        info = target.stat()
        stamp = datetime.fromtimestamp(old, timezone.utc).isoformat()

        def record_worktree(verdict, modified):
            self.record(kind="worktree", path=str(target), directory_id=[info.st_dev, info.st_ino],
                        recommendation=verdict, last_modified=modified)

        for verdict, modified in (("keep", stamp), ("review", datetime.now(timezone.utc).isoformat())):
            record_worktree(verdict, modified)
            self.assertFalse(sanitizer.status(self.settings)["disk_scan"]["items"][0].get("can_delete"))
        record_worktree("review", stamp)
        self.assertTrue(sanitizer.status(self.settings)["disk_scan"]["items"][0]["can_delete"])
        output = target / "untracked.txt"
        output.write_text("unpublished")
        with self.assertRaises(MemoryError):
            sanitizer.removal(self.settings, str(target), "one")
        self.assertTrue(output.exists())
        output.unlink()
        os.utime(target, (old, old))
        proposal = sanitizer.removal(self.settings, str(target), "one")
        self.assertIsNone(cleanup_claims.register(target, "a" * 32))
        with self.assertRaises(MemoryError):
            sanitizer.removal(self.settings, str(target), "one", proposal["fingerprint"])
        self.assertTrue(target.is_dir())
        (admin / ("richi-cleanup-claim-" + "a" * 32)).unlink()
        sanitizer.removal(self.settings, str(target), "one", proposal["fingerprint"])
        self.assertFalse(target.exists())
        self.assertEqual(git("rev-parse", "preview"), git("rev-parse", "HEAD"))
