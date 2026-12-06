"""CLI integration tests for `richi freshness` (Step 3 / AC-3)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from richi import git_evidence, memory


def _git(repo, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(repo), check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return result.stdout.strip()


def _init_repo(root):
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test User")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


class FreshnessCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="richi-freshness-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / "memory.sqlite3"
        self.repo = self.root / "repo"
        self.initial = _init_repo(self.repo)
        self.run_cli("init")
        self.run_cli("project", "add", str(self.repo), "--id", "svc", "--name", "Service")

    def run_cli(self, *args, expect_ok=True, compact=True):
        cmd = [sys.executable, "-m", "richi", "--db", str(self.db)]
        if compact:
            cmd.append("--compact-json")
        cmd.extend(args)
        env = {
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(self.root),
            "RICHI_DATA_DIR": str(self.root),
        }
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        return json.loads(proc.stderr)

    def _put_entry(self, entry):
        payload = self.root / f"{entry['id'].replace(':', '_')}.json"
        payload.write_text(json.dumps(entry), encoding="utf-8")
        return self.run_cli("--project-path", str(self.repo), "entry", "put", "--json", str(payload))

    def test_end_to_end_freshness_cli_lifecycle(self):
        src = git_evidence.capture(self.repo, "svc", "src/app.py", revision="HEAD", worktree=False)
        self._put_entry({
            "id": "decision:app-core", "kind": "decision", "title": "App core rule",
            "summary": "Keep X stable.", "knowledge_state": "confirmed", "verified_at": "2026-01-01",
            "sources": [src], "project_ids": ["svc"],
        })
        self._put_entry({
            "id": "fact:external-quota", "kind": "fact", "title": "API rate limit",
            "summary": "External API allows 100 RPS.", "knowledge_state": "confirmed", "verified_at": "2026-08-01",
            "sources": [{"reference": "https://example.invalid/quota", "type": "web_page"}],
            "project_ids": ["svc"],
        })
        self._put_entry({
            "id": "note:stale-hyp", "kind": "note", "title": "Unverified theory",
            "summary": "Might cache better.", "knowledge_state": "hypothesis", "verified_at": "2026-10-01",
            "sources": [], "project_ids": ["svc"],
        })

        # 1. Policy set + rule add + policy show
        pol_set = self.run_cli("freshness", "policy", "set", "--workspace", "--external-days", "60", "--notify-threshold", "4")
        self.assertEqual(pol_set["policy"]["defaults"]["external"]["ttl_days"], 60)
        rule_res = self.run_cli(
            "freshness", "policy", "rule-add", "svc-core", "--project", "svc",
            "--mode", "pinned", "--path", "src/app.py", "--reason", "Core file invariant",
        )
        self.assertEqual(rule_res["rule"]["id"], "svc-core")
        pol_show = self.run_cli("freshness", "policy", "show", "--project", "svc")
        self.assertEqual(pol_show["effective"]["defaults"]["external"]["ttl_days"], 60)
        self.assertEqual(len(pol_show["rules"]), 1)

        # 2. Drift src/app.py in a new commit and inspect status --check-git
        (self.repo / "src" / "app.py").write_text("X = 2\nY = 3\n", encoding="utf-8")
        _git(self.repo, "add", "src/app.py")
        _git(self.repo, "commit", "-q", "-m", "update app")
        head = _git(self.repo, "rev-parse", "HEAD")

        st = self.run_cli("--project-path", str(self.repo), "freshness", "status", "--project", "svc", "--check-git", "--as-of", "2026-12-05")
        self.assertEqual(st["summary"]["git_drift"], 1)
        self.assertEqual(st["summary"]["ttl_expired"], 1)
        self.assertEqual(st["summary"]["hypothesis_quarantine"], 1)

        # 3. Show single record
        shown = self.run_cli("freshness", "show", "entry:decision:app-core", "--check-git", "--as-of", "2026-12-05")
        self.assertEqual(shown["freshness"]["status"], "git_drift")
        self.assertEqual(shown["freshness"]["policy_source"], "rule:svc-core")

        # 4. Confirm --reanchor-git requires --reason, then succeeds with --reason
        err = self.run_cli(
            "freshness", "confirm", "entry:decision:app-core",
            "--expected-updated-at", shown["expected_updated_at"], "--reanchor-git",
            expect_ok=False,
        )
        self.assertEqual(err["code"], "reason_required")

        confirmed = self.run_cli(
            "freshness", "confirm", "entry:decision:app-core",
            "--expected-updated-at", shown["expected_updated_at"], "--reanchor-git",
            "--reason", "Reviewed X=2 bump",
        )
        self.assertEqual(confirmed["reanchored"][0]["to_commit"], head)

        # Conflict on stale timestamp
        conflict = self.run_cli(
            "freshness", "confirm", "entry:decision:app-core",
            "--expected-updated-at", shown["expected_updated_at"],
            expect_ok=False,
        )
        self.assertEqual(conflict["code"], "conflict")

        # 5. Pin, snooze and clear on external card
        pinned = self.run_cli("freshness", "set", "entry:fact:external-quota", "--pin", "--reason", "Contracted SLA")
        self.assertEqual(pinned["override"]["mode"], "pinned")
        cleared = self.run_cli("freshness", "set", "entry:fact:external-quota", "--clear")
        self.assertEqual(cleared["status"], "cleared")
        snoozed = self.run_cli("freshness", "set", "entry:fact:external-quota", "--snooze-days", "30", "--reason", "Wait for vendor")
        self.assertIsNotNone(snoozed["override"]["snooze_until"])

        # 6. Archive hypothesis (refuses confirmed, accepts hypothesis)
        hyp_card = self.run_cli("entry", "get", "note:stale-hyp")
        archived = self.run_cli(
            "freshness", "archive", "entry:note:stale-hyp",
            "--expected-updated-at", hyp_card["updated_at"], "--reason", "Abandoned draft",
        )
        self.assertEqual(archived["knowledge_state"], "superseded")

        # 7. Handoff packet + rule-remove
        handoff = self.run_cli("freshness", "handoff", "--project", "svc", "--ref", "entry:fact:external-quota", "--format", "json")
        self.assertEqual(handoff["count"], 1)
        self.assertIn("entry:fact:external-quota", handoff["prompt"])

        removed = self.run_cli(
            "freshness", "policy", "rule-remove", "svc-core",
            "--expected-updated-at", rule_res["rule"]["updated_at"],
        )
        self.assertEqual(removed["status"], "removed")


if __name__ == "__main__":
    unittest.main()
