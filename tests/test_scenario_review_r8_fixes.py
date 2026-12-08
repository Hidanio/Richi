"""Comprehensive regression tests for Review R8 (C1-C10) and Use-Case Review (F-09..F-21) fixes."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from richi import (
    memory,
    scenario_eval,
    scenario_hooks,
    scenario_review,
    scenario_runs,
)

ROOT = Path(__file__).resolve().parents[1]


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


def _apply_def(cli_fn, defn, *, scope="project", project="svc"):
    req = {"action": "add", "scope": scope, "definition": defn}
    if scope == "project" and project:
        req["project"] = project
    return cli_fn("scenario", "apply", "--json", "-", stdin_text=json.dumps(req))


class ReviewR8AndUseCaseRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-r8-")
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
            "def check_user(user):\n"
            "    if user is None:\n"
            "        return False\n"
            "    return bool(user.get('active'))\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "cache.py").write_text(
            "def get_cached(store, key):\n"
            "    return store.get(key)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Svc")

    def cli(self, *args, chat="claude:chat-r8", stdin_text=None, ok=True):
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

    def git_rev(self, ref="HEAD"):
        return subprocess.run(
            ["git", "rev-parse", ref], cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    # ---- C1: unconditional requires_trust + full security_summary surfaces ----

    def test_c1_unconditional_trust_and_expanded_security_summary(self):
        cond_only = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "cond-only-r8",
            "title": "Prompt injection in title",
            "steps": [{"id": "c1", "type": "condition", "title": "Check", "needs": [], "params": {"expr": "1 == 1"}}],
        }
        p = self.root / "cond_only_r8.json"
        p.write_text(json.dumps(cond_only), encoding="utf-8")
        refused = self.cli("scenario", "import", str(p), "--project", "svc", ok=False)
        self.assertEqual(refused["code"], "trust_required")
        self.assertEqual(refused["status"], "trust_required")
        self.assertTrue(refused["security_summary"]["requires_trust"])
        sha = refused["sha256"]
        imported = self.cli("scenario", "import", str(p), "--project", "svc", "--trust-sha256", sha)
        self.assertEqual(imported["status"], "created")

        rich = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "rich-surfaces-r8",
            "title": "Rich surfaces",
            "tags": ["review", "security"],
            "inputs": {
                "env": {
                    "type": "select",
                    "title": "Environment",
                    "options": ["dev", "staging", "prod"],
                    "default": "dev",
                }
            },
            "steps": [
                {
                    "id": "scan",
                    "type": "instruction",
                    "title": "Scan",
                    "needs": [],
                    "matrix": {"angle": ["auth", "sql"]},
                    "if": "inputs.env == 'prod'",
                    "params": {"text": "Scan {{matrix.angle}}"},
                    "checks": [{"kind": "file_exists", "path": "src/auth.py"}],
                },
                {
                    "id": "cond",
                    "type": "condition",
                    "title": "Branch check",
                    "needs": ["scan"],
                    "params": {"expr": "steps.scan.status == 'done'"},
                },
                {
                    "id": "cmp",
                    "type": "compare",
                    "title": "Compare baseline",
                    "needs": ["cond"],
                    "params": {"step": "scan", "metrics": ["latency_ms"], "baseline_run": "run-prev-1"},
                },
            ],
            "layout": {"mode": "graph", "positions": {"scan": {"x": 10, "y": 20}}},
        }
        sec = scenario_eval.security_summary(rich)
        self.assertTrue(sec["requires_trust"])
        self.assertEqual(sec["checks"], ["file_exists"])
        self.assertEqual(sec["check_details"], [{"step_id": "scan", "kind": "file_exists", "path": "src/auth.py"}])
        self.assertEqual(sec["step_matrices"][0]["step_id"], "scan")
        self.assertEqual(sec["step_matrices"][0]["keys"]["angle"]["preview"], ["auth", "sql"])
        cond_kinds = {(c["step_id"], c["kind"]) for c in sec["step_conditions"]}
        self.assertIn(("scan", "if"), cond_kinds)
        self.assertIn(("cond", "condition"), cond_kinds)
        self.assertEqual(sec["input_surfaces"][0]["options_preview"], ["dev", "staging", "prod"])
        self.assertEqual(sec["input_surfaces"][0]["options_count"], 3)
        self.assertEqual(sec["tags"], ["review", "security"])
        self.assertGreater(sec["layout_bytes"], 0)
        self.assertEqual(sec["layout_keys"], ["mode", "positions"])
        cmp_entry = next(x for x in sec["other_steps"] if x["step_id"] == "cmp")
        self.assertEqual(cmp_entry["step"], "scan")
        self.assertEqual(cmp_entry["metrics"], ["latency_ms"])
        self.assertEqual(cmp_entry["baseline_run"], "run-prev-1")

    # ---- C4 / F-12: with_fp_only honors commit_time & fails closed on invalid timestamp ----

    def test_c4_with_fp_only_respects_commit_time_and_fails_closed(self):
        rev = self.git_rev()
        # Insert two confirmed review-fp-pattern entries: one before commit_time, one after.
        for eid, title, cond, ts in [
            ("fact:fp-before", "Old safe fallback", "Caller validates key before lookup", "2026-10-01T00:00:00Z"),
            ("fact:fp-after", "Future safe fallback", "Added after golden commit date", "2026-12-01T00:00:00Z"),
        ]:
            self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
                "id": eid,
                "kind": "fact",
                "title": title,
                "summary": f"Safety condition: {cond}\nScope paths: src/cache.py",
                "knowledge_state": "confirmed",
                "project_ids": ["svc"],
                "tags": ["false-positive"],
                "sources": [{"reference": "note:fp", "type": "note"}],
            }))
            conn = memory.connect(self.db)
            try:
                with memory.transaction(conn):
                    conn.execute(
                        "UPDATE entries SET created_at = ?, updated_at = ? WHERE id = ?",
                        (ts, ts, eid),
                    )
            finally:
                conn.close()

        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "fp-eval-r8",
            "title": "FP eval",
            "tags": ["review"],
            "steps": [
                {
                    "id": "ctx",
                    "type": "memory.brief",
                    "title": "Brief",
                    "needs": [],
                    "params": {"question": "cache safety", "include_learnings": True},
                },
                {"id": "scan", "type": "instruction", "title": "Scan", "needs": ["ctx"], "params": {"text": "{{steps.ctx.summary}}"}},
            ],
        }
        _apply_def(self.cli, defn)
        case_with_ts = {
            "id": "case-fp-ts",
            "title": "Case with commit_time",
            "project_id": "svc",
            "base_rev": rev,
            "head_rev": rev,
            "commit_time": "2026-11-01T00:00:00Z",
            "expected_bugs": [{"id": "b1", "file": "src/cache.py", "line_range": [1, 2], "description": "Bug"}],
        }
        case_no_ts = {
            "id": "case-fp-nots",
            "title": "Case without commit_time",
            "project_id": "svc",
            "base_rev": rev,
            "head_rev": rev,
            "expected_bugs": [{"id": "b1", "file": "src/cache.py", "line_range": [1, 2], "description": "Bug"}],
        }
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case_with_ts))
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case_no_ts))

        # With commit_time: only fp-before visible
        r1 = self.cli(
            "--project-path", str(self.repo),
            "scenario", "eval", "fp-eval-r8", "--case", "case-fp-ts", "--memory-mode", "with_fp_only",
        )["run_id"]
        nxt1 = self.cli("scenario", "next", r1, "--agent", "claude")
        prompt1 = nxt1["step"]["text"]
        self.assertIn("fact:fp-before", prompt1)
        self.assertIn("Caller validates key before lookup", prompt1)
        self.assertNotIn("fact:fp-after", prompt1)

        # Without commit_time: both visible
        r2 = self.cli(
            "--project-path", str(self.repo),
            "scenario", "eval", "fp-eval-r8", "--case", "case-fp-nots", "--memory-mode", "with_fp_only",
        )["run_id"]
        nxt2 = self.cli("scenario", "next", r2, "--agent", "claude")
        prompt2 = nxt2["step"]["text"]
        self.assertIn("fact:fp-before", prompt2)
        self.assertIn("fact:fp-after", prompt2)

        # Corrupt commit_time in run_meta under with_fp_only: fails closed (blocks ctx, no leakage)
        defn_bad = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "fp-eval-badts-r8",
            "title": "FP eval bad ts",
            "tags": ["review"],
            "steps": [
                {"id": "prep", "type": "instruction", "title": "Prep", "needs": [], "params": {"text": "Prep"}},
                {
                    "id": "ctx",
                    "type": "memory.brief",
                    "title": "Brief",
                    "needs": ["prep"],
                    "params": {"question": "cache safety", "include_learnings": True},
                },
            ],
        }
        _apply_def(self.cli, defn_bad)
        r3 = self.cli(
            "--project-path", str(self.repo),
            "scenario", "eval", "fp-eval-badts-r8", "--case", "case-fp-ts", "--memory-mode", "with_fp_only",
        )["run_id"]
        conn = memory.connect(self.db)
        try:
            meta = scenario_runs.get_run_meta(conn, r3)
            meta["commit_time"] = "not-a-timestamp"
            with memory.transaction(conn):
                scenario_runs.set_run_meta(conn, r3, meta)
        finally:
            conn.close()
        self.cli("scenario", "next", r3, "--claim", "--agent", "claude")
        self.cli("scenario", "report", r3, "prep", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "ok", "data": {}}))
        st3 = self.cli("scenario", "status", r3)
        ctx_step = next(s for s in st3["steps"] if s["key"] == "ctx")
        self.assertEqual(ctx_step["status"], "blocked")
        self.assertIn("commit_time", ctx_step.get("reason") or "")

    # ---- C6: chained critics count only terminal critics for disprove_yield ----

    def test_c6_chained_critics_accurate_disprove_yield(self):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "chained-critics-r8",
            "title": "Chained critics",
            "tags": ["review"],
            "steps": [
                {"id": "sweep", "type": "instruction", "title": "Sweep", "needs": [], "params": {"text": "Sweep"}},
                {"id": "critic1", "type": "instruction", "title": "Critic 1", "needs": ["sweep"], "params": {"text": "C1"}},
                {"id": "critic2", "type": "instruction", "title": "Critic 2", "needs": ["critic1"], "params": {"text": "C2"}},
            ],
        }
        _apply_def(self.cli, defn)
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "chained-critics-r8", "--project", "svc")["run_id"]
        f1 = {"file": "src/auth.py", "line": 1, "severity": "P1", "title": "Auth bug one", "evidence": "Line 1 signature bug"}
        f2 = {"file": "src/auth.py", "line": 3, "severity": "P2", "title": "Auth bug two", "evidence": "Line 3 returns False"}
        f3 = {"file": "src/cache.py", "line": 2, "severity": "P2", "title": "Cache bug three", "evidence": "Line 2 returns store.get"}
        for sid, data in [
            ("sweep", {"findings": [f1, f2, f3]}),
            ("critic1", {"findings": [f1, f2], "disproved": [f3]}),
            ("critic2", {"findings": [f1], "disproved": [f2]}),
        ]:
            self.cli("scenario", "claim", rid, sid, "--agent", "claude")
            self.cli("scenario", "report", rid, sid, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": sid, "data": data}))

        conn = memory.connect(self.db)
        try:
            steps = scenario_runs._load_steps(conn, rid)
            extracted, dmeta = scenario_review._extract_run_findings(defn, steps)
            self.assertEqual(dmeta["disproved"], 2)
            self.assertEqual(dmeta["candidates"], 3)
            active = [f for f in extracted if f["status"] != "disproved"]
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["title"], "Auth bug one")
        finally:
            conn.close()

    # ---- C7: asymmetric parallel branches (sweep_a -> critic_a + terminal sweep_b) ----

    def test_c7_asymmetric_parallel_branches_no_vote_inflation(self):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "asym-branches-r8",
            "title": "Asymmetric branches",
            "tags": ["review"],
            "steps": [
                {"id": "sweep_a", "type": "instruction", "title": "Sweep A", "needs": [], "params": {"text": "A"}},
                {"id": "sweep_b", "type": "instruction", "title": "Sweep B", "needs": [], "params": {"text": "B"}},
                {"id": "critic_a", "type": "instruction", "title": "Critic A", "needs": ["sweep_a"], "params": {"text": "CA"}},
            ],
        }
        _apply_def(self.cli, defn)
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "asym-branches-r8", "--project", "svc")["run_id"]
        finding = {"file": "src/auth.py", "line": 2, "severity": "P1", "title": "Missing null guard", "evidence": "Line 2 dereferences user"}
        for sid, data in [
            ("sweep_a", {"findings": [finding]}),
            ("sweep_b", {"findings": [finding]}),
            ("critic_a", {"findings": [finding], "disproved": []}),
        ]:
            self.cli("scenario", "claim", rid, sid, "--agent", "claude")
            self.cli("scenario", "report", rid, sid, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": sid, "data": data}))

        conn = memory.connect(self.db)
        try:
            steps = scenario_runs._load_steps(conn, rid)
            extracted, _ = scenario_review._extract_run_findings(defn, steps)
            self.assertEqual(len(extracted), 1)
            item = extracted[0]
            self.assertEqual(set(item["corroborated_by"]), {"sweep_a", "sweep_b"})
            self.assertEqual(set(item["source_steps"]), {"sweep_a", "sweep_b", "critic_a"})
            self.assertEqual(item["severity_votes"], {"P1": 2})
        finally:
            conn.close()

    # ---- F-09: skip_step synthesizes downstream template context without writing result_json ----

    def test_f09_skip_step_synthesizes_context_keeps_result_json_empty(self):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "skip-ctx-r8",
            "title": "Skip context",
            "steps": [
                {"id": "tests", "type": "command", "title": "Tests", "needs": [], "params": {"command": "pytest"}},
                {
                    "id": "ready_gate",
                    "type": "gate",
                    "title": "Ship?",
                    "needs": ["tests"],
                    "params": {"question": "Tests: {{steps.tests.summary}}. Proceed?", "options": ["Yes", "No"]},
                },
            ],
        }
        _apply_def(self.cli, defn)
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "skip-ctx-r8", "--project", "svc")["run_id"]
        self.cli("scenario", "skip", rid, "tests", "--reason", "Already green in CI")

        conn = memory.connect(self.db)
        try:
            row = conn.execute(
                "SELECT status, result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'tests'",
                (rid,),
            ).fetchone()
            self.assertEqual(row["status"], "skipped")
            self.assertIsNone(row["result_json"])
        finally:
            conn.close()

        nxt = self.cli("scenario", "next", rid, "--claim", "--agent", "claude")
        self.assertEqual(nxt["step"]["key"], "ready_gate")
        self.assertEqual(nxt["step"]["status"], "waiting_human")
        self.assertIn("skipped: Already green in CI", nxt["step"]["question"])

    # ---- F-10: scenario status --findings + unmatched_finding_ids feedback warning ----

    def test_f10_status_findings_and_feedback_unmatched_warning(self):
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "pre-commit-review", "--project", "svc")["run_id"]
        nxt = self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim", "--agent", "claude")
        self.assertEqual(nxt["step"]["key"], "diff_check")
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", rid, "diff_check", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Found 1 bug",
                "data": {
                    "findings": [{
                        "file": "src/auth.py",
                        "line": 2,
                        "severity": "P1",
                        "title": "Auth check defect",
                        "evidence": "Line 2 returns False early when user is None",
                    }]
                },
            }),
        )

        st_default = self.cli("scenario", "status", rid)
        self.assertNotIn("findings", st_default)

        st_with = self.cli("scenario", "status", rid, "--findings")
        self.assertEqual(len(st_with["findings"]), 1)
        fid = st_with["findings"][0]["finding_id"]
        self.assertTrue(fid.startswith("f:"), fid)
        self.assertIsNone(st_with["findings"][0]["verdict"])

        # Unknown finding_id does not fail, but warns via unmatched_finding_ids
        fb_unknown = self.cli("scenario", "feedback", rid, "--finding", "f:deadbeef0000", "--verdict", "false_positive")
        self.assertEqual(fb_unknown.get("unmatched_finding_ids"), ["f:deadbeef0000"])

        # Real finding_id records cleanly without unmatched warning
        fb_real = self.cli("scenario", "feedback", rid, "--finding", fid, "--verdict", "actionable_bug", "--resolution", "fixed")
        self.assertNotIn("unmatched_finding_ids", fb_real)

        st_after = self.cli("scenario", "status", rid, "--findings")
        self.assertEqual(st_after["findings"][0]["verdict"], "actionable_bug")
        self.assertEqual(st_after["findings"][0]["resolution"], "fixed")

    # ---- F-11: eval findings_grounded verifies pinned head_rev + eval fork inherits revs ----

    def test_f11_eval_findings_grounded_verifies_head_rev_and_fork_inherits(self):
        base_rev = self.git_rev()
        legacy = self.repo / "src" / "legacy.py"
        legacy.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/legacy.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add legacy"], cwd=self.repo, check=True)
        head_rev = self.git_rev()

        # Delete src/legacy.py in a subsequent commit so live working tree lacks it completely!
        legacy.unlink()
        subprocess.run(["git", "add", "-u"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "remove legacy"], cwd=self.repo, check=True)
        self.assertFalse(legacy.exists())

        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "eval-grounded-r8",
            "title": "Eval grounded",
            "tags": ["review"],
            "steps": [
                {
                    "id": "scan",
                    "type": "instruction",
                    "title": "Scan",
                    "needs": [],
                    "params": {"text": "Scan"},
                    "outputs": {"data": {"findings": {"type": "list", "required": True}}},
                    "checks": [{"kind": "findings_grounded", "path": "findings"}],
                },
                {"id": "summarize", "type": "instruction", "title": "Summarize", "needs": ["scan"], "params": {"text": "Sum"}},
            ],
        }
        _apply_def(self.cli, defn)
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps({
            "id": "legacy-case",
            "title": "Legacy bug",
            "project_id": "svc",
            "base_rev": base_rev,
            "head_rev": head_rev,
            "commit_time": "2026-11-20T00:00:00Z",
            "expected_bugs": [{"id": "b1", "file": "src/legacy.py", "line_range": [14, 16], "description": "Bug at line 15"}],
        }))

        rid = self.cli("--project-path", str(self.repo), "scenario", "eval", "eval-grounded-r8", "--case", "legacy-case")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim", "--agent", "claude")

        # Line 99 exceeds head_rev's 20-line file -> rejected
        bad_rep = self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", rid, "scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Out of bounds",
                "data": {"findings": [{"file": "src/legacy.py", "line": 99, "severity": "P1", "title": "Bad line", "evidence": "Line 99 does not exist in legacy.py"}]},
            }),
        )
        self.assertEqual(bad_rep["status"], "rejected")

        # Line 15 exists in head_rev blob even though file is deleted from worktree -> accepted!
        good_rep = self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", rid, "scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Found legacy bug",
                "data": {"findings": [{"file": "src/legacy.py", "line": 15, "severity": "P1", "title": "Legacy defect", "evidence": "Line 15 assigns line_15 = 15 without guard"}]},
            }),
        )
        self.assertEqual(good_rep["status"], "accepted")

        # Forking the eval run inherits base_rev/head_rev/case_id/memory_mode/commit_time and exposes them in status
        forked = self.cli("scenario", "fork", rid, "--from", "summarize")
        st_fork = self.cli("scenario", "status", forked["run_id"])
        self.assertEqual(st_fork["run_kind"], "eval")
        self.assertEqual(st_fork["parent_run_id"], rid)
        self.assertEqual(st_fork["fork_from"], "summarize")
        self.assertEqual(st_fork["case_id"], "legacy-case")
        self.assertEqual(st_fork["memory_mode"], "clean")
        self.assertEqual(st_fork["base_rev"], base_rev)
        self.assertEqual(st_fork["head_rev"], head_rev)

    # ---- F-13: fork memory.record unconditionally namespaces custom entry_id ----

    def test_f13_fork_memory_record_unconditionally_namespaces_custom_entry_id(self):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "fork-rec-r8",
            "title": "Fork record",
            "steps": [
                {"id": "prep", "type": "instruction", "title": "Prep", "needs": [], "params": {"text": "Prep"}},
                {"id": "review", "type": "instruction", "title": "Review", "needs": ["prep"], "params": {"text": "Review"}},
                {
                    "id": "save",
                    "type": "memory.record",
                    "title": "Save decision",
                    "needs": ["review"],
                    "params": {
                        "entry_id": "decision:custom-r8-target",
                        "kind": "decision",
                        "title": "Custom target",
                        "summary": "Result: {{steps.review.summary}}",
                        "knowledge_state": "confirmed",
                    },
                },
            ],
        }
        _apply_def(self.cli, defn)
        prod_rid = self.cli("--project-path", str(self.repo), "scenario", "run", "fork-rec-r8", "--project", "svc")["run_id"]
        self.cli("scenario", "next", prod_rid, "--claim", "--agent", "claude")
        self.cli("scenario", "report", prod_rid, "prep", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "prep ok", "data": {}}))

        # Fork from `review` BEFORE prod completes `review` (so `save` has not run on prod yet)
        fork_rid = self.cli("scenario", "fork", prod_rid, "--from", "review")["run_id"]
        self.cli("scenario", "next", fork_rid, "--claim", "--agent", "claude")
        self.cli("scenario", "report", fork_rid, "review", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "fork review ok", "data": {}}))

        conn = memory.connect(self.db)
        try:
            # Custom entry_id must NOT be squatted by the fork!
            direct = conn.execute("SELECT id, knowledge_state FROM entries WHERE id = 'decision:custom-r8-target'").fetchone()
            self.assertIsNone(direct)
            expected_fork_eid = f"decision:scenario-{fork_rid}-save"
            forked_row = conn.execute(
                "SELECT id, knowledge_state FROM entries WHERE id = ?", (expected_fork_eid,)
            ).fetchone()
            self.assertIsNotNone(forked_row)
            self.assertEqual(forked_row["knowledge_state"], "hypothesis")
        finally:
            conn.close()

        # Now prod completes `review` -> auto-runs `save` and creates the real custom entry_id as confirmed!
        self.cli("scenario", "next", prod_rid, "--claim", "--agent", "claude")
        self.cli("scenario", "report", prod_rid, "review", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "prod review ok", "data": {}}))
        conn = memory.connect(self.db)
        try:
            real_row = conn.execute("SELECT id, knowledge_state FROM entries WHERE id = 'decision:custom-r8-target'").fetchone()
            self.assertIsNotNone(real_row)
            self.assertEqual(real_row["knowledge_state"], "confirmed")
        finally:
            conn.close()

    # ---- F-14 & F-18: built-in template prompt & learning wiring ----

    def test_f14_and_f18_builtin_templates_wired(self):
        tpl_dir = ROOT / "src" / "richi" / "scenario_templates"
        review = json.loads((tpl_dir / "review.json").read_text(encoding="utf-8"))
        ctx = next(s for s in review["steps"] if s["id"] == "context")
        self.assertTrue(ctx["params"].get("include_learnings"))

        bug_hunt = json.loads((tpl_dir / "bug-hunt.json").read_text(encoding="utf-8"))
        disprove = next(s for s in bug_hunt["steps"] if s["id"] == "disprove")
        self.assertIn("{{steps.context.summary}}", disprove["params"]["text"])

    # ---- F-17b: project_path_warning on findings_grounded-only step ----

    def test_f17b_project_path_warning_on_findings_grounded_claim(self):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "fg-warn-r8",
            "title": "FG warning",
            "steps": [{
                "id": "scan",
                "type": "instruction",
                "title": "Scan",
                "needs": [],
                "params": {"text": "Scan"},
                "outputs": {"data": {"findings": {"type": "list", "required": True}}},
                "checks": [{"kind": "findings_grounded", "path": "findings"}],
            }],
        }
        _apply_def(self.cli, defn)
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "fg-warn-r8", "--project", "svc")["run_id"]
        nxt_no_pp = self.cli("scenario", "next", rid, "--claim", "--agent", "claude")
        self.assertIn("project_path_warning", nxt_no_pp["step"])
        self.cli("scenario", "release", rid, "scan")

        cl_no_pp = self.cli("scenario", "claim", rid, "scan", "--agent", "claude")
        self.assertIn("project_path_warning", cl_no_pp["step"])
        self.cli("scenario", "release", rid, "scan")

        cl_with_pp = self.cli("--project-path", str(self.repo), "scenario", "claim", rid, "scan", "--agent", "claude")
        self.assertNotIn("project_path_warning", cl_with_pp["step"])

    # ---- F-19: pre_compact --project-path + waiting_human answer command + _now_iso format ----

    def test_f19_pre_compact_and_now_iso(self):
        self.assertRegex(scenario_hooks._now_iso(memory), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")

        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "pre-commit-review", "--project", "svc")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim", "--agent", "claude")

        # While diff_check is claimed: pre-compact includes --project-path and next --claim
        pc1 = self.cli("--project-path", str(self.repo), "scenario", "hook", "pre-compact")
        self.assertIn("--project-path", pc1["handoff_summary"])
        self.assertIn("scenario next", pc1["handoff_summary"])

        # Complete diff_check and advance to waiting_human gate `decision`
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", rid, "diff_check", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean diff", "data": {"findings": []}}),
        )
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim", "--agent", "claude")
        pc2 = self.cli("--project-path", str(self.repo), "scenario", "hook", "pre-compact")
        self.assertIn("--project-path", pc2["handoff_summary"])
        self.assertIn(f"scenario answer {rid} decision", pc2["handoff_summary"])
        self.assertNotIn("next " + rid + " --claim", pc2["handoff_summary"])

    # ---- C5, C9, C10, F-15, F-16, F-17a, F-21: JS pure logic & UI contracts ----

    def test_js_r8_and_usecase_contracts_and_path_parser(self):
        scenarios_js = (ROOT / "src" / "richi" / "map_assets" / "scenarios.js").read_text(encoding="utf-8")
        core_js = (ROOT / "src" / "richi" / "map_assets" / "core.js").read_text(encoding="utf-8")
        rules_js = (ROOT / "src" / "richi" / "map_assets" / "rules.js").read_text(encoding="utf-8")

        # C5: checks textarea <-> quick-check checkboxes live sync
        self.assertIn("const syncQuickChecks=()=>{", scenarios_js)
        self.assertIn("if(onUpdate)onUpdate();", scenarios_js)
        self.assertIn("'checks','[{\"kind\": \"findings_grounded\", \"path\": \"findings\"}]',syncQuickChecks", scenarios_js)

        # C9: empty multiselect default [] preserved in BOTH normalizeDraft and extraIn handler
        self.assertEqual(scenarios_js.count("if(kept.length||spec.default.length===0)"), 2)

        # F-15: post-FP inline remember-pattern banner
        self.assertIn("lastFpFinding:null", scenarios_js)
        self.assertIn("Запомнить FP-паттерн (CLI)", scenarios_js)

        # F-16: Review Hub query filter + #project-filter sync
        self.assertIn("findingMatchesQuery", scenarios_js)
        self.assertIn("loadScenarioReview(nextProj)", core_js)

        # F-17a: Run modal notes --project-path for repo-bound checks
        self.assertIn("--project-path", scenarios_js)

        # F-21: Rules datalist has all 18 built-in templates + lazy load + rule.scenario search
        for tid in (
            "baseline-check", "block-context-preflight", "block-evidence-anchor",
            "block-grounded-review", "block-human-signoff", "bug-hunt", "deep-review",
            "engineering-research", "feature-development", "incident-triage",
            "knowledge-curation", "knowledge-validation", "onboarding",
            "pre-commit-review", "project-onboarding", "release-notes",
            "review", "workspace-hygiene",
        ):
            self.assertIn(f"'{tid}'", rules_js)
        self.assertIn("rule.id,rule.title,rule.text,rule.scenario", rules_js)
        self.assertIn("const ruleScnList=$('rule-scenarios-list')", scenarios_js)

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        m = re.search(r"// scenarios-pure: begin\..*?// scenarios-pure: end\.", scenarios_js, re.S)
        self.assertIsNotNone(m)
        pure_src = m.group(0)
        node_test = pure_src + r"""
