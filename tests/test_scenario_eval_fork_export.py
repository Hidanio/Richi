"""Phase 3 tests: 5 daily templates, DAG fork (pin data), Git export/import with --trust-sha256, and Golden Eval."""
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

from richi import memory, scenario_format, scenarios


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


class ScenarioPhase3Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-phase3-")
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
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=self.repo, check=True)
        self.base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        (self.repo / "src" / "pay.py").write_text(
            "def charge_wallet(balance, amount):\n"
            "    if amount < 0:\n"
            "        return balance\n"
            "    return balance - amount\n"
            "\n\n\n\n\n\n\n\n\n\n"
            "def format_currency(amount):\n"
            "    return f'${amount}'\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "head"], cwd=self.repo, check=True)
        self.head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Svc")

    def cli(self, *args, chat="claude:chat-p3", stdin_text=None, ok=True):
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
        stripped = raw.strip()
        if stripped.startswith("{"):
            payload = json.loads(stripped)
        else:
            json_line = next((line.strip() for line in reversed(raw.splitlines()) if line.strip().startswith("{")), "")
            payload = json.loads(json_line) if json_line else {"raw": raw}
        if ok:
            self.assertEqual(code, 0, raw)
        else:
            self.assertNotEqual(code, 0, raw)
        return payload

    def test_all_builtin_templates_validate(self):
        templates = scenarios.builtin_templates()
        expected = {
            "review", "deep-review", "bug-hunt",
            "feature-development", "incident-triage", "engineering-research", "release-notes",
            "block-context-preflight", "block-grounded-review", "block-evidence-anchor",
        }
        self.assertTrue(expected.issubset(set(templates)))
        for tid in expected:
            norm = scenario_format.normalize(templates[tid]["definition"])
            self.assertEqual(norm["id"], tid)

    def test_dag_fork_freezes_ancestors_and_isolates_fork_run(self):
        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "fork-demo", "title": "Fork Demo",
            "steps": [
                {"id": "step_a", "type": "instruction", "title": "Step A", "needs": [], "params": {"text": "A"}},
                {"id": "step_b", "type": "instruction", "title": "Step B", "needs": ["step_a"], "params": {"text": "B"}},
                {"id": "step_c", "type": "memory.record", "title": "Record C", "needs": ["step_b"],
                 "params": {"kind": "decision", "title": "Result {{run.id}}", "summary": "{{steps.step_b.summary}}", "knowledge_state": "confirmed"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))

        r1 = self.cli("--project-path", str(self.repo), "scenario", "run", "fork-demo")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r1, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", r1, "step_a", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "A-done"}))
        self.cli("--project-path", str(self.repo), "scenario", "next", r1, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", r1, "step_b", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "B-v1"}))

        # Dry-run preview
        prev = self.cli("--project-path", str(self.repo), "scenario", "fork", r1, "--from", "step_b", "--dry-run")
        self.assertEqual(prev["frozen_steps"], ["step_a"])
        self.assertEqual(prev["recompute_steps"], ["step_b", "step_c"])

        # Actual fork -> step_a is frozen done, step_b is ready, run_kind='fork'
        forked = self.cli("--project-path", str(self.repo), "scenario", "fork", r1, "--from", "step_b")
        f_id = forked["run_id"]
        self.assertEqual(forked["run_kind"], "fork")
        by_id = {s["id"]: s for s in forked["steps"]}
        self.assertEqual(by_id["step_a"]["status"], "done")
        self.assertEqual(by_id["step_a"]["summary"], "A-done")
        self.assertEqual(by_id["step_b"]["status"], "ready")

        # Complete fork: memory.record MUST be downgraded to hypothesis!
        self.cli("--project-path", str(self.repo), "scenario", "next", f_id, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", f_id, "step_b", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "B-v2"}))
        entry_id = f"decision:scenario-{f_id}-step_c"
        got = self.cli("entry", "get", entry_id)
        self.assertEqual(got["knowledge_state"], "hypothesis")

        # Fork run is excluded from prod stats and refused as baseline
        self.cli("--project-path", str(self.repo), "scenario", "baseline", f_id, ok=False)
        prod_stats = self.cli("--project-path", str(self.repo), "scenario", "stats", "--scenario", "fork-demo")
        self.assertEqual(prod_stats["total_runs"], 1)

    def test_export_and_trust_bound_import(self):
        # Export a built-in template with memory.record (requires trust!)
        out_file = self.root / "feature-development.json"
        exp = self.cli("scenario", "export", "feature-development", "--builtin", "--out", str(out_file))
        sha = exp["sha256"]
        self.assertTrue(exp["security_summary"]["requires_trust"])
        self.assertTrue(out_file.is_file())

        # First import without --trust-sha256 -> exits non-zero with trust_required without saving
        imp1 = self.cli("--project-path", str(self.repo), "scenario", "import", str(out_file), ok=False)
        self.assertEqual(imp1["code"], "trust_required")
        self.assertEqual(imp1["status"], "trust_required")
        self.assertEqual(imp1["sha256"], sha)

        # Wrong digest -> rejected
        self.cli("--project-path", str(self.repo), "scenario", "import", str(out_file), "--trust-sha256", "deadbeef", ok=False)

        # Exact digest -> accepted and saved!
        imp2 = self.cli("--project-path", str(self.repo), "scenario", "import", str(out_file), "--trust-sha256", sha)
        self.assertEqual(imp2["status"], "created")
        self.assertEqual(imp2["sha256"], sha)

    def _save_case(self):
        case = {
            "id": "historical-review", "project_id": "svc", "base_rev": self.base_sha, "head_rev": self.head_sha,
            "expected_bugs": [{"id": "pay", "file": "src/pay.py", "line_range": [3, 4]}],
        }
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case))
        return case

    def test_eval_pins_git_inputs_and_preserves_user_parameters(self):
        case = self._save_case()
        definition = {
            "format": "richi-scenario", "format_version": 1, "id": "input-roles", "title": "Input roles",
            "inputs": {
                "base": {"type": "string"}, "branch": {"type": "text"},
                "target": {"type": "string", "eval_role": "input"},
                "commits": {"type": "text", "eval_role": "range"},
            },
            "steps": [{"id": "review", "type": "instruction", "params": {
                "text": "{{inputs.base}} to {{inputs.branch}}, range {{inputs.commits}}, on {{inputs.target}}",
            }}, {"id": "finish", "type": "instruction", "needs": ["review"], "params": {"text": "Finish"}}],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")
        args = (*prefix, "eval", "input-roles", "--case", case["id"])
        span = self.base_sha + "..." + self.head_sha
        for keys in (("--input", "branch=" + self.base_sha), ("--inputs-json", "-")):
            error = self.cli(*args, *keys, stdin_text=json.dumps({"commits": "HEAD"}), ok=False)
            self.assertEqual(error["code"], "invalid_input")
        run = self.cli(*args, "--input", "target=billing", "--input", "commits=" + span)
        claim = self.cli(*prefix, "next", run["run_id"], "--claim")
        self.assertEqual(claim["step"]["text"], f"{self.base_sha} to {self.head_sha}, range {span}, on billing")
        # A previously created run can carry inconsistent inputs even when its metadata has the right pair.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE scenario_runs SET inputs_json=json_set(inputs_json, '$.branch', ?) WHERE id=?",
                         (self.base_sha, run["run_id"]))
        self.assertEqual(self.cli(*args, "--score", run["run_id"], ok=False)["code"], "invalid_input")

        # A newer definition can remove that input, but it cannot legitimize a frozen result produced with it.
        self.cli(*prefix, "report", run["run_id"], "review", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Reviewed"}))
        del definition["inputs"]["branch"]
        definition["steps"][0]["params"]["text"] = "Review {{inputs.commits}}"
        updated_at = self.cli("scenario", "show", "input-roles", "--project", "svc")["updated_at"]
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "scope": "project", "project": "svc", "id": "input-roles",
            "expected_updated_at": updated_at, "definition": definition}))
        for flags in ([], ["--dry-run"]):
            rejected = self.cli(*prefix, "fork", run["run_id"], "--from", "finish", "--use-latest", *flags, ok=False)
            self.assertEqual(rejected["code"], "invalid_input")
        rebuilt = self.cli(*prefix, "fork", run["run_id"], "--from", "review", "--use-latest")
        self.assertEqual(self.cli(*args, "--score", rebuilt["run_id"])["result"]["head_rev"], self.head_sha)

    def test_deep_review_gives_each_reviewer_the_golden_range(self):
        case = self._save_case()
        prefix = ("--project-path", str(self.repo), "scenario")
        args = (*prefix, "eval", "deep-review", "--case", case["id"])
        target = self.base_sha + "..." + self.head_sha
        (self.repo / "src" / "pay.py").write_text("def fixed():\n    return True\n", encoding="utf-8")
        prod = self.cli(*prefix, "run", "deep-review")["run_id"]
        self.assertIn("current branch or working-tree changes", self.cli(*prefix, "next", prod)["step"]["text"])
        modern = self.cli(*args)["run_id"]
        for _ in range(9):
            step = self.cli(*prefix, "next", modern, "--claim")["step"]
            self.assertIn(target, step["text"])
            self.assertNotIn("working-tree changes", step["text"])
            report = {"status": "done", "summary": "Inspected the specified commits."}
            if step["key"] == "code_critic":
                # An intermediate critic disproof that the final debate later overturns.
                report["data"] = {"disproved": [
                    {"file": "src/pay.py", "line": 3, "severity": "P1", "title": "Payment guard", "evidence": "Initial doubt"}
                ]}
            elif step["key"] == "agent_debates":
                self.assertEqual(step["type"], "storage")
                report["data"] = {"findings": [
                    {"file": "src/pay.py", "line": 3, "severity": "P1", "title": "Payment guard",
                     "evidence": "Confirmed in debate", "status": "confirmed"},
                    {"file": "src/pay.py", "line": 1, "severity": "nit", "title": "Header style",
                     "evidence": "Refuted in debate", "status": "disproved"},
                ]}
            self.cli(*prefix, "report", modern, step["key"], "--json", "-", stdin_text=json.dumps(report))
        scored = self.cli(*args, "--score", modern)["result"]
        self.assertNotIn("target_notice", scored)
        self.assertEqual(scored["recall"], 1.0)
        status_payload = self.cli(*prefix, "status", modern, "--findings")
        reconciled = status_payload["findings"]
        self.assertEqual([(item["file"], item["line"], item["status"]) for item in reconciled],
                         [("src/pay.py", 3, "confirmed"), ("src/pay.py", 1, "disproved")])
        from richi import scenario_findings, scenario_steps
        with closing(memory.connect(self.db)) as conn:
            defn = scenarios.builtin_templates()["deep-review"]["definition"]
            _, modern_meta = scenario_findings._extract_run_findings(defn, scenario_steps._load_steps(conn, modern))
        self.assertEqual(
            modern_meta,
            {"has_disprove": True, "candidates": 2, "disproved": 1, "has_final_step": True, "has_emitting_step": True},
        )

        # Pure Stage 9 overturn (with 0 Stage 9 disproofs) and zero-disproof Stage 9 runs keep accurate findings_meta.
        overturn_only = self.cli(*args)["run_id"]
        for _ in range(9):
            step = self.cli(*prefix, "next", overturn_only, "--claim")["step"]
            rep = {"status": "done", "summary": "Checked."}
            if step["key"] == "code_critic":
                rep["data"] = {
                    "findings": [{"file": "src/pay.py", "line": 2, "severity": "P1", "title": "First payment check",
                                  "evidence": "Kept by critic"}],
                    "disproved": [{"file": "src/pay.py", "line": 3, "severity": "P1", "title": "Second payment check",
                                   "evidence": "Doubtful in critic"}],
                }
            elif step["key"] == "agent_debates":
                rep["data"] = {"findings": [
                    {"file": "src/pay.py", "line": 2, "severity": "P1", "title": "First payment check",
                     "evidence": "Confirmed", "status": "confirmed"},
                    {"file": "src/pay.py", "line": 3, "severity": "P1", "title": "Second payment check",
                     "evidence": "Overturned to confirmed", "status": "confirmed"},
                ]}
            self.cli(*prefix, "report", overturn_only, step["key"], "--json", "-", stdin_text=json.dumps(rep))
        overturned_status = self.cli(*prefix, "status", overturn_only, "--findings")
        self.assertTrue(all(item["status"] == "confirmed" for item in overturned_status["findings"]))
        with closing(memory.connect(self.db)) as conn:
            _, ov_meta = scenario_findings._extract_run_findings(defn, scenario_steps._load_steps(conn, overturn_only))
        self.assertEqual(ov_meta["has_disprove"], True)
        self.assertEqual(ov_meta["disproved"], 0)
        self.assertGreaterEqual(ov_meta["candidates"], 1)

        # A legacy run completed its initial self-review before target binding was available.
        with closing(memory.connect(self.db)) as conn, conn:
            row = conn.execute("SELECT definition_json FROM scenario_runs WHERE id=?", (modern,)).fetchone()
            old = json.loads(row[0])
            default_target = old["inputs"].pop("target")["default"]
            for step in old["steps"]:
                text = step["params"]["text"].replace("Review target: {{inputs.target}}. ", "")
                step["params"]["text"] = text.replace("{{inputs.target}}", default_target)
            conn.execute("UPDATE scenario_runs SET definition_json=?, inputs_json='{}' WHERE id=?",
                         (json.dumps(old), modern))
            from richi import scenario_eval, scenario_runs, scenario_steps
            run_row = conn.execute("SELECT * FROM scenario_runs WHERE id=?", (modern,)).fetchone()
            step_rows = scenario_steps._load_steps(conn, modern)
            latest_def = scenarios.builtin_templates()["deep-review"]["definition"]
            old_by_id = {s["id"]: s for s in old["steps"]}
            new_by_id = {s["id"]: s for s in latest_def["steps"]}
            ctxs = (
                {"inputs": {}, "definition": old, "definitions": old_by_id, "run_row": run_row,
                 "steps": scenario_runs._build_steps_context(step_rows, old)},
                {"inputs": {"target": target}, "definition": latest_def, "definitions": new_by_id,
                 "run_row": dict(run_row, scope="builtin"),
                 "steps": scenario_runs._build_steps_context(step_rows, latest_def)},
            )
            deb_rows = [r for r in step_rows if r["step_id"] == "agent_debates"]
            self.assertIsNone(
                scenario_eval._frozen_contract_error(new_by_id["agent_debates"], old_by_id["agent_debates"], deb_rows, ctxs)
            )
        copied = self.cli(*prefix, "fork", modern, "--from", "independent_review", "--use-latest")
        self.assertIn("self_review", copied["frozen_steps"])
        notice = self.cli(*args, "--score", copied["run_id"])["result"]["target_notice"]
        self.assertIn("self_review", notice)
        self.assertNotIn("independent_review", notice)
        rebuilt = self.cli(*prefix, "fork", copied["run_id"], "--from", "self_review")["run_id"]
        self.assertNotIn("self_review", self.cli(*args, "--score", rebuilt)["result"].get("target_notice", ""))
        legacy = self.cli(*prefix, "fork", modern, "--from", "self_review")["run_id"]
        seen_keys = []
        while True:
            nxt = self.cli(*prefix, "next", legacy, "--claim")
            if nxt["step"] is None:
                self.assertEqual(nxt["run_status"], "done")
                break
            legacy_step = nxt["step"]
            seen_keys.append((legacy_step["key"], legacy_step["type"]))
            self.assertIn(target, legacy_step["text"])
            self.assertNotIn("working-tree changes", legacy_step["text"])
            self.cli(*prefix, "report", legacy, legacy_step["key"], "--json", "-",
                     stdin_text=json.dumps({"status": "done", "summary": "Inspected legacy target."}))
        self.assertIn(("agent_debates", "storage"), seen_keys)

    def test_embedded_review_and_measurement_targets(self):
        case = self._save_case()
        prefix = ("--project-path", str(self.repo), "scenario")
        span = self.base_sha + "..." + self.head_sha
        definition = {
            "format": "richi-scenario", "format_version": 1, "id": "review-suite", "title": "Review suite",
            "inputs": {"suite": {"type": "string", "default": "Billing endpoint"}},
            "steps": [
                {"id": "review", "type": "scenario", "needs": [],
                 "params": {"scope": "builtin", "scenario": "deep-review"}},
                {"id": "measure", "type": "scenario", "needs": [],
                 "params": {"scope": "builtin", "scenario": "engineering-research", "inputs": {"question": "{{inputs.suite}}", "effort": "baseline_only"}}},
            ],
        }
        saved = self.cli(*prefix, "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "project", "project": "svc", "definition": definition}))
        args = (*prefix, "eval", "review-suite", "--case", case["id"])
        rid = self.cli(*args)["run_id"]
        for key, target in (("review__self_review", span), ("measure__run_experiment", "Billing endpoint")):
            self.assertIn(target, self.cli(*prefix, "next", rid, "--step", key)["step"]["text"])
        prod = self.cli(*prefix, "run", "review-suite")["run_id"]
        self.assertIn("working-tree", self.cli(*prefix, "next", prod, "--step", "review__self_review")["step"]["text"])

        # Older compilers expanded eval blocks using the same target bindings as production.
        self.cli(*prefix, "claim", rid, "review__self_review")
        self.cli(*prefix, "report", rid, "review__self_review", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Original review"}))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE scenario_runs SET definition_json=(SELECT definition_json FROM scenario_runs WHERE id=?) "
                         "WHERE id=?", (prod, rid))
        self.assertIn("review__self_review", self.cli(*args, "--score", rid)["result"]["target_notice"])
        pending = self.cli(*prefix, "claim", rid, "review__independent_review")
        self.assertEqual(pending["status"], "blocked")
        self.assertIn("no verified historical target", pending["reason"])
        fresh = self.cli(*prefix, "fork", rid, "--from", "review", "--use-latest")
        self.assertNotIn("target_notice", self.cli(*args, "--score", fresh["run_id"])["result"])
        self.assertIn(span, self.cli(*prefix, "next", fresh["run_id"], "--step", "review__self_review")["step"]["text"])

        # A supplied Git argument from the caller is checked before any child can be claimed.
        definition["steps"][0]["params"]["inputs"] = {"target": "{{inputs.suite}}"}
        self.cli(*prefix, "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "scope": "project", "project": "svc", "definition": definition,
            "expected_updated_at": saved["scenario"]["updated_at"]}))
        bad = self.cli(*args)
        review_step = next(s for s in bad["steps"] if s["id"] == "review__self_review")
        self.assertEqual(review_step["status"], "blocked")
        self.assertIn("golden case requires", review_step["reason"])
        good = self.cli(*args, "--input", "suite=" + span)
        self.assertIn(span, self.cli(*prefix, "next", good["run_id"], "--step", "review__self_review")["step"]["text"])

    def test_engineering_research_eval_keeps_the_measurement_question(self):
        case = self._save_case()
        prefix = ("--project-path", str(self.repo), "scenario")
        for value in ("core suite", "Billing endpoint"):
            run = self.cli(*prefix, "eval", "engineering-research", "--case", case["id"],
                           "--input", "effort=baseline_only", "--input", "question=" + value)
            self.assertEqual(run["inputs"]["question"], value)
            self.assertIn("'" + value + "'", self.cli(*prefix, "next", run["run_id"])["step"]["text"])
            self.assertEqual((run["base_rev"], run["head_rev"]), (self.base_sha, self.head_sha))

    def test_historical_claim_and_score_for_a_frozen_precommit_definition(self):
        case = self._save_case()
        prefix = ("--project-path", str(self.repo), "scenario")
        modern_args = (*prefix, "eval", "review", "--case", case["id"], "--input", "depth=fast")
        legacy_args = (*prefix, "eval", "pre-commit-review", "--case", case["id"])
        modern = self.cli(*modern_args)["run_id"]
        legacy = self.cli(*modern_args)["run_id"]
        with closing(sqlite3.connect(self.db)) as conn, conn:
            legacy_frozen = {
                "format": "richi-scenario", "format_version": 1, "id": "pre-commit-review",
                "title": "Pre-commit diff review", "tags": ["review", "pre-commit"], "inputs": {},
                "steps": [
                    {"id": "context", "type": "memory.brief", "title": "Brief", "needs": [],
                     "params": {"question": "current diff", "limit": 8}},
                    {"id": "diff_check", "type": "instruction", "title": "Inspect", "needs": ["context"],
                     "params": {"text": "Inspect the local git diff (staged and unstaged) in read-only mode."},
                     "outputs": {"data": {"findings": {"type": "list", "required": True}}},
                     "checks": [{"kind": "no_dirty_git", "mode": "unchanged"}, {"kind": "findings_grounded", "path": "findings"}]},
                    {"id": "decision", "type": "gate", "title": "Decision", "needs": ["diff_check"],
                     "params": {"question": "Proceed?", "options": ["commit_as_is", "fix_blockers"], "allow_comment": True}},
                ],
            }
            serialized = json.dumps(legacy_frozen)
            conn.execute(
                "UPDATE scenario_runs SET scenario_id='pre-commit-review', definition_json=?, inputs_json='{}' WHERE id=?",
                (serialized, legacy),
            )
            conn.execute("DELETE FROM scenario_steps WHERE run_id=? AND step_id != 'context'", (legacy,))
            conn.execute(
                "INSERT INTO scenario_steps(run_id, step_key, step_id, position, type, status, executor_role, attempts, rejections) "
                "VALUES (?, 'diff_check', 'diff_check', 1, 'instruction', 'ready', 'agent', 0, 0), "
                "(?, 'decision', 'decision', 2, 'gate', 'pending', 'human', 0, 0)",
                (legacy, legacy),
            )
        claim_leg = self.cli(*prefix, "claim", legacy, "diff_check")
        self.assertIn(self.base_sha + "..." + self.head_sha, claim_leg["step"]["text"])
        self.assertNotIn("staged and unstaged", claim_leg["step"]["text"])
        self.cli(*prefix, "report", legacy, "diff_check", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Reviewed", "data": {"findings": []}}))
        self.cli(*prefix, "answer", legacy, "decision", "commit_as_is")
        legacy_score = self.cli(*legacy_args, "--score", legacy)
        self.assertEqual(legacy_score["result"]["base_rev"], self.base_sha)

        claim_mod = self.cli(*prefix, "next", modern, "--claim")
        self.assertIn(self.base_sha + "..." + self.head_sha, claim_mod["step"]["text"])
        self.assertNotIn("staged and unstaged", claim_mod["step"]["text"])
        self.cli(*prefix, "report", modern, "fast_check", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Reviewed", "data": {"findings": []}}))
        self.cli(*prefix, "answer", modern, "decision", "approve_as_is")
        compared = self.cli(*prefix, "eval", "review", "--case", case["id"], "--score", modern, "--compare-run", legacy)
        self.assertEqual(compared["paired_bug_diff"]["delta_recall"], 0.0)
        self.assertEqual(compared["result"]["base_rev"], self.base_sha)
        self.assertEqual(compared["result"]["head_rev"], self.head_sha)
        self.assertIn("working-tree", compared["baseline_target_notice"])
        self.assertNotIn("target_notice", compared["result"])
        cached = self.cli(*prefix, "fork", legacy, "--from", "decision")["run_id"]
        self.assertIn("working-tree", self.cli(*legacy_args, "--score", cached)["result"]["target_notice"])
        self.assertEqual(self.cli(*prefix, "fork", legacy, "--from", "decision", "--use-latest", ok=False)["code"], "not_found")
        rerun = self.cli(*prefix, "fork", cached, "--from", "diff_check")["run_id"]
        self.assertIn(self.base_sha + "..." + self.head_sha, self.cli(*prefix, "next", rerun, "--claim")["step"]["text"])
        self.cli(*prefix, "report", rerun, "diff_check", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Reviewed pinned commits", "data": {"findings": []}}))
        self.cli(*prefix, "answer", rerun, "decision", "commit_as_is")
        finished = self.cli(*legacy_args, "--score", rerun)["result"]
        self.assertEqual(finished["run_status"], "done")
        self.assertIn("diff_check", finished["target_notice"])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT definition_json FROM scenario_runs WHERE id=?", (legacy,)).fetchone()[0],
                             serialized)

    def test_golden_eval_memory_isolation_and_paired_bug_diff(self):
        # Seed a project memory fact to verify memory_mode=clean hides it!
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "fact:leak-check", "kind": "fact", "title": "Auth token secret hint",
            "summary": "verify_token has a prefix bug", "project_ids": ["svc"],
            "knowledge_state": "confirmed", "sources": [{"reference": "src/auth.py"}],
            "expected_updated_at": None,
        }))

        # Add a fixed-commit golden case with 2 expected bugs and 1 known trap
        case = {
            "id": "auth-pay-golden",
            "title": "Auth + Pay golden benchmark",
            "project_id": "svc",
            "base_rev": self.base_sha,
            "head_rev": self.head_sha,
            "expected_bugs": [
                {"id": "bug-auth", "file": "src/auth.py", "line_range": [3, 4], "symbols": ["verify_token"], "description": "Weak prefix check"},
                {"id": "bug-pay", "file": "src/pay.py", "line_range": [2, 4], "symbols": ["charge_wallet"], "description": "Allows overdraft"},
            ],
            "known_traps": [
                {"id": "trap-empty", "file": "src/auth.py", "line_range": [2, 2], "symbols": ["token"], "description": "Intentional empty return"},
            ],
        }
        added = self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case))
        self.assertEqual(added["status"], "saved")
        listed = self.cli("scenario", "golden", "list", "--project", "svc")
        self.assertEqual(len(listed["cases"]), 1)

        # Eval Run 1 (clean mode): catches 1 bug + triggers 1 trap + 1 extra_unjudged
        ev1 = self.cli("--project-path", str(self.repo), "scenario", "eval", "review",
                       "--case", "auth-pay-golden", "--memory-mode", "clean", "--input", "depth=fast")
        r1 = ev1["run_id"]
        self.assertEqual(ev1["run_kind"], "eval")
        st1 = self.cli("--project-path", str(self.repo), "scenario", "status", r1)
        ctx1 = next(s for s in st1["steps"] if s["id"] == "context")
        self.assertIn("memory_mode=clean", ctx1["summary"])
        self.assertNotIn("fact:leak-check", ctx1["summary"])

        self.cli("--project-path", str(self.repo), "scenario", "next", r1, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", r1, "fast_check", "--json", "-",
                 stdin_text=json.dumps({
                     "status": "done", "summary": "Eval 1",
                     "data": {"findings": [
                         {"file": "src/auth.py", "line": 4, "severity": "P2", "title": "verify_token prefix", "evidence": "return token.startswith('ok_') is insecure"},
                         {"file": "src/auth.py", "line": 2, "severity": "nit", "title": "empty token check", "evidence": "if not token returns False"},
                         {"file": "src/pay.py", "line": 15, "severity": "nit", "title": "Missing docstring", "evidence": "def format_currency has no docstring at all"},
                     ]},
                 }))
        self.cli("--project-path", str(self.repo), "scenario", "answer", r1, "decision", "fix_blockers")

        score1 = self.cli("--project-path", str(self.repo), "scenario", "eval", "review",
                          "--case", "auth-pay-golden", "--score", r1)
        self.assertEqual(score1["result"]["recall"], 0.5)
        self.assertEqual(score1["result"]["traps_triggered_count"], 1)
        self.assertEqual(score1["result"]["extra_unjudged_count"], 1)

        # Eval Run 2: catches BOTH bugs and 0 traps -> Paired Bug Diff shows newly_caught=['bug-pay'], delta_recall=+0.5!
        ev2 = self.cli("--project-path", str(self.repo), "scenario", "eval", "review",
                       "--case", "auth-pay-golden", "--memory-mode", "clean", "--input", "depth=fast")
        r2 = ev2["run_id"]
        score_args = ("--project-path", str(self.repo), "scenario", "eval", "review",
                      "--case", "auth-pay-golden")
        incomplete = self.cli(*score_args, "--score", r2)["result"]
        paired = self.cli(*score_args, "--score", r1, "--compare-run", r2)
        self.assertEqual(paired["result"]["run_status"], "done")
        self.assertNotEqual(incomplete["run_status"], "done")
        self.assertEqual(paired["baseline_run_status"], incomplete["run_status"])
        self.assertEqual(paired["baseline_warning"], incomplete["warning"])
        self.assertIn("bug-auth", paired["paired_bug_diff"]["newly_caught"])
        self.cli("--project-path", str(self.repo), "scenario", "next", r2, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", r2, "fast_check", "--json", "-",
                 stdin_text=json.dumps({
                     "status": "done", "summary": "Eval 2",
                     "data": {"findings": [
                         {"file": "src/auth.py", "line": 4, "severity": "P0", "title": "verify_token bypass", "evidence": "return token.startswith('ok_') without hmac"},
                         {"file": "src/pay.py", "line": 4, "severity": "P1", "title": "Overdraft in charge_wallet", "evidence": "return balance - amount allows negative balance"},
                     ]},
                 }))
        self.cli("--project-path", str(self.repo), "scenario", "answer", r2, "decision", "fix_blockers")

        score2 = self.cli("--project-path", str(self.repo), "scenario", "eval", "review",
                          "--case", "auth-pay-golden", "--score", r2, "--compare-run", r1)
        self.assertEqual(score2["result"]["recall"], 1.0)
        self.assertEqual(score2["baseline_run_status"], "done")
        self.assertNotIn("baseline_warning", score2)
        diff = score2["paired_bug_diff"]
        self.assertEqual(diff["newly_caught"], ["bug-pay"])
        self.assertEqual(diff["regressed_missed"], [])
        self.assertEqual(diff["still_caught"], ["bug-auth"])
        self.assertEqual(diff["delta_recall"], 0.5)
        self.assertEqual(diff["delta_traps"], -1)

        reverse = self.cli("--project-path", str(self.repo), "scenario", "eval", "review",
                           "--case", case["id"], "--score", r1, "--compare-run", r2)["paired_bug_diff"]
        self.assertEqual(reverse["regressed_missed"], ["bug-pay"])
        self.assertEqual(reverse["still_missed"], [])
        self.assertEqual(reverse["delta_recall"], -0.5)

        prefix = ("--project-path", str(self.repo), "scenario")
        prod = self.cli(*prefix, "run", "review", "--input", "depth=fast")["run_id"]
        prod_step = self.cli(*prefix, "next", prod, "--claim")["step"]
        self.assertIn("staged and unstaged", prod_step["text"])
        self.assertNotIn(self.head_sha, prod_step["text"])
        prod_fork = self.cli(*prefix, "fork", prod, "--from", "fast_check")["run_id"]
        eval_fork = self.cli(*prefix, "fork", r2, "--from", "decision")["run_id"]
        self.cli(*prefix, "answer", eval_fork, "decision", "fix_blockers")
        score_args = (*prefix, "eval", "review", "--case", case["id"])
        for invalid in (prod, prod_fork):
            self.assertEqual(self.cli(*score_args, "--score", invalid, ok=False)["code"], "invalid_input")
            self.assertEqual(self.cli(*score_args, "--score", r1, "--compare-run", invalid, ok=False)["code"], "invalid_input")
        for current, previous in ((r2, eval_fork), (eval_fork, r2)):
            comparison = self.cli(*score_args, "--score", current, "--compare-run", previous)
            self.assertEqual(comparison["paired_bug_diff"]["delta_recall"], 0.0)
            self.assertEqual(comparison["paired_bug_diff"]["still_caught"], ["bug-auth", "bug-pay"])

        # Score always uses the current labels. Restoring those labels restores their digest and score.
        modified = dict(case, expected_bugs=case["expected_bugs"][1:])
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(modified))
        relabeled = self.cli(*score_args, "--score", r1)
        self.assertNotEqual(relabeled["labels_sha256"], score1["labels_sha256"])
        self.assertEqual(relabeled["result"]["recall"], 0.0)
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case))
        self.assertEqual(self.cli(*score_args, "--score", r1), score1)

        # Unscoped remove refuses to delete project-scoped golden case; explicit --project removes it cleanly
        err_rm = self.cli("scenario", "golden", "remove", "auth-pay-golden", ok=False)
        self.assertEqual(err_rm["code"], "project_mismatch")
        rm = self.cli("scenario", "golden", "remove", "auth-pay-golden", "--project", "svc")
        self.assertEqual(rm["status"], "removed")


if __name__ == "__main__":
    unittest.main()
