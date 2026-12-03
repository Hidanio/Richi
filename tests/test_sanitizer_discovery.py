"""Local discovery uses only disposable homes and Git registrations in these fixtures."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

from richi import sanitizer_discovery as discovery


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.home = self.base / "Users" / "test-user"
        self.home.mkdir(parents=True)

    def scan(self, roots=None, **options):
        return discovery.discover(home=self.home, roots=roots or [self.base],
                                  now=time.time() + discovery.DAY * 14, mounts={Path("/"): True},
                                  timeout=12, **options)

    def git(self, directory, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        subprocess.run(["git", "-C", str(directory), *map(str, args)], check=True,
                       env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def linked(self, checkout):
        source = self.home / "source"
        source.mkdir()
        self.git(source, "init", "-q")
        self.git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-qm", "Fixture")
        checkout.parent.mkdir(parents=True, exist_ok=True)
        self.git(source, "worktree", "add", "-qb", "trial", checkout)
        return source

    def test_registered_linked_checkout_found_via_main_git_index_at_unusual_path(self):
        checkout = self.home / "unusual" / "deep" / "crosscat-example" / "repo"
        source = self.linked(checkout)
        rows = {r["path"]: r for r in self.scan(roots=[source])["items"]}
        self.assertNotIn(str(source), rows)
        item = rows[str(checkout)]
        self.assertEqual(item["kind"], "worktree")
        self.assertEqual(item["recommendation"], "candidate", item)
        self.assertIsNone(item["agent"])
        self.assertEqual(item["branch"], "trial")
        self.assertTrue(item["size_complete"])
        self.assertGreater(item["bytes_allocated"], 0)
        (checkout / "new result").write_text("unfinished")
        item = self.scan(roots=[source])["items"][0]
        self.assertEqual(item["recommendation"], "keep")

    def test_known_paths_ignore_arbitrary_cache_and_preserve_shared_build_cache_for_review(self):
        cache = self.home / ".codex/cache"
        shared = self.home / "Library/Caches/go-build"
        arbitrary = self.base / "my-project" / "Cache"
        staging = self.home / "Library/Caches/com.openai.codex"
        for path in (cache, shared, arbitrary, staging):
            path.mkdir(parents=True)
        (cache / "data").write_bytes(b"cache" * 10_000)
        os.link(cache / "data", shared / "same-file")
        links = {}
        rows = {r["path"]: r for r in self.scan(hardlinks=links)["items"]}
        info = (cache / "data").stat()
        inode = (info.st_dev, info.st_ino)
        self.assertEqual(info.st_nlink, 2)
        self.assertEqual(links[str(cache)][inode], (info.st_blocks * 512, info.st_nlink, 1))
        self.assertNotIn(str(shared), links)
        self.assertNotIn(str(arbitrary), rows)
        self.assertEqual(rows[str(cache)]["recommendation"], "candidate")
        self.assertEqual(rows[str(shared)]["recommendation"], "review")
        self.assertIn("обновление", rows[str(staging)]["reason"])
        self.assertLess(sum(r["counted_bytes"] for r in rows.values()), sum(r["bytes_allocated"] for r in rows.values()))

    def test_nested_cache_has_separate_size_without_counting_same_worktree_twice(self):
        checkout = self.home / ".codex/worktrees/1234/sample"
        self.linked(checkout)
        cache = checkout / ".pytest_cache"
        cache.mkdir()
        (cache / "cached").write_bytes(b"k" * 32000)
        rows = {r["path"]: r for r in self.scan()["items"]}
        self.assertEqual(rows[str(cache)]["included_in"], str(checkout))
        self.assertEqual(rows[str(cache)]["counted_bytes"], 0)
        self.assertGreater(rows[str(cache)]["bytes_allocated"], 0)
        skipped = self.scan(registered_paths=[checkout])["items"]
        self.assertFalse(any(Path(r["path"]) in (checkout, cache) for r in skipped))

    def test_ignores_foreign_homes_symlinked_paths_and_nonlocal_mounts(self):
        forbidden = self.base / "Users/other" / "linked"
        self.linked(forbidden)
        (self.home / ".codex").mkdir()
        (self.home / ".codex/cache").symlink_to(forbidden, target_is_directory=True)
        rows = self.scan()["items"]
        self.assertEqual(rows, [])
        mounts = {Path("/"): True, Path("/mnt/team-network"): False, Path("/company-data"): True}
        scope = discovery._Scope(self.home, mounts, None, ())
        self.assertFalse(scope.permits(Path("/mnt/team-network/team/repo")))
        self.assertIn(Path("/company-data"), discovery._volume_roots(mounts, scope))
        self.assertNotIn(Path("/mnt/team-network"), discovery._volume_roots(mounts, scope))

    def test_wide_pass_finds_deep_nested_worktree_without_visiting_its_source_repo(self):
        project = self.home / "other-project"
        project.mkdir()
        self.git(project, "init", "-q")
        checkout = project.joinpath(*("nested%d" % i for i in range(9)), "arbitrary-checkout")
        self.linked(checkout)
        rows = self.scan(roots=[project])["items"]
        self.assertIn(str(checkout), [r["path"] for r in rows])

    def test_stale_agent_workspace_and_relocated_profiles_are_reported(self):
        broken = self.home / ".codex/worktrees/1234/old"
        broken.mkdir(parents=True)
        (broken / ".git").write_text("gitdir: /no-longer-present/repo/.git/worktrees/old\n")
        codex = self.home / "alternate codex"
        xdg = self.home / "alternate cache"
        for path in (codex / "cache", xdg / "go-build"):
            path.mkdir(parents=True)
        env = {"CODEX_HOME": str(codex), "XDG_CACHE_HOME": str(xdg)}
        rows = {r["path"]: r for r in self.scan(environ=env)["items"]}
        self.assertEqual(rows[str(broken)]["kind"], "workspace")
        self.assertEqual(rows[str(broken)]["recommendation"], "review")
        self.assertEqual(rows[str(codex / "cache")]["agent"], "Codex")
        self.assertIsNone(rows[str(xdg / "go-build")]["agent"])

    def test_time_limit_marks_partial_rows_without_negative_sizes(self):
        cache = self.home / ".claude/cache"
        cache.mkdir(parents=True)
        report = discovery.discover(home=self.home, roots=[self.base], timeout=0, mounts={Path("/"): True})
        self.assertTrue(report["partial"])
        self.assertFalse(report["items"][0]["size_complete"])
        self.assertEqual(report["items"][0]["bytes_allocated"], 0)
        self.assertEqual(report["items"][0]["counted_bytes"], 0)

    def test_projectless_chat_work_is_reviewed_and_deliverables_are_excluded(self):
        chat = self.home / "Documents/Codex/2026-09-10/fixture-chat"
        work = chat / "work"
        cached_deliverable = chat / "outputs/.pytest_cache"
        work.mkdir(parents=True)
        cached_deliverable.mkdir(parents=True)
        (work / "measurements.json").write_bytes(b"result" * 8000)
        rows = {r["path"]: r for r in self.scan()["items"]}
        self.assertEqual(rows[str(work)]["kind"], "workspace")
        self.assertEqual(rows[str(work)]["recommendation"], "review")
        self.assertGreater(rows[str(work)]["bytes_allocated"], 0)
        self.assertTrue(all(not Path(key).is_relative_to(chat / "outputs") for key in rows))
