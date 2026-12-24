"""Cleanup inventory uses only temporary files and synthetic repositories."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import mock_open, patch

from richi.cleanup_inspect import inspect_path


class CleanupInspectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def git(self, cwd, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.check_output(["git", "-C", str(cwd), *args], env=env, text=True).strip()

    def repository(self):
        repo = self.root / "source repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.name", "Fixture")
        self.git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / ".gitignore").write_text("*.log\n")
        (repo / "data").write_text("committed\n")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-qm", "Fixture")
        return repo

    def worktree(self):
        repo = self.repository()
        checkout = self.root / "linked checkout"
        self.git(repo, "worktree", "add", "-qb", "experiment", str(checkout))
        return repo, checkout

    def test_inventory_is_stable_and_counts_a_hardlink_once(self):
        directory = self.root / "scratch"
        directory.mkdir()
        data = directory / "one"
        data.write_bytes(b"a" * 8000)
        os.link(data, directory / "two")
        outside = self.root / "external"
        outside.write_bytes(b"b" * 30000)
        child_link = directory / "link"
        child_link.symlink_to(outside)
        before = inspect_path(directory, "temp")
        self.assertEqual(before["status"], "ready", before)
        self.assertEqual(before["bytes_allocated"],
                         sum(p.lstat().st_blocks * 512 for p in (directory, data, child_link)))
        self.assertEqual(inspect_path(directory, "temp"), before)
        original = data.stat()
        data.write_bytes(b"c" * 8000)
        # tmpfs can give both writes the same ctime. Make the metadata
        # change observable even after restoring the original mtime.
        for _ in range(100):
            os.utime(data, ns=(original.st_atime_ns, original.st_mtime_ns))
            if data.stat().st_ctime_ns != original.st_ctime_ns:
                break
            time.sleep(0.01)
        self.assertNotEqual(data.stat().st_ctime_ns, original.st_ctime_ns)
        self.assertNotEqual(inspect_path(directory, "temp")["fingerprint"], before["fingerprint"])
        before = inspect_path(directory, "temp")["fingerprint"]
        data.rename(directory / "three")
        self.assertNotEqual(inspect_path(directory, "temp")["fingerprint"], before)

    def test_empty_missing_special_and_root_symlink(self):
        self.assertEqual(inspect_path(self.root / "absent", "temp")["status"], "missing")
        link = self.root / "broken"
        link.symlink_to(self.root / "absent")
        self.assertEqual(inspect_path(link, "temp")["status"], "review")
        self.assertEqual(inspect_path("/", "temp")["status"], "review")
        data = self.root / "file"
        data.write_text("temp")
        self.assertEqual(inspect_path(data, "temp")["status"], "ready")
        os.mkfifo(self.root / "fifo")
        self.assertEqual(inspect_path(self.root, "temp")["status"], "review")

    def test_bind_mount_within_candidate_requires_review(self):
        directory = self.root / "spaces accepted"
        directory.mkdir()
        mount = os.fsencode(directory / "mounted").replace(b" ", b"\\040")
        record = b"22 1 0:7 / " + mount + b" rw - tmpfs tmpfs rw\n"
        with patch("richi.cleanup_inspect.sys.platform", "linux"), patch("builtins.open", mock_open(read_data=record)):
            self.assertIn("mount", inspect_path(directory, "temp")["reason"])

    def test_error_during_scan_cannot_become_ready_or_missing(self):
        with patch("richi.cleanup_inspect.os.listdir", side_effect=PermissionError("unreadable")):
            row = inspect_path(self.root, "temp")
        self.assertEqual(row["status"], "review")
        self.assertIsNone(row["fingerprint"])
        self.assertFalse(row["size_complete"])

    def test_inventory_honors_shared_deadline(self):
        row = inspect_path(self.root, "temp", deadline=0)
        self.assertEqual(row["status"], "review")
        self.assertIn("time limit", row["reason"])
        self.assertFalse(row["size_complete"])

    def test_experiment_files_in_a_checkout_have_a_size_and_require_review(self):
        experiment = self.repository() / "experiments" / "sample"
        experiment.mkdir(parents=True)
        data = experiment / "run.log"
        data.write_bytes(b"sample" * 10_000)
        row = inspect_path(experiment, "temp")
        self.assertEqual(row["status"], "review")
        self.assertTrue(row["size_complete"])
        self.assertEqual(row["bytes_allocated"], (experiment.stat().st_blocks + data.stat().st_blocks) * 512)
        self.assertIsNone(row["fingerprint"])

    def test_repo_root_descendant_git_metadata_and_nested_repo(self):
        repo = self.repository()
        for candidate in (repo, repo / "data", repo / ".git" / "HEAD", self.root):
            with self.subTest(candidate=candidate):
                self.assertEqual(inspect_path(candidate, "temp")["status"], "review")
        self.assertEqual(inspect_path(repo, "worktree")["status"], "review")
        bare = self.root / "storage"
        self.git(self.root, "init", "--bare", "-q", str(bare))
        self.assertEqual(inspect_path(bare, "temp")["status"], "review")
        self.assertEqual(inspect_path(bare / "config", "temp")["status"], "review")

    def test_clean_worktree_then_untracked_ignored_changed_and_locked(self):
        repo, checkout = self.worktree()
        row = inspect_path(checkout, "worktree")
        self.assertEqual(row["status"], "ready", row)
        self.assertEqual(row["branch"], "experiment")
        self.assertEqual(row["head"], self.git(repo, "rev-parse", "experiment"))
        self.assertEqual(row["common_dir"], str(repo / ".git"))
        self.assertEqual(inspect_path(checkout, "temp")["status"], "review")
        for name in ("notes", "ignored.log"):
            added = checkout / name
            added.write_text("pending")
            self.assertEqual(inspect_path(checkout, "worktree")["status"], "review")
            added.unlink()
        (checkout / "data").write_text("changed")
        self.assertEqual(inspect_path(checkout, "worktree")["status"], "review")
        self.git(checkout, "restore", "data")
        self.git(repo, "worktree", "lock", str(checkout))
        self.assertIn("locked", inspect_path(checkout, "worktree")["reason"])

    def test_detached_head_requires_a_retaining_ref(self):
        repo, checkout = self.worktree()
        self.git(checkout, "checkout", "--detach", "-q")
        row = inspect_path(checkout, "worktree")
        self.assertEqual(row["status"], "ready", row)
        self.assertIsNone(row["branch"])
        self.git(checkout, "commit", "--allow-empty", "-qm", "Unreferenced")
        self.assertIn("Detached HEAD", inspect_path(checkout, "worktree")["reason"])

    def test_hidden_index_flags_and_pending_operations(self):
        _, checkout = self.worktree()
        self.git(checkout, "update-index", "--assume-unchanged", "data")
        (checkout / "data").write_text("hidden change\n")
        self.assertIn("index", inspect_path(checkout, "worktree")["reason"])
        self.git(checkout, "update-index", "--no-assume-unchanged", "data")
        self.git(checkout, "restore", "data")
        admin = Path(self.git(checkout, "rev-parse", "--absolute-git-dir"))
        (admin / "MERGE_HEAD").write_text(self.git(checkout, "rev-parse", "HEAD") + "\n")
        self.assertIn("unfinished", inspect_path(checkout, "worktree")["reason"])

    def test_unfinished_notes_and_private_worktree_refs_require_review(self):
        _, checkout = self.worktree()
        admin = Path(self.git(checkout, "rev-parse", "--absolute-git-dir"))
        for name in ("NOTES_MERGE_WORKTREE", "NOTES_MERGE_PARTIAL", "NOTES_MERGE_REF",
                     "refs/rewritten", "refs/bisect"):
            with self.subTest(name=name):
                private = admin / name
                private.parent.mkdir(exist_ok=True)
                private.write_text("manual resolution")
                self.assertIn("unfinished", inspect_path(checkout, "worktree")["reason"])
                self.assertEqual(private.read_text(), "manual resolution")
                private.unlink()

    def test_previous_detached_commit_must_survive_worktree_reflog_removal(self):
        repo, checkout = self.worktree()
        self.git(checkout, "checkout", "--detach", "-q")
        self.git(checkout, "commit", "--allow-empty", "-qm", "Old trial")
        old_trial = self.git(checkout, "rev-parse", "HEAD")
        self.git(checkout, "checkout", "-q", "experiment")
        row = inspect_path(checkout, "worktree")
        self.assertEqual(row["status"], "review")
        self.assertIn("reflog", row["reason"])
        self.git(repo, "tag", "keep-old-trial", old_trial)
        self.assertEqual(inspect_path(checkout, "worktree")["status"], "ready")

    def test_oversized_worktree_reflog_requires_review(self):
        _, checkout = self.worktree()
        admin = Path(self.git(checkout, "rev-parse", "--absolute-git-dir"))
        with (admin / "logs" / "HEAD").open("ab") as stream:
            stream.write(b"\n" * 513)
        row = inspect_path(checkout, "worktree")
        self.assertEqual(row["status"], "review")
        self.assertIn("too large", row["reason"])

    def test_git_status_filters_are_not_executed(self):
        repo, checkout = self.worktree()
        self.git(repo, "config", "filter.example.clean", "false")
        self.assertIn("filter", inspect_path(checkout, "worktree")["reason"])
