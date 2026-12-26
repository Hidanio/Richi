"""Exercise the retry policy without a GitHub token or network access."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "retry_macos.py"
SPEC = importlib.util.spec_from_file_location("retry_macos", SCRIPT)
retry_macos = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retry_macos)

REPO = "repos/owner/project"
RUN = REPO + "/actions/runs/42"
FIRST = RUN + "/attempts/1"
PULLS = REPO + "/pulls?state=open&head=owner%3Afix%2Fmac&per_page=2"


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
            "head_sha": "abc", "head_branch": "fix/mac", "pull_requests": [],
            "head_repository": {"id": 10, "owner": {"login": "owner"}},
        }
        self.live = {"run_attempt": 1, "status": "completed", "conclusion": "failure"}
        self.page = {"total_count": 2, "jobs": [{"conclusion": "success"}, unassigned(7)]}
        self.annotations = [
            {"annotation_level": "failure", "message": retry_macos.NO_RUNNER},
            {"annotation_level": "notice", "message": retry_macos.CAPACITY},
        ]
        self.pr = {
            "number": 11, "state": "open",
            "head": {"sha": "abc", "ref": "fix/mac", "repo": {"id": 10}},
        }
        self.api = {
            FIRST: self.first, RUN: self.live, PULLS: [self.pr],
            FIRST + "/jobs?per_page=100": self.page,
            REPO + "/check-runs/7/annotations?per_page=100": self.annotations,
        }

    def check_retry(self, expected):
        def read(args):
            self.assertEqual(args[:2], ["gh", "api"])
            return json.dumps(self.api[args[2]]).encode()

        with patch.object(retry_macos.subprocess, "check_output", read), \
                patch.object(retry_macos.subprocess, "run") as post:
            retry_macos.retry(REPO, 42)
        if expected:
            post.assert_called_once_with(
                ["gh", "api", "--method", "POST", RUN + "/rerun-failed-jobs"], check=True
            )
        else:
            post.assert_not_called()

    def test_multiple_missed_jobs_share_one_retry(self):
        self.page["jobs"][0] = unassigned(8)
        key = REPO + "/check-runs/8/annotations?per_page=100"
        self.api[key] = self.annotations
        self.check_retry(True)
        self.api[key] = []
        self.check_retry(False)

    def test_latest_uses_its_own_label(self):
        self.first.update(path=".github/workflows/macos-latest.yml", event="schedule")
        self.check_retry(False)
        self.page.update(total_count=1, jobs=[unassigned(7, "macos-latest")])
        self.check_retry(True)

    def test_only_an_unassigned_mac_qualifies(self):
        for change in (
            {"labels": ["macos-15-intel"]}, {"labels": ["ubuntu-latest"]},
            {"runner_id": 1}, {"runner_name": "mac"}, {"steps": [{"name": "checkout"}]},
            {"status": "queued"}, {"conclusion": "failure"}, {"conclusion": "success"},
        ):
            with self.subTest(change=change):
                self.page["jobs"][1] = {**unassigned(7), **change}
                self.check_retry(False)

    def test_both_github_annotations_are_required(self):
        for notes in ([], self.annotations[:1], self.annotations[1:],
                      [self.annotations[0], dict(self.annotations[1], annotation_level="warning")]):
            with self.subTest(notes=notes):
                self.api[REPO + "/check-runs/7/annotations?per_page=100"] = notes
                self.check_retry(False)

    def test_no_partial_or_mixed_retry(self):
        self.page["total_count"] = 3
        self.check_retry(False)
        self.page["total_count"] = 2
        for outcome in ("failure", "skipped", "timed_out", None):
            with self.subTest(outcome=outcome):
                self.page["jobs"][0] = {"conclusion": outcome, "status": "completed"}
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

    def test_current_pr_with_or_without_github_link(self):
        self.first["event"] = "pull_request"
        self.check_retry(True)
        self.first["pull_requests"] = [{"number": 11}]
        self.check_retry(True)
        self.first["pull_requests"] = [{"number": 12}]
        self.check_retry(False)

    def test_stale_or_ambiguous_pr(self):
        self.first["event"] = "pull_request"
        for pulls in ([], [self.pr, self.pr], [dict(self.pr, state="closed")]):
            self.api[PULLS] = pulls
            self.check_retry(False)
        for change in ({"sha": "def"}, {"ref": "other"}, {"repo": {"id": 20}}, {"repo": None}):
            with self.subTest(change=change):
                self.api[PULLS] = [dict(self.pr, head={**self.pr["head"], **change})]
                self.check_retry(False)
        self.first["head_repository"] = None
        self.api[PULLS] = [self.pr]
        self.check_retry(False)
