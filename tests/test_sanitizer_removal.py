"""A saved finding only authorizes the exact directory the user confirmed."""
from datetime import datetime, timezone
import errno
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
                        patch("richi.sanitizer_trash._trash_command", side_effect=lambda path: ["fixture-trash", str(path)]),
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
        database = self.settings.database.stat()
        sanitizer._save(self.settings, dict(
            enabled=False, min_free_bytes=0, leftover_bytes=0, alert=None, last_check=None,
            growth_history={"store": [database.st_dev, database.st_ino]},
            disk_scan={"checked_at": "one", "items": [row]}))

    def rescan(self):
        scan = {"items": [], "checked_at": datetime.now(timezone.utc).isoformat()}
        with patch.object(sanitizer, "_disk_report", return_value=scan):
            return sanitizer.check(self.settings, discover=True)

    def remove(self, fingerprint=None):
        return sanitizer.removal(self.settings, str(self.cache), "one", fingerprint)

    def test_full_disk_before_removal_keeps_files_and_report(self):
        agreed = self.remove()
        with patch.object(sanitizer, "_save", side_effect=OSError(errno.ENOSPC, "disk full")):
            with self.assertRaises(OSError):
                self.remove(agreed["fingerprint"])
        self.assertEqual(self.file.read_bytes(), b"synthetic cache")
        scan = sanitizer.status(self.settings)["disk_scan"]
        self.assertNotIn("removed_paths", scan)
        self.assertNotIn("pending_removals", scan)

    def test_full_disk_after_removal_blocks_replay_and_reports_the_success(self):
        agreed = self.remove()
        save = sanitizer._save

        def reserve_only(settings, state):
            if "pending_removals" in state["disk_scan"]:
                return save(settings, state)
            raise OSError(errno.ENOSPC, "disk full")

        with patch.object(sanitizer, "_save", side_effect=reserve_only):
            result = self.remove(agreed["fingerprint"])
        self.assertFalse(self.cache.exists())
        self.assertIn("сохранить результат", result["removal_warning"])
        self.assertEqual(result["disk_scan"]["removed_paths"], [str(self.cache)])
        saved = sanitizer.status(self.settings)["disk_scan"]
        self.assertEqual(saved["pending_removals"], {str(self.cache): "delete"})
        self.assertNotIn("removed_paths", saved)
        self.cache.mkdir()
        self.file.write_bytes(b"new contents")
        for path in (self.cache, self.cache.parent, self.file):
            with self.assertRaisesRegex(MemoryError, "предыдущего действия"):
                sanitizer.removal(self.settings, str(path), "one", agreed["fingerprint"])
        self.assertEqual(self.file.read_bytes(), b"new contents")

    def reviewed_worktree(self):
        from richi import git_evidence

        primary = self.settings.database.parent / "main"
        primary.mkdir()
        git_evidence._git(primary, ["init", "-q"])
        git_evidence._git(primary, ["-c", "user.name=Sample", "-c", "user.email=sample@example.invalid",
                                    "commit", "--allow-empty", "-qm", "seed"])
        target = self.settings.database.parent / "linked"
        git_evidence._git(primary, ["worktree", "add", "--detach", str(target)])
        admin = git_evidence.git_path(target, "--absolute-git-dir")
        info = target.stat()
        self.record(path=str(target), kind="worktree", recommendation="review", directory_id=[info.st_dev, info.st_ino])
        return target, admin

    def test_trash_records_only_completed_moves_and_returns_restore_guidance(self):
        target, admin = self.reviewed_worktree()
        output = target / "result.md"
        output.write_bytes(b"synthetic result")
        destination = self.settings.database.parent / "fixture-trash"

        def move(command):
            self.assertEqual(command[-1], str(target))
            self.assertTrue((admin / "locked").exists())
            saved = sanitizer.status(self.settings)["disk_scan"]
            self.assertEqual(saved["pending_removals"], {str(target): "trash"})
            target.rename(destination)

        with patch("richi.sanitizer_trash._system_trash", side_effect=move) as mover:
            with patch.object(sanitizer, "_save", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    sanitizer.removal(self.settings, str(target), "one", trash=True)
            mover.assert_not_called()
            self.assertTrue(output.is_file())
            self.assertFalse((admin / "locked").exists())
            result = sanitizer.removal(self.settings, str(target), "one", trash=True)
            mover.assert_called_once()
            with self.assertRaises(MemoryError):
                sanitizer.removal(self.settings, str(target), "one", trash=True)
        self.assertFalse(target.exists())
        self.assertEqual((destination / output.name).read_bytes(), b"synthetic result")
        hint = result["restore_hint"]
        self.assertIn("worktree unlock", hint)
        saved = sanitizer.status(self.settings)["disk_scan"]
        self.assertEqual(saved["trashed_paths"], [str(target)])
        self.assertEqual(saved["trash_restore_hints"], {str(target): hint})
        self.assertEqual(saved["items"][0]["restore_hint"], hint)
        self.assertNotIn("removed_paths", saved)
        self.assertNotIn("pending_removals", saved)
        recovery = [{"path": str(target), "restore_hint": hint}]
        self.assertIn((admin / "locked").read_text().strip(), hint)
        self.assertEqual(self.rescan()["worktree_recovery"], recovery)
        self.assertEqual(sanitizer.status(self.settings)["worktree_recovery"], recovery)
        self.assertTrue((admin / "locked").exists())

    def test_linked_trash_recovery_survives_failed_final_write_then_rescan(self):
        target, admin = self.reviewed_worktree()
        destination = self.settings.database.parent / "temporary-trash"
        def reserve_only(settings, state):
            if not state["disk_scan"].get("pending_removals"):
                raise OSError(errno.ENOSPC, "disk full")
            return save(settings, state)

        save = sanitizer._save
        with patch.object(sanitizer, "_save", side_effect=reserve_only), \
                patch("richi.sanitizer_trash._system_trash", side_effect=lambda command: target.rename(destination)):
            result = sanitizer.removal(self.settings, str(target), "one", trash=True)
        self.assertIn("removal_warning", result)
        self.assertEqual(sanitizer.status(self.settings)["disk_scan"]["pending_removals"], {str(target): "trash"})
        recovery, = self.rescan()["worktree_recovery"]
        self.assertEqual(recovery["path"], str(target))
        self.assertIn((admin / "locked").read_text().strip(), recovery["restore_hint"])
        self.assertTrue(destination.is_dir())

    def test_old_trash_hints_follow_the_same_database_across_scans(self):
        import json
        state = json.loads(sanitizer._path(self.settings).read_text())
        hint = "synthetic restore command"
        path = "/saved/worktree"
        state["disk_scan"]["trash_restore_hints"] = {path: hint}
        sanitizer._save(self.settings, state)
        result = self.rescan()
        self.assertEqual(result["worktree_recovery"], [{"path": path, "restore_hint": hint}])
        self.assertNotIn("trash_restore_hints", result["disk_scan"])
        other = self.settings.database.with_name("replacement.sqlite")
        other.touch()
        other.replace(self.settings.database)
        self.assertEqual(sanitizer.status(self.settings)["worktree_recovery"], [])

    def test_refused_trash_preflight_can_retry_the_same_report(self):
        self.record(recommendation="review")
        destination = self.settings.database.parent / "fixture-trash"
        def send(command):
            self.assertEqual(command[-1], str(self.cache))
            self.cache.rename(destination)

        with patch("richi.sanitizer_trash._system_trash", side_effect=send) as native:
            for processes in (None, [(self.cache, {"pid": 123})]):
                with self.subTest(processes=processes), patch("richi.sanitizer_tasks._working_directories",
                                                             return_value=processes):
                    with self.assertRaisesRegex(MemoryError, "процесс"):
                        sanitizer.removal(self.settings, str(self.cache), "one", trash=True)
                    self.assertNotIn("pending_removals", sanitizer.status(self.settings)["disk_scan"])
            marker = self.cache / ".git"
            marker.mkdir()
            with self.assertRaisesRegex(MemoryError, "Git"):
                sanitizer.removal(self.settings, str(self.cache), "one", trash=True)
            self.assertNotIn("pending_removals", sanitizer.status(self.settings)["disk_scan"])
            marker.rmdir()
            native.assert_not_called()
            result = sanitizer.removal(self.settings, str(self.cache), "one", trash=True)
            native.assert_called_once()
        self.assertEqual(result["disk_scan"]["trashed_paths"], [str(self.cache)])
        self.assertEqual((destination / self.file.name).read_bytes(), b"synthetic cache")

    def test_interrupted_trash_move_leaves_the_result_unconfirmed(self):
        self.record(recommendation="review")
        destination = self.settings.database.parent / "fixture-trash"
        def interrupted(command):
            self.cache.rename(destination)
            raise OSError("no acknowledgement")

        with patch("richi.sanitizer_trash._system_trash", side_effect=interrupted) as native:
            with self.assertRaisesRegex(MemoryError, "no acknowledgement"):
                sanitizer.removal(self.settings, str(self.cache), "one", trash=True)
            self.cache.mkdir()
            self.file.write_bytes(b"replacement")
            with self.assertRaisesRegex(MemoryError, "предыдущего действия"):
                sanitizer.removal(self.settings, str(self.cache), "one", trash=True)
            native.assert_called_once()
        self.assertEqual(self.file.read_bytes(), b"replacement")
        self.assertEqual((destination / self.file.name).read_bytes(), b"synthetic cache")
        saved = sanitizer.status(self.settings)["disk_scan"]
        self.assertEqual(saved["pending_removals"], {str(self.cache): "trash"})
        self.assertNotIn("trashed_paths", saved)
        self.assertNotIn("removed_paths", saved)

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

    def test_registration_of_a_cache_child_after_preview_protects_the_directory(self):
        from richi import cleanup

        agreed = self.remove()
        with patch("tempfile.gettempdir", return_value=str(self.settings.database.parent)):
            experiment = cleanup.run(self.settings, SimpleNamespace(action="start"))["experiment"]
        cleanup.run(self.settings, SimpleNamespace(action="track", experiment=experiment,
                                                   path=str(self.file), kind="temp"))
        with self.assertRaisesRegex(MemoryError, "эксперимент"):
            self.remove(agreed["fingerprint"])
        self.assertTrue(self.file.is_file())

    def test_registration_lock_covers_consumption(self):
        from richi import cleanup, cleanup_temp, private_files

        agreed = self.remove()
        consume_files = cleanup_temp._consume
        def verify_lock(*args):
            with self.assertRaises(TimeoutError):
                with private_files.locked(cleanup._registry(self.settings) / "changes", timeout=0):
                    self.fail("A registration could commit during removal")
            return consume_files(*args)
        with patch("richi.cleanup_temp._consume", side_effect=verify_lock) as consume:
            self.remove(agreed["fingerprint"])
        consume.assert_called_once()

    def test_scratch_items_follow_their_experiment_across_workspaces(self):
        from richi import cleanup

        with patch("tempfile.gettempdir", return_value=str(self.settings.database.parent)):
            scratch = Path(cleanup.run(self.settings, SimpleNamespace(action="start"))["scratch_dir"])
        other = SimpleNamespace(workspace="another", database=self.settings.database.with_name("another.db"))
        other.database.touch()
        with self.assertRaisesRegex(MemoryError, "эксперимент"):
            with cleanup.outside_experiments(other, scratch / "checkout"):
                self.fail("The selected checkout is part of an experiment")

    def test_unavailable_process_inventory_leaves_approved_directory_for_review(self):
        agreed = self.remove()
        with patch("richi.sanitizer_tasks._working_directories", return_value=None):
            with self.assertRaisesRegex(MemoryError, "папки процессов"):
                self.remove(agreed["fingerprint"])
        self.assertTrue(self.file.is_file())

    def test_linux_process_inventory_distinguishes_exited_pids_and_unavailable_cwd(self):
        from richi import sanitizer_tasks

        root = self.settings.database.parent / "proc"
        root.mkdir()
        self.assertIsNone(sanitizer_tasks._proc_working_directories(root))
        (root / str(os.getpid())).mkdir()
        process = root / str(os.getpid() + 1)
        process.mkdir()
        uid = os.getuid()
        (process / "status").write_text(f"Name:\tjob\nState:\tS (sleeping)\nUid:\t{uid} {uid} {uid} {uid}\n")
        (process / "cwd").symlink_to(self.cache)
        (root / str(os.getpid() + 2)).mkdir()  # PID exited before its status was read.
        self.assertEqual(sanitizer_tasks._proc_working_directories(root),
                         [(self.cache, {"pid": int(process.name), "name": "job"})])
        (process / "cwd").unlink()
        self.assertIsNone(sanitizer_tasks._proc_working_directories(root))
        with patch("richi.sanitizer_tasks._proc_status", side_effect=PermissionError()):
            self.assertIsNone(sanitizer_tasks._proc_working_directories(root))
        (process / "status").write_text(f"Name:\tjob\nState:\tZ (zombie)\nUid:\t{uid} {uid} {uid} {uid}\n")
        self.assertEqual(sanitizer_tasks._proc_working_directories(root), [])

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
        self.assertTrue(sanitizer.status(self.settings)["disk_scan"]["items"][0]["can_trash"])
        with self.assertRaises(MemoryError):
            sanitizer.removal(self.settings, str(target), "one")
        record_worktree("candidate", stamp)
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
