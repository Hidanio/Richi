"""Local discovery uses only disposable homes and Git registrations in these fixtures."""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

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

    def test_agent_scope_excludes_shared_caches_and_sibling_git_registrations(self):
        cache = self.home / ".codex/cache"
        shared = self.home / ".cache/uv"
        cache.mkdir(parents=True)
        shared.mkdir(parents=True)
        checkout = self.home / ".codex/worktrees/task/project"
        source = self.linked(checkout)
        sibling = self.home / "ordinary-work"
        self.git(source, "worktree", "add", "-qb", "ordinary", sibling)
        focused = self.scan(agent_only=True)
        paths = {Path(row["path"]) for row in focused["items"]}
        self.assertIn(cache, paths)
        self.assertIn(checkout, paths)
        self.assertTrue(paths.isdisjoint([shared, sibling]))
        self.assertNotIn(str(self.base), focused["roots"])
        self.assertTrue({str(shared), str(sibling)}.issubset({row["path"] for row in self.scan()["items"]}))

    def test_progress_uses_discovery_counts_and_measured_paths(self):
        for name in (".codex/cache", ".claude/cache"):
            (self.home / name).mkdir(parents=True)
        snapshots = []
        result = self.scan(progress=lambda phase, **counts: snapshots.append((phase, counts)))
        phases = [phase for phase, _ in snapshots]
        self.assertIn("priority", phases)
        self.assertIn("local", phases)
        sizes = [counts for phase, counts in snapshots if phase == "measure"]
        self.assertEqual([row["done"] for row in sizes], list(range(len(result["items"]) + 1)))
        self.assertEqual(sizes[-1]["total"], len(result["items"]))
        self.assertEqual(sizes[-1]["directories"], result["directories_checked"])

    def test_temporary_clones_expose_work_without_treating_a_cached_upstream_as_a_backup(self):
        source = self.home / "service"
        source.mkdir()
        self.git(source, "init", "-q")
        author = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid")
        self.git(source, *author, "commit", "--allow-empty", "-qm", "Published")
        temp = self.base / "scratch"
        temp.mkdir()
        repo = temp / "trial"
        self.git(temp, "clone", "-q", source, repo)

        def result():
            scan = self.scan(environ={"TMPDIR": str(temp)})
            self.assertNotIn(str(source), [row["path"] for row in scan["items"]])
            return next(row for row in scan["items"] if row["path"] == str(repo))

        clean = result()
        self.assertEqual((clean["kind"], clean["recommendation"]), ("temporary_repo", "review"))
        (repo / "report.md").write_text("unfinished")
        self.assertEqual(result()["recommendation"], "keep")
        # A slow size pass must not hide an already detectable local change.
        with patch.object(discovery, "_temporary_repository", wraps=discovery._temporary_repository) as inspect:
            def partial_measure(*args):
                self.assertTrue(inspect.called)
                return 0, 0, 0, False

            with patch.object(discovery, "_measure", side_effect=partial_measure):
                partial = result()
        self.assertFalse(partial["size_complete"])
        self.assertEqual(partial["recommendation"], "keep")
        self.git(repo, "add", "report.md")
        self.assertIn("файлы", result()["reason"])
        self.git(repo, *author, "stash", "push", "-qm", "local report")
        self.assertIn("stash", result()["reason"])
        self.git(repo, "stash", "pop", "-q")
        self.git(repo, *author, "commit", "-qam", "Local work")
        self.assertIn("коммиты", result()["reason"])

    def test_recent_linked_checkout_with_untracked_work_is_protected(self):
        checkout = self.home / "scratch" / "linked"
        self.linked(checkout)
        (checkout / "result.md").write_text("pending")
        scan = discovery.discover(home=self.home, roots=[self.home], environ={}, mounts={Path("/"): True})
        row = next(item for item in scan["items"] if item["path"] == str(checkout))
        self.assertEqual((row["kind"], row["recommendation"]), ("worktree", "keep"))

    def test_home_and_root_are_not_temporary_repositories(self):
        source = self.home / "service"
        source.mkdir()
        self.git(source, "init", "-q")
        for configured in ("/", str(self.home)):
            self.assertNotIn(str(source), [r["path"] for r in self.scan(environ={"TMPDIR": configured})["items"]])
        temp = self.home / "tmp"
        temp.mkdir()
        repo = temp / "project"
        self.git(temp, "clone", "-q", source, repo)
        rows = self.scan(environ={"TMPDIR": str(temp)})["items"]
        self.assertEqual([(r["path"], r["kind"]) for r in rows], [(str(repo), "temporary_repo")])

    def test_duplicate_files_are_compared_in_temp_trees_and_snapshots_only(self):
        temp = self.base / "scratch"
        temp.mkdir()
        a = temp / "first.json"
        a.write_bytes(b"a" * 2048)
        b = temp / "snapshot" / "renamed.bin"
        b.parent.mkdir()
        b.write_bytes(a.read_bytes())
        os.link(a, temp / "hardlink")
        (temp / "different").write_bytes(b"x" * 2048)
        (temp / "symlink").symlink_to(a)
        (self.home / "private").write_bytes(a.read_bytes())
        with patch.object(discovery.sanitizer_duplicates, "MIN_BYTES", 1024):
            report = self.scan(environ={"TMPDIR": str(temp)})["duplicate_files"]
            limited = {"TMPDIR": str(temp)}
            with patch.object(discovery.sanitizer_duplicates, "MAX_READ_BYTES", 2048):
                self.assertTrue(self.scan(environ=limited)["duplicate_files"]["partial"])
        self.assertFalse(report["partial"])
        group, = report["groups"]
        self.assertEqual((group["file_bytes"], group["copies"]), (2048, 2))
        self.assertIn(str(b), group["paths"])
        self.assertTrue(any(path in group["paths"] for path in (str(a), str(temp / "hardlink"))))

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