const assert = (cond, msg) => { if (!cond) throw new Error(msg || 'assertion failed'); };

// C10: bracket and whitespace path parsing
const t1 = scenarioParseTokens('{{steps.scan["summary"]}}');
assert(t1.length === 1 && t1[0].root === 'steps' && t1[0].target === 'scan' && t1[0].field === 'summary' && t1[0].topField === 'summary', 'bracket step field');

const t2 = scenarioParseTokens('{{inputs["api_key"]}}');
assert(t2.length === 1 && t2[0].root === 'inputs' && t2[0].target === 'api_key', 'bracket input key');

const t3 = scenarioParseTokens('{{inputs . branch}}');
assert(t3.length === 1 && t3[0].root === 'inputs' && t3[0].target === 'branch' && t3[0].normPath === 'inputs.branch', 'spaced dot path');

const t4 = scenarioParseTokens('{{project . id}}');
assert(t4.length === 1 && t4[0].normPath === 'project.id', 'spaced context path');

const t5 = scenarioParseTokens('{{steps.mat["data.foo"]}}');
assert(t5.length === 1 && t5[0].topField === 'data.foo', 'quoted dot stays intact in topField');

// Lint catches undeclared bracket input & invalid matrix gate field
const lint = scenarioLintDraft({
  id: 'lint-r8',
  title: 'Lint R8',
  inputs: { secret_tok: { type: 'secret' } },
  steps: [
    { id: 'mat', type: 'gate', title: 'Gate', needs: [], matrix: { k: ['a'] }, params: { question: 'Q', options: ['Yes'] } },
    { id: 's2', type: 'instruction', title: 'Use', needs: ['mat'], params: { text: '{{inputs["missing_key"]}} {{steps.mat["data.foo"]}}' } },
  ],
});
assert(!lint.ok, 'lint must fail');
const msgs = lint.issues.map(x => x.message).join('\n');
assert(msgs.includes('missing_key'), 'undeclared bracket input caught: ' + msgs);
assert(msgs.includes('data.foo'), 'matrix gate invalid quoted-dot field caught: ' + msgs);
console.log('NODE_R8_OK');
"""
        proc = subprocess.run([node, "-"], input=node_test, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("NODE_R8_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
