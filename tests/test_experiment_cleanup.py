"""Exercise experiment cleanup through the installed CLI in disposable workspaces."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cli_environment import cli_environment


class ExperimentCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-cleanup-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        tempdir = self.root / "tmp"
        tempdir.mkdir()
        self.env = {key: value for key, value in cli_environment(self.root, TMPDIR=str(tempdir)).items()
                    if not key.startswith("GIT_")}
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        self.cli("init")

    def cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, "-I", "-m", "richi", *map(str, args)],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        if ok:
            return json.loads(result.stdout)

    def start(self):
        started = self.cli("cleanup", "start")
        return started["experiment"], Path(started["scratch_dir"])

    def report(self, experiment):
        report = self.cli("cleanup", "report", experiment)
        self.assertEqual(report["experiment"], experiment)
        return report["proposal"], {Path(row["path"]): row for row in report["items"]}

    def git(self, repo, *args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *map(str, args)],
            cwd=self.root, env=self.env, text=True, stderr=subprocess.PIPE, timeout=20,
        ).strip()

    def test_finish_reports_scratch_and_applies_only_the_selected_path(self):
        experiment, scratch = self.start()
        logs = scratch / "run logs"
        logs.mkdir()
        metric = logs / "metrics.txt"
        metric.write_bytes(b"sample\n" * 2048)
        first_draft = scratch / "first draft.txt"
        first_draft.write_text("draft")
        generated = scratch / "compiled output"
        generated.write_text("repeatable")
        deliverable = self.root / "final results.txt"
        deliverable.write_text("accepted result")
        external = self.root / "other experiment"
        external.mkdir()
        self.cli("cleanup", "track", experiment, external, "--kind", "temp")

        proposal, items = self.report(experiment)
        self.assertEqual(set(items), {logs, first_draft, generated, external})
        self.assertEqual(items[logs]["kind"], "temp")
        self.assertEqual(items[logs]["status"], "ready")
        self.assertGreater(items[logs]["bytes_allocated"], 0)
        self.assertEqual(items[external]["status"], "review")
        self.assertTrue(metric.is_file())
        self.cli("cleanup", "apply", experiment, "--proposal", proposal, "--path", external, ok=False)
        proposal, _ = self.report(experiment)
        self.cli("cleanup", "apply", experiment, "--proposal", proposal,
                 "--path", logs, "--path", generated)
        self.assertFalse(logs.exists())
        self.assertFalse(generated.exists())
        self.assertEqual(first_draft.read_text(), "draft")
        self.assertEqual(deliverable.read_text(), "accepted result")
        self.assertTrue(external.is_dir())

    def test_proposal_and_paths_are_both_required_and_scoped_to_workspace_and_run(self):
        experiment, scratch = self.start()
        other_experiment, other_scratch = self.start()
        selected = scratch / "selected.txt"
        other = other_scratch / "selected.txt"
        selected.write_text("one")
        other.write_text("two")
        proposal, _ = self.report(experiment)
        self.cli("workspace", "create", "second")
        self.cli("-w", "second", "init")
        self.cli("-w", "second", "cleanup", "report", experiment, ok=False)
        self.cli("-w", "second", "cleanup", "apply", experiment,
                 "--proposal", proposal, "--path", selected, ok=False)
        self.cli("cleanup", "apply", experiment, "--proposal", proposal, ok=False)
        self.cli("cleanup", "apply", experiment, "--path", selected, ok=False)
        self.cli("cleanup", "apply", other_experiment, "--proposal", proposal,
                 "--path", other, ok=False)
        self.cli("cleanup", "apply", experiment, "--proposal", proposal,
                 "--path", other, ok=False)
        self.assertEqual(selected.read_text(), "one")
        self.assertEqual(other.read_text(), "two")

    def test_database_selection_or_replacement_cannot_reuse_a_cleanup_proposal(self):
        experiment, scratch = self.start()
        selected = scratch / "sample"
        selected.write_text("original store")
        proposal, _ = self.report(experiment)
        alternate = self.root / "other.sqlite3"
        self.cli("--db", alternate, "init")
        self.cli("--db", alternate, "cleanup", "apply", experiment,
                 "--proposal", proposal, "--path", selected, ok=False)
        database = Path(self.cli("config", "show")["database"])
        original = self.root / "original.sqlite3"
        database.rename(original)
        database.write_bytes(original.read_bytes())
        self.cli("cleanup", "apply", experiment, "--proposal", proposal, "--path", selected, ok=False)
        self.assertEqual(selected.read_text(), "original store")

    def test_finish_preserves_the_original_task_file_review_and_workspace_identity(self):
        project = self.root / "project"
        project.mkdir()
        self.cli("project", "add", project, "--id", "sample")
        args = ("--project", "sample")
        task = self.cli("tracker", "add", "Inspect output", *args, "--outcome", "Review", "--request-id", "add")["task_id"]
        plan = self.cli("tracker", "plan", task, *args, "--request-id", "plan")
        claim = self.cli("tracker", "claim", task, *args, "--revision", plan["revision"], "--request-id", "claim")
        experiment, scratch = self.start()
        report = scratch / "report.md"
        report.write_text("Synthetic result")
        finish = ("tracker", "finish", task, *args, "--revision", claim["revision"], "--claim-id", claim["claim_id"],
                  "--request-id", "finish", "--result", "Review output", "--experiment", experiment)
        card = self.cli(*finish)["task_files"]
        self.assertEqual(card["items"][0]["outputs"], [str(report)])
        (scratch / "later.pdf").write_text("New file")
        self.assertEqual(self.cli(*finish)["task_files"], card)
        scratch.rename(scratch.with_name("retained-results"))
        scratch.mkdir(mode=0o700)
        replay = self.cli(*finish)
        self.assertEqual(replay["task_files"], card)
        self.assertNotIn("cleanup_report", replay)
        self.assertIn("replaced", replay["cleanup_report_error"])
        saved, = self.cli("sanitizer", "status")["task_files"]
        self.assertEqual((saved["task_id"], saved["items"]), (task, card["items"]))
        event = self.cli("tracker", "history", task, *args)["items"][0]
        self.assertEqual(event["task_file_receipt"], saved["receipt"])
        self.assertTrue((scratch.with_name("retained-results") / report.name).is_file())

    def test_tracker_can_finish_with_a_cleanup_proposal_still_awaiting_approval(self):
        project = self.root / "project"
        project.mkdir()
        self.cli("project", "add", project, "--id", "sample")
        project_arg = ("--project", "sample")
        task = self.cli("tracker", "add", "Measure a run", *project_arg, "--outcome", "Save results",
                        "--request-id", "add")["task_id"]
        planned = self.cli("tracker", "plan", task, *project_arg, "--request-id", "plan")
        claim = self.cli("tracker", "claim", task, *project_arg, "--revision", planned["revision"],
                         "--request-id", "claim")
        experiment, scratch = self.start()
        transient = scratch / "sample"
        transient.write_text("raw data")
        result = project / "result.txt"
        result.write_text("measurement")
        _, items = self.report(experiment)
        self.assertEqual(set(items), {transient})
        finished = self.cli("tracker", "finish", task, *project_arg, "--revision", claim["revision"],
                            "--claim-id", claim["claim_id"], "--result", "Saved result.txt", "--request-id", "finish")
        self.assertNotIn("cleanup_report", finished)
        self.assertEqual(result.read_text(), "measurement")
        self.assertEqual(transient.read_text(), "raw data")

    def test_replaced_scratch_entry_and_disappeared_external_item(self):
        experiment, scratch = self.start()
        draft = scratch / "draft"
        draft.mkdir()
        (draft / "notes").write_text("scratch")
        gone = self.root / "old experiment"
        gone.mkdir()
        self.cli("cleanup", "track", experiment, gone, "--kind", "temp")
        gone.rmdir()
        proposal, items = self.report(experiment)
        self.assertEqual(items[gone]["status"], "missing")

        saved = self.root / "finished"
        draft.rename(saved)
        draft.symlink_to(saved, target_is_directory=True)
        self.cli("cleanup", "apply", experiment, "--proposal", proposal, "--path", draft, ok=False)
        self.assertTrue(draft.is_symlink())
        self.assertEqual((saved / "notes").read_text(), "scratch")

    def test_git_worktrees_inside_and_outside_scratch_preserve_branches_and_new_edits(self):
        experiment, scratch = self.start()
        repo = self.root / "source repo"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.name", "Fixture")
        self.git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "data.txt").write_text("committed")
        self.git(repo, "add", "data.txt")
        self.git(repo, "commit", "-qm", "Fixture")
        head = self.git(repo, "rev-parse", "HEAD")
        inside = scratch / "trial"
        outside = self.root / "external worktree"
        self.git(repo, "worktree", "add", "-qb", "inside_trial", inside)
        self.git(repo, "worktree", "add", "-qb", "outside_trial", outside)
        self.cli("cleanup", "track", experiment, outside, "--kind", "worktree")

        proposal, items = self.report(experiment)
        for path in (inside, outside):
            self.assertEqual(items[path]["kind"], "worktree")
            self.assertEqual(items[path]["status"], "ready")
        (inside / "data.txt").write_text("new work")
        self.cli("cleanup", "apply", experiment, "--proposal", proposal, "--path", inside, ok=False)
        proposal, items = self.report(experiment)
        self.assertEqual(items[inside]["status"], "review")
        self.cli("cleanup", "apply", experiment, "--proposal", proposal, "--path", outside)
        self.assertEqual((inside / "data.txt").read_text(), "new work")
        self.assertEqual((repo / "data.txt").read_text(), "committed")
        self.assertFalse(outside.exists())
        self.assertNotIn("worktree " + str(outside), self.git(repo, "worktree", "list", "--porcelain"))
        self.assertEqual(self.git(repo, "rev-parse", "refs/heads/outside_trial"), head)

    def test_second_workspace_claim_prevents_use_of_a_previously_approved_proposal(self):
        first, _ = self.start()
        self.cli("workspace", "create", "second")
        self.cli("-w", "second", "init")
        second = self.cli("-w", "second", "cleanup", "start")["experiment"]
        repo = self.root / "primary"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "-c", "user.name=Tests", "-c", "user.email=tests@example.invalid",
                 "commit", "-q", "--allow-empty", "-m", "base")
        checkout = self.root / "linked"
        self.git(repo, "worktree", "add", "-q", "--detach", checkout)
        self.cli("cleanup", "track", first, checkout, "--kind", "worktree")
        proposal, items = self.report(first)
        self.assertEqual(items[checkout]["status"], "ready")
        self.cli("-w", "second", "cleanup", "track", second, checkout, "--kind", "worktree")
        for workspace, experiment in [((), first), (("-w", "second"), second)]:
            report = self.cli(*workspace, "cleanup", "report", experiment)
            self.assertEqual(report["items"][0]["status"], "review", report)
            self.cli(*workspace, "cleanup", "apply", experiment, "--proposal",
                     report["proposal"], "--path", checkout, ok=False)
        self.cli("cleanup", "apply", first, "--proposal", proposal, "--path", checkout, ok=False)
        self.assertTrue((checkout / ".git").is_file())
        self.assertIn("worktree " + str(checkout), self.git(repo, "worktree", "list", "--porcelain"))


if __name__ == "__main__":
    unittest.main()
