"""External worktrees shared by experiments have one local point of coordination."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from cli_environment import isolate_cli
from richi import cleanup, cleanup_claims as claims
from richi.errors import MemoryError


FIRST = 'a' * 32
SECOND = 'b' * 32


class WorktreeClaimTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        isolate_cli(self, self.root)
        self.primary = self.root / 'primary'
        self.primary.mkdir()
        self.linked = self.root / 'Linked checkout'
        self.git('init', '-q')
        self.git('-c', 'user.name=Tests', '-c', 'user.email=tests@example.invalid',
                 'commit', '-q', '--allow-empty', '-m', 'base')
        self.git('worktree', 'add', '-q', '--detach', self.linked)
        self.admin = Path((self.linked / '.git').read_text().strip().removeprefix('gitdir: '))

    def git(self, *args):
        subprocess.run(['git', '-C', self.primary, *args], check=True, capture_output=True, timeout=15)

    def test_primary_and_unregistered_checkouts_are_preserved(self):
        self.assertTrue(claims.ownership(self.linked, FIRST))
        self.assertTrue(claims.register(self.primary, FIRST))
        self.assertTrue(claims.register(self.primary / '.git', FIRST))
        clone = self.root / 'copied checkout'
        shutil.copytree(self.linked, clone)
        self.assertTrue(claims.register(clone, FIRST))
        with self.assertRaises(MemoryError), claims.exclusive(clone, FIRST):
            self.fail('Unregistered copy entered exclusive removal')
        self.assertFalse(any((self.primary / '.git').rglob('richi-cleanup-claim-*')))

    def test_single_owner_can_remove_under_lock(self):
        self.assertIsNone(claims.register(self.linked, FIRST))
        self.assertIsNone(claims.register(self.linked, FIRST))
        self.assertIsNone(claims.ownership(self.linked, FIRST))
        with claims.exclusive(self.linked, FIRST):
            self.git('worktree', 'remove', self.linked)
        self.assertFalse(self.linked.exists())
        self.assertFalse(self.admin.exists())
        self.assertTrue((self.primary / '.git' / 'HEAD').exists())

    def move_into_scratch(self):
        scratch = self.root / ('richi-experiment-' + SECOND)
        scratch.mkdir(mode=0o700)
        target = scratch / 'trial'
        receipt = dict(experiment=SECOND, scratch_dir=str(scratch), scratch_identity=cleanup._identity(scratch),
                       tracked={})
        self.git('worktree', 'move', self.linked, target)
        return receipt, target

    def test_scratch_worktree_checks_claims_in_its_git_registration(self):
        self.assertIsNone(claims.register(self.linked, FIRST))
        receipt, target = self.move_into_scratch()
        row, = cleanup._report(None, receipt)['items']
        self.assertEqual(row['status'], 'review')
        self.assertIn('закреплена', row['reason'])
        with patch.object(cleanup.cleanup_worktree, 'remove_worktree') as remove:
            with self.assertRaisesRegex(MemoryError, 'закреплена'):
                cleanup._remove_one(receipt, row)
            remove.assert_not_called()
        self.assertTrue(target.is_dir())

    def test_unclaimed_scratch_worktree_holds_the_git_lock_during_removal(self):
        receipt, target = self.move_into_scratch()
        row, = cleanup._report(None, receipt)['items']
        self.assertEqual(row['status'], 'ready', row)

        def verify_lock(_item):
            with self.assertRaises(BlockingIOError), claims.unclaimed(target, write=False):
                self.fail('Scratch removal does not hold the worktree registration lock')

        with patch.object(cleanup.cleanup_worktree, 'remove_worktree', side_effect=verify_lock) as remove:
            cleanup._remove_one(receipt, row)
            remove.assert_called_once_with(row)
        self.assertIsNone(claims.ownership(target))

    def test_parallel_claims_through_aliases_both_need_review(self):
        alias_parent = self.root / 'alias'
        alias_parent.symlink_to(self.root, target_is_directory=True)
        alias = alias_parent / self.linked.name
        if (alias_parent / self.linked.name.swapcase()).exists():
            alias = alias_parent / self.linked.name.swapcase()
        barrier = threading.Barrier(2)

        def claim(path, experiment):
            barrier.wait(timeout=5)
            return claims.register(path, experiment)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim, path, owner) for path, owner in
                       [(self.linked, FIRST), (alias, SECOND)]]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(results.count(None), 1, results)
        for path, owner in [(self.linked, FIRST), (alias, SECOND)]:
            self.assertTrue(claims.ownership(path, owner))
            with self.assertRaises(MemoryError), claims.exclusive(path, owner):
                self.fail('Shared checkout entered exclusive removal')
        for marker in self.admin.glob('richi-cleanup-claim-*'):
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.linked.exists())

    def test_replaced_checkout_cannot_revalidate_old_claim(self):
        self.assertIsNone(claims.register(self.linked, FIRST))
        original = self.root / 'original'
        self.linked.rename(original)
        shutil.copytree(original, self.linked)
        self.assertTrue(claims.register(self.linked, FIRST))
        self.assertTrue(claims.ownership(self.linked, FIRST))
        with self.assertRaises(MemoryError), claims.exclusive(self.linked, FIRST):
            self.fail('Substituted checkout entered exclusive removal')
        self.assertTrue(original.is_dir())
        self.assertTrue(self.linked.is_dir())

    def test_damaged_backlink_or_symlink_marker_requires_review(self):
        self.assertIsNone(claims.register(self.linked, FIRST))
        marker, = self.admin.glob('richi-cleanup-claim-*')
        target = self.root / 'other file'
        target.write_bytes(marker.read_bytes())
        marker.unlink()
        marker.symlink_to(target)
        self.assertTrue(claims.ownership(self.linked, FIRST))
        self.assertTrue(claims.register(self.linked, FIRST))
        (self.admin / 'gitdir').write_text(os.fspath(self.primary / '.git') + '\n')
        self.assertTrue(claims.register(self.linked, SECOND))
        self.assertEqual(len(list(self.admin.glob('richi-cleanup-claim-*'))), 1)

    def test_registration_racing_removal_never_claims_replacement(self):
        self.assertIsNone(claims.register(self.linked, FIRST))
        attempted = threading.Event()
        real_lock = fcntl.flock

        def observed_lock(fd, operation):
            if operation == fcntl.LOCK_EX:
                attempted.set()
            return real_lock(fd, operation)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with claims.exclusive(self.linked, FIRST):
                self.assertTrue(claims.ownership(self.linked, FIRST))
                with patch.object(fcntl, 'flock', side_effect=observed_lock):
                    waiting = pool.submit(claims.register, self.linked, SECOND)
                    self.assertTrue(attempted.wait(5))
                    self.assertFalse(waiting.done())
                    self.git('worktree', 'remove', self.linked)
                    self.git('worktree', 'add', '-q', '--detach', self.linked)
            self.assertTrue(waiting.result(timeout=10))
        self.assertTrue(claims.ownership(self.linked, SECOND))
        self.assertFalse(any(self.admin.glob('richi-cleanup-claim-*')))
