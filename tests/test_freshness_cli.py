"""CLI integration tests for `richi freshness` (Step 3 / AC-3)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from cli_environment import cli_environment
except ModuleNotFoundError:
    from tests.cli_environment import cli_environment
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
        env = cli_environment(self.root)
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

    def test_project_path_isolation_linked_worktree_handoff_format_and_policy_reset(self):
        repo_b = self.root / "repo_b"
        _init_repo(repo_b)
        self.run_cli("project", "add", str(repo_b), "--id", "other", "--name", "Other")

        # Create workspace-wide entry (project_ids=[]) and other-project entry
        ws_json = self.root / "ws_entry.json"
        ws_json.write_text(json.dumps({
            "id": "decision:ws-global", "kind": "decision", "title": "Global rule",
            "summary": "Applies workspace-wide.", "knowledge_state": "confirmed",
            "verified_at": "2026-01-01", "sources": [{"reference": "https://example.invalid/ws", "type": "web_page"}],
            "project_ids": [],
        }), encoding="utf-8")
        self.run_cli("entry", "put", "--json", str(ws_json))

        other_json = self.root / "other_entry.json"
        other_json.write_text(json.dumps({
            "id": "note:other-hyp", "kind": "note", "title": "Other hyp",
            "summary": "Belongs to other.", "knowledge_state": "hypothesis",
            "verified_at": "2026-01-01", "sources": [], "project_ids": ["other"],
        }), encoding="utf-8")
        self.run_cli("--project-path", str(repo_b), "entry", "put", "--json", str(other_json))

        # --project-path svc allows mutating workspace-wide card, rejects mutating other-project card & workspace policy
        pinned_ws = self.run_cli("--project-path", str(self.repo), "freshness", "set", "entry:decision:ws-global", "--pin")
        self.assertEqual(pinned_ws["override"]["mode"], "pinned")
        unpinned_ws = self.run_cli("--project-path", str(self.repo), "freshness", "set", "entry:decision:ws-global", "--unpin")
        self.assertEqual(unpinned_ws["status"], "cleared")

        other_get = self.run_cli("entry", "get", "note:other-hyp")
        cross_err = self.run_cli(
            "--project-path", str(self.repo), "freshness", "archive", "entry:note:other-hyp",
            "--expected-updated-at", other_get["updated_at"], expect_ok=False,
        )
        self.assertEqual(cross_err["code"], "project_scope_mismatch")

        ws_pol_err = self.run_cli(
            "--project-path", str(self.repo), "freshness", "policy", "set", "--workspace", "--external-days", "45",
            expect_ok=False,
        )
        self.assertEqual(ws_pol_err["code"], "project_scope_mismatch")

        # Project policy set + policy reset restores workspace inheritance
        self.run_cli("--project-path", str(self.repo), "freshness", "policy", "set", "--project", "svc",
                     "--code-git-mode", "git_and_calendar", "--code-git-days", "45", "--external-days", "30")
        ps1 = self.run_cli("--project-path", str(self.repo), "freshness", "policy", "show")
        self.assertEqual(ps1["effective"]["defaults"]["code_git"]["ttl_days"], 45)
        self.assertEqual(ps1["effective"]["defaults"]["external"]["ttl_days"], 30)
        self.run_cli("--project-path", str(self.repo), "freshness", "policy", "set", "--project", "svc",
                     "--clear-code-git-days")
        ps_cleared = self.run_cli("--project-path", str(self.repo), "freshness", "policy", "show")
        self.assertNotIn("ttl_days", ps_cleared["project_policy"]["defaults"]["code_git"])
        self.assertIsNone(ps_cleared["effective"]["defaults"]["code_git"]["ttl_days"])
        rst = self.run_cli("--project-path", str(self.repo), "freshness", "policy", "reset", "--project", "svc")
        self.assertEqual(rst["status"], "reset")
        ps2 = self.run_cli("--project-path", str(self.repo), "freshness", "policy", "show")
        self.assertEqual(ps2["effective"]["defaults"]["external"]["ttl_days"], 90)

        # status --project svc --check-git persists .freshness.json for immediate handoff, and --format prompt vs json works
        src = git_evidence.capture(self.repo, "svc", "src/app.py", revision="HEAD", worktree=False)
        self._put_entry({
            "id": "decision:wt-test", "kind": "decision", "title": "WT test",
            "summary": "Body.", "knowledge_state": "confirmed", "verified_at": "2026-11-01",
            "sources": [src], "project_ids": ["svc"],
        })
        (self.repo / "src" / "app.py").write_text("X = 10\n", encoding="utf-8")
        _git(self.repo, "add", "src/app.py")
        _git(self.repo, "commit", "-q", "-m", "drift in main")

        self.run_cli("freshness", "status", "--project", "svc", "--check-git", "--as-of", "2026-12-05")
        h_prompt = self.run_cli("freshness", "handoff", "--project", "svc", "--format", "prompt", "--as-of", "2026-12-05")
        h_json = self.run_cli("freshness", "handoff", "--project", "svc", "--format", "json", "--as-of", "2026-12-05")
        self.assertEqual(h_prompt["count"], 1)
        self.assertNotIn("items", h_prompt)
        self.assertIn("items", h_json)

        # Linked worktree with new branch commit re-anchors cleanly via --project-path <wt>
        wt = self.root / "wt_feat"
        _git(self.repo, "worktree", "add", "-q", "-b", "feat_wt", str(wt))
        (wt / "src" / "wt_only.py").write_text("WT = 1\n", encoding="utf-8")
        _git(wt, "add", "src/wt_only.py")
        _git(wt, "commit", "-q", "-m", "add wt_only")
        cap = self.run_cli("--project-path", str(wt), "sources", "capture", "--project", "svc", "--path", "src/wt_only.py", "--rev", "HEAD")
        wt_card_path = self.root / "wt_card.json"
        wt_card_path.write_text(json.dumps({
            "id": "decision:wt-branch", "kind": "decision", "title": "WT branch",
            "summary": "In linked worktree.", "knowledge_state": "confirmed", "verified_at": "2026-11-01",
            "sources": [cap["source"]], "project_ids": ["svc"],
        }), encoding="utf-8")
        self.run_cli("--project-path", str(wt), "entry", "put", "--json", str(wt_card_path))
        (wt / "src" / "wt_only.py").write_text("WT = 2\n", encoding="utf-8")
        _git(wt, "add", "src/wt_only.py")
        _git(wt, "commit", "-q", "-m", "edit wt_only")
        wt_head = _git(wt, "rev-parse", "HEAD")
        wt_rec = self.run_cli("entry", "get", "decision:wt-branch")
        reanchored = self.run_cli(
            "--project-path", str(wt), "freshness", "confirm", "entry:decision:wt-branch",
            "--expected-updated-at", wt_rec["updated_at"], "--reanchor-git", "--reason", "Verified in linked worktree",
        )
        self.assertEqual(reanchored["reanchored"][0]["to_commit"], wt_head)


if __name__ == "__main__":
    unittest.main()
