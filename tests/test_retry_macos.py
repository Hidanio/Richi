"""Exercise the retry policy without a GitHub token or network access."""

import json
import os
import runpy
import subprocess
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "retry_macos.py"
REPO = "repos/owner/project"
RUN = REPO + "/actions/runs/42"
FIRST = RUN + "/attempts/1"


def unassigned(check, label="macos-26"):
    return {
        "status": "completed", "conclusion": "cancelled", "labels": [label],
        "steps": [], "runner_id": 0, "runner_name": "",
        "check_run_url": f"https://api.github.com/{REPO}/check-runs/{check}",
    }


class RetryMacTests(unittest.TestCase):
    def setUp(self):
        self.first = {
            "path": ".github/workflows/tests.yml", "event": "push", "conclusion": "failure",
            "head_sha": "abc", "head_branch": "fix/mac",
            "pull_requests": [{"number": 11, "base": {"ref": "main"}}],
            "head_repository": {"id": 10},
        }
        self.live = {"run_attempt": 1, "status": "completed", "conclusion": "failure"}
        self.page = {"total_count": 2, "jobs": [{"conclusion": "success"}, unassigned(7)]}
        # Literal messages from GitHub Actions run 51889853223, attempt 1.
        self.annotations = [
            {"annotation_level": "failure", "message": "The job was not acquired by Runner of type hosted even after multiple attempts"},
            {"annotation_level": "notice", "message": "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."},
        ]
        self.pr = {
            "number": 11, "state": "open", "base": {"ref": "main"},
            "head": {"sha": "abc", "ref": "fix/mac", "repo": {"id": 10}},
        }
        self.api = {
            FIRST: self.first, RUN: self.live, REPO + "/pulls/11": self.pr,
            FIRST + "/jobs?per_page=100": self.page,
            REPO + "/check-runs/7/annotations?per_page=100": self.annotations,
        }

    def run_script(self, post, read_error=None):
        reads = []

        def read(args):
            command, action, path = args
            self.assertEqual((command, action), ("gh", "api"))
            reads.append(path)
            if read_error:
                raise read_error
            return json.dumps(self.api[path]).encode()

        with patch.dict(os.environ, GITHUB_REPOSITORY="owner/project", RUN_ID="42"), \
                patch("subprocess.check_output", read), patch("subprocess.run", post), \
                patch("builtins.print"):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        return reads

    def check_retry(self, expected):
        post = Mock()
        reads = self.run_script(post)
        if expected:
            if self.first["event"] == "pull_request":
                self.assertEqual(reads[-2:], [RUN, REPO + "/pulls/11"])
            else:
                self.assertEqual(reads[-1], RUN)
            post.assert_called_once_with(
                ["gh", "api", "--method", "POST", RUN + "/rerun-failed-jobs"], check=True
            )
        else:
            post.assert_not_called()

    def test_api_errors_propagate(self):
        post = Mock(side_effect=subprocess.CalledProcessError(1, "gh"))
        with self.assertRaisesRegex(OSError, "gh failed"):
            self.run_script(post, read_error=OSError("gh failed"))
        post.assert_not_called()
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_script(post)
        post.assert_called_once()

    def test_multiple_missed_jobs_share_one_retry(self):
        self.page["jobs"][0] = unassigned(8)
        key = REPO + "/check-runs/8/annotations?per_page=100"
        self.api[key] = self.annotations
        self.check_retry(True)
        self.first["event"] = "workflow_dispatch"
        self.check_retry(True)
        self.api[key] = []
        self.check_retry(False)
        self.page["jobs"].reverse()
        self.check_retry(False)

    def test_latest_uses_its_own_label(self):
        self.first.update(path=".github/workflows/macos-latest.yml", event="schedule")
        self.check_retry(False)
        self.page.update(total_count=1, jobs=[unassigned(7, "macos-latest")])
        self.check_retry(True)
        self.first["event"] = "push"
        self.check_retry(True)
        self.first["event"] = "workflow_dispatch"
        self.check_retry(True)

    def test_only_an_unassigned_mac_qualifies(self):
        for change in (
            {"labels": ["macos-15-intel"]}, {"labels": ["ubuntu-latest"]},
            {"labels": ["macos-26", "self-hosted"]},
            {"runner_id": 1}, {"runner_name": "mac"}, {"steps": [{"name": "checkout"}]},
            {"status": "queued"}, {"conclusion": "failure"}, {"conclusion": "success"},
        ):
            with self.subTest(change=change):
                self.page["jobs"][1] = {**unassigned(7), **change}
                self.check_retry(False)

    def test_both_github_annotations_are_required(self):
        failure, notice = self.annotations
        for notes in (
            [], [failure], [notice],
            [dict(failure, annotation_level="notice"), notice],
            [failure, dict(notice, annotation_level="warning")],
            [dict(failure, message=failure["message"] + " "), notice],
            [failure, dict(notice, message=notice["message"] + " ")],
            [dict(failure, message="Cancelled"), dict(notice, message="Other notice")],
        ):
            with self.subTest(notes=notes):
                self.api[REPO + "/check-runs/7/annotations?per_page=100"] = notes
                self.check_retry(False)

    def test_no_partial_or_mixed_retry(self):
        self.page["total_count"] = 3
        self.check_retry(False)
        self.page["total_count"] = 2
        for outcome in ("failure", "skipped", "timed_out", None):
            with self.subTest(outcome=outcome):
                other = {"conclusion": outcome, "status": "completed"}
                self.page["jobs"] = [other, unassigned(7)]
                self.check_retry(False)
                self.page["jobs"].reverse()
                self.check_retry(False)

    def test_cancelled_run_and_unrelated_workflow(self):
        self.first["conclusion"] = "cancelled"
        self.check_retry(False)
        self.first.update(conclusion="failure", path=".github/workflows/release.yml")
        self.check_retry(False)

    def test_recheck_run_before_post(self):
        for change in ({"run_attempt": 2}, {"status": "queued"}, {"conclusion": "cancelled"}):
            with self.subTest(change=change):
                self.api[RUN] = {**self.live, **change}
                self.check_retry(False)

    def test_only_the_linked_pr_can_retry(self):
        self.first["event"] = "pull_request"
        self.check_retry(True)
        link = self.first["pull_requests"][0]
        for links in ([], [link, dict(link, number=12)]):
            self.first["pull_requests"] = links
            self.check_retry(False)

    def test_closed_replaced_or_retargeted_pr(self):
        self.first["event"] = "pull_request"
        for change in ({"state": "closed"}, {"number": 12}, {"base": {"ref": "release"}}):
            with self.subTest(change=change):
                self.api[REPO + "/pulls/11"] = {**self.pr, **change}
                self.check_retry(False)

    def test_changed_pr_head(self):
        self.first["event"] = "pull_request"
        original = self.pr["head"]
        for change in ({"sha": "def"}, {"ref": "other"}, {"repo": {"id": 20}}, {"repo": None}):
            with self.subTest(change=change):
                self.pr["head"] = {**original, **change}
                self.check_retry(False)
        self.pr["head"] = original
        self.first["head_repository"] = None
        self.check_retry(False)
