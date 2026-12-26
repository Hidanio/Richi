"""Request one retry when GitHub could not assign a hosted Apple Silicon runner."""

import json
import os
import subprocess
from urllib.parse import urlencode


WORKFLOWS = {
    ".github/workflows/tests.yml": "macos-26",
    ".github/workflows/macos-latest.yml": "macos-latest",
}
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"
CAPACITY = "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."


def get(path):
    return json.loads(subprocess.check_output(["gh", "api", path]))


def missed_mac(repo, job, label):
    if not (
        job["status"] == "completed" and job["conclusion"] == "cancelled"
        and job["labels"] == [label] and job["steps"] == []
        and not job["runner_id"] and not job["runner_name"]
    ):
        return False
    check_id = int(job["check_run_url"].rsplit("/", 1)[-1])
    annotations = get(f"{repo}/check-runs/{check_id}/annotations?per_page=100")
    messages = {(item["annotation_level"], item["message"]) for item in annotations}
    return ("failure", NO_RUNNER) in messages and ("notice", CAPACITY) in messages


def current_pr(repo, run):
    # GitHub can omit the PR link, particularly for forks. Match the live head.
    source = run["head_repository"]
    if not source:
        return False
    head = source["owner"]["login"] + ":" + run["head_branch"]
    pulls = get(f"{repo}/pulls?" + urlencode({"state": "open", "head": head, "per_page": 2}))
    if len(pulls) != 1:
        return False
    pr = pulls[0]
    linked = {item["number"] for item in run["pull_requests"]}
    return (
        (not linked or linked == {pr["number"]})
        and pr["state"] == "open" and pr["head"]["sha"] == run["head_sha"]
        and pr["head"]["ref"] == run["head_branch"]
        and pr["head"]["repo"] is not None and pr["head"]["repo"]["id"] == source["id"]
    )


def retry(repo, run_id):
    path = f"{repo}/actions/runs/{run_id}"
    # Check the immutable first attempt, then re-read the live run just before POST.
    first = get(f"{path}/attempts/1")
    label = WORKFLOWS.get(first["path"])
    if not label or first["conclusion"] != "failure":
        return "No eligible workflow failure."
    page = get(f"{path}/attempts/1/jobs?per_page=100")
    jobs = page["jobs"]
    failed = [job for job in jobs if job["conclusion"] != "success"]
    # rerun-failed-jobs operates on the entire run. Never retry a mixed failure.
    if len(jobs) != page["total_count"] or not failed or not all(
        missed_mac(repo, job, label) for job in failed
    ):
        return "No retry. Every unsuccessful job must have missed a Mac due to capacity."
    if first["event"] == "pull_request" and not current_pr(repo, first):
        return "No retry. The PR is no longer current or cannot be identified."
    live = get(path)
    if live["run_attempt"] != 1 or live["status"] != "completed" or live["conclusion"] != "failure":
        return "No retry. Run state changed."
    subprocess.run(["gh", "api", "--method", "POST", f"{path}/rerun-failed-jobs"], check=True)
    return f"Requested one retry of run {run_id} for {len(failed)} unassigned Mac job(s)."


if __name__ == "__main__":
    print(retry("repos/" + os.environ["GITHUB_REPOSITORY"], int(os.environ["RUN_ID"])))
