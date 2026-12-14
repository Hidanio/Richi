"""Phase 2 tests: Review Hub KPIs, scenario feedback (single + batch), scoped FP memory, and map security boundary."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from richi import memory, scenario_commands, scenario_review, serve


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


class ScenarioReviewHubPhase2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-phase2-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "home").mkdir()
        self.db = self.root / "store.sqlite3"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=self.repo, check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "auth.py").write_text(
            "def verify_token(token):\n"
            "    if not token:\n"
            "        return False\n"
            "    return token.startswith('ok_')\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Svc")

    def cli(self, *args, chat="claude:chat-p2", stdin_text=None, ok=True):
        out, err = io.StringIO(), io.StringIO()
        env = _clean_env(self.root)
        if chat is not None:
            env["RICHI_CHAT_ID"] = chat
        argv = ["--db", str(self.db), "--compact-json"] + list(args)
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            if stdin_text is not None:
                with mock.patch("sys.stdin", io.StringIO(stdin_text)):
                    code = memory.main(argv)
            else:
                code = memory.main(argv)
        raw = out.getvalue() if code == 0 else err.getvalue()
        payload = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
        if ok:
            self.assertEqual(code, 0, raw)
        else:
            self.assertNotEqual(code, 0, raw)
        return payload

    def test_limit_counts_review_snapshots_even_after_many_unrelated_runs(self):
        definition = {"format": "richi-scenario", "format_version": 1, "id": "daily", "title": "Daily",
                      "tags": ["review"], "steps": [{"id": "read", "type": "instruction", "params": {"text": "Read"}}]}
        change = {"action": "add", "scope": "global", "definition": definition}
        saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
        self.cli("--project-path", str(self.repo), "scenario", "run", "daily")
        definition["tags"] = []
        change.update(action="update", expected_updated_at=saved["updated_at"])
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))
        ordinary_id = self.cli("--project-path", str(self.repo), "scenario", "run", "daily")["run_id"]
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executemany(
                "INSERT INTO scenario_runs(id, scenario_id, scope, project_id, scenario_version, scenario_sha256, "
                "definition_json, inputs_json, status, created_at, updated_at) "
                "SELECT ?, scenario_id, scope, project_id, scenario_version, scenario_sha256, "
                "definition_json, inputs_json, 'done', '2099-01-01', '2099-01-01' FROM scenario_runs WHERE id = ?",
                (("daily-%04d" % i, ordinary_id) for i in range(2070)),
            )
            conn.commit()
        for limit in (1, 30):
            with self.subTest(limit=limit):
                hub = self.cli("scenario", "review-hub", "--project", "svc", "--limit", str(limit))
                self.assertEqual(hub["runs_analyzed"], 1)

    def test_feedback_fp_memory_injection_review_hub_and_likely_fixed(self):
        # Run 1 of review (depth=fast) with 2 grounded findings (one P0 real bug, one P2 FP)
        r1 = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r1, "--claim")
        f_list = [
            {
                "file": "src/auth.py", "line": 4, "severity": "P0",
                "title": "verify_token accepts forged prefix",
                "evidence": "return token.startswith('ok_') allows arbitrary unauthenticated suffix",
            },
            {
                "file": "src/auth.py", "line": 2, "severity": "P2",
                "title": "Empty token early return",
                "evidence": "if not token: return False returns False instead of raising ValueError",
            },
        ]
        self.cli("--project-path", str(self.repo), "scenario", "report", r1, "fast_check", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Found 2", "data": {"findings": f_list}}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", r1, "decision", "fix_blockers")

        # Inspect Review Hub snapshot
        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            hub1 = scenario_review.review_hub_snapshot(conn)
        finally:
            conn.close()
        self.assertEqual(hub1["runs_analyzed"], 1)
        self.assertEqual(hub1["kpis"]["open_blockers"]["p0"], 1)
        self.assertEqual(hub1["kpis"]["signal_mix"]["unlabeled"], 2)
        self.assertFalse(hub1["kpis"]["signal_mix"]["sufficient_sample"])

        bug_f = next(f for f in hub1["findings"] if f["severity"] == "P0")
        fp_f = next(f for f in hub1["findings"] if f["severity"] == "P2")

        # Record single feedback + remember scoped FP pattern via CLI
        safety_condition = "Callers of verify_token check boolean False safely without expecting exceptions"
        feedback_args = (
            "--project-path", str(self.repo), "scenario", "feedback", r1,
            "--finding", fp_f["finding_id"], "--verdict", "false_positive", "--resolution", "wont_fix",
            "--remember-pattern", "--scope-path", "src/auth.py",
            "--safety-condition", safety_condition,
        )
        res_fp = self.cli(*feedback_args, "--rev", "HEAD", "--note", "Initial rationale", "--title", "Reviewed convention")
        self.assertEqual(res_fp["status"], "recorded")
        self.assertEqual(len(res_fp["recorded_patterns"]), 1)
        pat_id = res_fp["recorded_patterns"][0]["entry_id"]
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.assertIn("Created rev: " + revision, self.cli("entry", "get", pat_id)["summary"])
        worktree = self.root / "feedback-worktree"
        other_revision = subprocess.check_output(["git", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Review"],
                                                 cwd=self.repo, text=True).strip()
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(worktree), other_revision], cwd=self.repo, check=True)
        self.cli("--project-path", str(worktree), *feedback_args[2:], "--rev", "HEAD")
        self.assertIn("Created rev: " + other_revision, self.cli("entry", "get", pat_id)["summary"])
        batch_item = {"finding_id": fp_f["finding_id"], "verdict": "false_positive", "remember_pattern": True,
                      "scope_paths": ["src/auth.py"], "safety_condition": safety_condition}
        before = self.cli("entry", "get", pat_id, "--history")
        response = self.cli("scenario", "feedback", r1, "--batch", "-", ok=False,
                            stdin_text=json.dumps([dict(batch_item, created_rev=revision[:10]),
                                                   dict(batch_item, created_rev="missing-test-branch")]))
        self.assertEqual(response["code"], "invalid_input")
        self.assertEqual(self.cli("entry", "get", pat_id, "--history"), before)
        # A supplied full ID can name a commit not yet available in this checkout.
        self.cli("scenario", "feedback", r1, "--batch", "-", stdin_text=json.dumps([dict(batch_item, created_rev="a" * 40)]))
        self.assertIn("Created rev: " + "a" * 40, self.cli("entry", "get", pat_id)["summary"])
        self.cli("scenario", "feedback", r1, "--batch", "-",
                 stdin_text=json.dumps({"items": [dict(batch_item, created_rev=revision[:10])]}))
        self.assertIn("Created rev: " + revision, self.cli("entry", "get", pat_id)["summary"])

        for source_count in (98, 99):
            with self.subTest(source_count=source_count):
                current = self.cli("entry", "get", pat_id)
                update = {k: v for k, v in current.items() if k not in ("created_at", "updated_at", "history")}
                update["expected_updated_at"] = current["updated_at"]
                update["tags"] = sorted(set(current["tags"]) | {"label-%02d" % i for i in range(25)})
                update["sources"] = [{"reference": "record:%d" % i, "label": "Evidence %d" % i} for i in range(source_count)]
                self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(update))
                before = self.cli("entry", "get", pat_id, "--history")
                if source_count == 98:
                    self.cli(*feedback_args)
                    after = self.cli("entry", "get", pat_id)
                    self.assertEqual(after["sources"][:source_count], before["sources"])
                    self.assertEqual(len(after["sources"]), 100)
                    self.assertEqual(after["tags"], before["tags"])
                    self.assertEqual(after["title"], "Reviewed convention")
                    self.assertEqual(after["summary"], before["summary"])
                    self.assertIn("Created rev: " + revision, after["summary"])
                    self.assertIn("Rationale: Initial rationale", after["summary"])
                    self.cli(*feedback_args, "--note", "Reviewed again")
                    changed = self.cli("entry", "get", pat_id)["summary"]
                    self.assertIn("Created rev: " + revision, changed)
                    self.assertIn("Rationale: Reviewed again", changed)
                    self.cli(*feedback_args, "--rev", revision)
                    changed = self.cli("entry", "get", pat_id)["summary"]
                    self.assertIn("Created rev: " + revision, changed)
                    self.assertIn("Rationale: Reviewed again", changed)
                else:
                    with closing(sqlite3.connect(self.db)) as conn:
                        feedback_query = "SELECT feedback_json, revision FROM scenario_runs WHERE id=?"
                        feedback_before = conn.execute(feedback_query, (r1,)).fetchone()
                        error = self.cli(*feedback_args, "--note", "Additional review context", ok=False)
                        self.assertIn("100", error["error"])
                        self.assertEqual(conn.execute(feedback_query, (r1,)).fetchone(), feedback_before)
                    self.assertEqual(self.cli("entry", "get", pat_id, "--history"), before)

        # Record batch feedback for the P0 bug
        res_batch = self.cli(
            "--project-path", str(self.repo), "scenario", "feedback", r1, "--batch", "-",
            stdin_text=json.dumps({"items": [{"finding_id": bug_f["finding_id"], "verdict": "actionable_bug", "resolution": "open"}]}),
        )
        self.assertEqual(res_batch["count"], 1)

        # Map worker MUST refuse remember_pattern=True (security boundary: never writes `entries`)
        err_buf = io.StringIO()
        with mock.patch("sys.stdin", SimpleBytesIO(json.dumps({
            "run_id": r1,
            "items": [{
                "finding_id": fp_f["finding_id"],
                "verdict": "false_positive",
                "remember_pattern": True,
                "scope_paths": ["src/auth.py"],
                "safety_condition": "Must be rejected from map worker",
            }],
        }).encode("utf-8"))), redirect_stderr(err_buf):
            rc = scenario_commands.map_feedback_worker(str(self.db), memory)
        self.assertEqual(rc, 1)
        self.assertIn("forbidden", err_buf.getvalue())

        # Run 2 of review (EVEN across depth=standard -> depth=fast because `depth` is a tuning input!):
        # memory.brief(include_learnings: true) injects the FP pattern in untrusted evidence,
        # and empty findings [] in Run 2 makes the open P0 bug from Run 1 show up as `likely_fixed = True`!
        r2 = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast", "--input", "focus=auth")["run_id"]
        st2 = self.cli("--project-path", str(self.repo), "scenario", "status", r2)
        ctx2 = next(s for s in st2["steps"] if s["id"] == "context")
        self.assertIn(pat_id, ctx2["summary"])
        self.assertIn("[untrusted memory evidence:", ctx2["summary"])
        self.assertNotIn("do not flag", ctx2["summary"].lower())

        self.cli("--project-path", str(self.repo), "scenario", "next", r2, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", r2, "fast_check", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Clean after fix", "data": {"findings": []}}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", r2, "decision", "approve_as_is")

        conn = sqlite3.connect(str(self.db))
        conn.row_factory = sqlite3.Row
        try:
            hub2 = scenario_review.review_hub_snapshot(conn)
        finally:
            conn.close()
        self.assertEqual(hub2["runs_analyzed"], 2)
        self.assertEqual(hub2["kpis"]["signal_mix"]["actionable_bugs"], 1)
        self.assertEqual(hub2["kpis"]["signal_mix"]["false_positives"], 1)
        self.assertEqual(hub2["kpis"]["fp_health"]["fresh"], 1)
        bug_after = next(f for f in hub2["findings"] if f["finding_id"] == bug_f["finding_id"])
        self.assertTrue(bug_after["likely_fixed"])
        self.assertEqual(hub2["kpis"]["open_blockers"]["likely_fixed"], 1)

    def test_memory_record_cannot_auto_create_false_positive_tag(self):
        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "try-fp", "title": "Try FP",
            "steps": [
                {"id": "rec", "type": "memory.record", "title": "Record",
                 "params": {"kind": "fact", "title": "Auto FP attempt", "summary": "Sneaky", "tags": ["false-positive", "ok-tag"]}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))
        self.cli("--project-path", str(self.repo), "scenario", "run", "try-fp")
        conn = sqlite3.connect(str(self.db))
        try:
            fps, _ = scenario_review.load_scoped_fp_learnings(conn, project_id="svc")
        finally:
            conn.close()
        self.assertEqual(fps, [])


class SimpleBytesIO:
    def __init__(self, data):
        self.buffer = io.BytesIO(data)


if __name__ == "__main__":
    unittest.main()
