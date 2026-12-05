"""Exercise Git's relocation and registration lifecycle only in disposable repositories."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from richi import cleanup_inspect, cleanup_temp, cleanup_worktree
from richi.errors import MemoryError


class WorktreeRemovalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / "source repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / ".gitignore").write_text("*.log\n")
        (self.repo / "file").write_text("committed")
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        self.path = self.root / "linked checkout"
        self.git("worktree", "add", "-qb", "trial", self.path)
        self.item = cleanup_inspect.inspect_path(self.path, "worktree")
        self.assertEqual(self.item["status"], "ready", self.item)

    def git(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(["git", "-C", str(self.repo), *args], env=env, text=True).strip()

    def test_final_git_operation_only_retires_the_missing_private_registration(self):
        common_git = cleanup_worktree.git_evidence._git
        retired = []

        def verify(cwd, args, **kwargs):
            if list(args)[:2] == ["worktree", "remove"]:
                retired.append(Path(args[-1]))
                self.assertFalse(retired[0].parent.exists())
                self.assertTrue(retired[0].parent.parent.name.startswith(cleanup_temp.HOLD_PREFIX))
                self.assertNotEqual(retired[0], self.path)
            return common_git(cwd, args, **kwargs)

        with patch.object(cleanup_worktree.git_evidence, "_git", side_effect=verify):
            cleanup_worktree.remove_worktree(self.item)
        self.assertEqual(len(retired), 1)
        self.assertFalse(self.path.exists())
        self.assertFalse(retired[0].parent.parent.exists())
        self.assertEqual(self.git("rev-parse", "refs/heads/trial"), self.item["head"])
        self.assertNotIn("refs/heads/trial", self.git("worktree", "list", "--porcelain"))

    def test_late_notes_merge_keeps_its_private_resolution(self):
        consume = cleanup_temp._consume
        resolution = Path(self.item["admin_dir"]) / "NOTES_MERGE_WORKTREE" / "note"

        def merge(fd, manifest):
            resolution.parent.mkdir()
            resolution.write_text("resolution in progress")
            return consume(fd, manifest)

        with patch.object(cleanup_temp, "_consume", side_effect=merge):
            with self.assertRaisesRegex(MemoryError, "unfinished"):
                cleanup_worktree.remove_worktree(self.item)
        self.assertEqual(resolution.read_text(), "resolution in progress")

    def test_a_writer_recreating_the_original_name_keeps_its_new_data(self):
        consume = cleanup_temp._consume

        def next_generation(fd, manifest):
            self.path.mkdir()
            (self.path / "new.log").write_text("from another run")
            return consume(fd, manifest)

        with patch.object(cleanup_temp, "_consume", side_effect=next_generation):
            cleanup_worktree.remove_worktree(self.item)
        self.assertEqual((self.path / "new.log").read_text(), "from another run")
        self.assertEqual(self.git("rev-parse", "trial"), self.item["head"])

    def test_ignored_output_added_during_consumption_survives_in_recovery(self):
        consume = cleanup_temp._consume
        location = []

        def writer(fd, manifest):
            checkout = next(self.root.glob(cleanup_temp.HOLD_PREFIX + "*/slot/item"))
            location.append(checkout)
            (checkout / "new.log").write_text("still in use")
            return consume(fd, manifest)

        with patch.object(cleanup_temp, "_consume", side_effect=writer):
            with self.assertRaises(MemoryError) as failure:
                cleanup_worktree.remove_worktree(self.item)
        self.assertIn(str(location[0].parent.parent), str(failure.exception))
        self.assertEqual((location[0] / "new.log").read_text(), "still in use")
        self.assertIn(str(location[0]), self.git("worktree", "list", "--porcelain"))
