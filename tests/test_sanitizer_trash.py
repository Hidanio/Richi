"""Use synthetic repositories and an isolated stand-in for the OS trash."""
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from richi import git_evidence, sanitizer_trash as trash
from richi.errors import MemoryError


class TrashTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.target = self.root / "some 'work'"
        self.target.mkdir()
        self.trash_item = self.root / "synthetic-trash-item"
        self.parent = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.parent)
        fixture = patch("richi.sanitizer_discovery._mounts", return_value={Path("/"): True})
        self.mounts = fixture.start()
        self.addCleanup(fixture.stop)
        fixture = patch.object(trash, "_trash_command", side_effect=lambda path: ["fixture-trash", str(path)])
        fixture.start()
        self.addCleanup(fixture.stop)
        fixture = patch.object(trash, "_system_trash", side_effect=lambda command: Path(command[-1]).rename(self.trash_item))
        self.native = fixture.start()
        self.addCleanup(fixture.stop)

    def move(self, kind, identity=None):
        info = self.target.lstat()
        return trash.move(self.target, kind, self.parent, identity or [info.st_dev, info.st_ino])

    def repo(self, path):
        git_evidence._git(path, ["init", "-q"])
        git_evidence._git(path, ["-c", "user.name=Sample", "-c", "user.email=sample@example.invalid",
                                 "commit", "--allow-empty", "-qm", "seed"])

    def linked(self):
        primary = self.root / "main"
        primary.mkdir()
        self.repo(primary)
        git_evidence._git(primary, ["worktree", "add", "--detach", str(self.target)])
        return primary

    def test_workspace_contents_are_restorable(self):
        output = self.target / "report.txt"
        output.write_text("synthetic report")
        self.assertIsNone(self.move("workspace"))
        self.trash_item.rename(self.target)
        self.assertEqual(output.read_text(), "synthetic report")

    def test_mount_or_changed_identity_stops_before_native_action(self):
        with self.assertRaises(MemoryError):
            self.move("cache", [0, 0])
        self.mounts.return_value = {Path("/"): True, self.target / "drive": True}
        with self.assertRaises(MemoryError):
            self.move("cache")
        self.native.assert_not_called()

    def test_nested_repository_and_experiment_need_separate_review(self):
        nested = self.target / "nested"
        nested.mkdir()
        marker = nested / ".git"
        marker.mkdir()
        with self.assertRaises(MemoryError):
            self.move("workspace")
        marker.rmdir()
        (nested / ("richi-experiment-" + "7"*32)).mkdir()
        with self.assertRaises(MemoryError):
            self.move("workspace")
        self.native.assert_not_called()

    def test_primary_repository_with_another_worktree_stays_available(self):
        self.repo(self.target)
        other = self.root / "linked"
        git_evidence._git(self.target, ["worktree", "add", "--detach", str(other)])
        with self.assertRaisesRegex(MemoryError, "Другие рабочие копии"):
            self.move("temporary_repo")
        self.native.assert_not_called()
        self.assertTrue((other / ".git").exists())

    def test_self_contained_repository_can_be_restored(self):
        self.repo(self.target)
        before = git_evidence._git(self.target, ["rev-parse", "HEAD"])[0]
        self.assertIsNone(self.move("temporary_repo"))
        self.trash_item.rename(self.target)
        self.assertEqual(git_evidence._git(self.target, ["rev-parse", "HEAD"])[0], before)

    def test_linked_copy_keeps_its_registration_until_restored(self):
        primary = self.linked()
        report = self.target / "draft.txt"
        report.write_text("synthetic unsaved file")
        admin = git_evidence.git_path(self.target, "--absolute-git-dir")
        guidance = self.move("worktree")
        self.assertTrue((admin / "locked").exists())
        git_evidence._git(primary, ["worktree", "prune", "--expire=now"])
        self.assertTrue(admin.exists())
        self.trash_item.rename(self.target)
        command = shlex.split(guidance.split(", затем выполните ", 1)[1])
        self.assertEqual(command[-1], str(self.target))
        subprocess.run(command, cwd=self.root, check=True, capture_output=True)
        self.assertFalse((admin / "locked").exists())
        self.assertEqual(report.read_text(), "synthetic unsaved file")
        self.assertEqual(git_evidence.git_path(self.target, "--show-toplevel"), self.target)

    def test_failure_unlocks_original_and_existing_lock_is_respected(self):
        primary = self.linked()
        admin = git_evidence.git_path(self.target, "--absolute-git-dir")
        self.native.side_effect = MemoryError("нет корзины")
        with self.assertRaisesRegex(MemoryError, "нет корзины"):
            self.move("worktree")
        self.assertFalse((admin / "locked").exists())
        git_evidence._git(primary, ["worktree", "lock", "--reason", "busy", str(self.target)])
        self.native.reset_mock()
        with self.assertRaisesRegex(MemoryError, "заблокирована"):
            self.move("worktree")
        self.native.assert_not_called()
        self.assertEqual((admin / "locked").read_bytes().strip(), b"busy")

    def test_external_repository_administration_needs_review(self):
        admin = self.root / "separate"
        git_evidence._git(self.target, ["init", "-q", "--separate-git-dir", str(admin)])
        with self.assertRaisesRegex(MemoryError, "внешнюю"):
            self.move("temporary_repo")
        self.native.assert_not_called()


class TrashPlatformTests(unittest.TestCase):
    def test_native_commands_only_take_path_as_a_separate_argument(self):
        path = Path("/synthetic/one 'two'")
        for os_name in ("darwin", "linux"):
            with self.subTest(os=os_name), patch.object(trash.sys, "platform", os_name), \
                    patch.object(trash.os, "access", return_value=True), \
                    patch.object(trash.shutil, "which", return_value="/usr/bin/gio"), \
                    patch.object(trash.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                trash._system_trash(trash._trash_command(path))
                command = run.call_args.args[0]
                self.assertEqual(command[-1], str(path))
                if os_name == "linux":
                    self.assertEqual(command[:-1], ["/usr/bin/gio", "trash", "--"])
                else:
                    self.assertEqual(command[:-1], ["/usr/bin/trash", "-s"])

    def test_older_macos_uses_only_the_foundation_boolean_result(self):
        path = Path("/synthetic/older mac")
        with patch.object(trash.sys, "platform", "darwin"), patch.object(trash.os, "access", return_value=False), \
                patch.object(trash.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            trash._system_trash(trash._trash_command(path))
        command = run.call_args.args[0]
        self.assertEqual(command[:4], ["/usr/bin/osascript", "-l", "JavaScript", "-e"])
        self.assertIn("trashItemAtURLResultingItemURLError(url, null, null)", command[4])
        self.assertNotIn("Ref()", command[4])
        self.assertEqual(command[-1], str(path))

    def test_unavailable_or_failing_native_trash_never_falls_back_to_deletion(self):
        with patch.object(trash.sys, "platform", "linux"), patch.object(trash.shutil, "which", return_value=None), \
                patch.object(trash.subprocess, "run") as run:
            with self.assertRaisesRegex(MemoryError, "gio"):
                trash._system_trash(trash._trash_command(Path("/synthetic")))
            run.assert_not_called()
        with patch.object(trash.sys, "platform", "darwin"), patch.object(trash.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 1, stderr=b"unavailable")) as run:
            with self.assertRaisesRegex(MemoryError, "unavailable"):
                trash._system_trash(trash._trash_command(Path("/synthetic")))
            run.assert_called_once()
