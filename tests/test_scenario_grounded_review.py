"""Phase 1 tests: no_dirty_git worktree fingerprint, findings_grounded I/O check, dedup/consensus, and review templates."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from richi import memory, scenario_findings, scenario_format, scenarios


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


class ScenarioGroundedReviewPhase1Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-phase1-")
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

    def cli(self, *args, chat="claude:chat-p1", stdin_text=None, ok=True):
        out, err = io.StringIO(), io.StringIO()
        env = _clean_env(self.root)
        if chat is not None:
            env["RICHI_CHAT_ID"] = chat
        argv = ["--db", str(self.db), "--compact-json"] + list(args)
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            if stdin_text is not None:
                stdin_stream = io.TextIOWrapper(io.BytesIO(stdin_text.encode("utf-8")), encoding="utf-8")
                with mock.patch("sys.stdin", stdin_stream):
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

    def test_builtin_review_templates_validate_and_load(self):
        templates = scenarios.builtin_templates()
        self.assertIn("review", templates)
        self.assertIn("bug-hunt", templates)
        for tid in ("bug-hunt", "review", "deep-review"):
            norm = scenario_format.normalize(templates[tid]["definition"])
            self.assertEqual(norm["id"], tid)
        self.assertEqual(templates["bug-hunt"]["definition"]["steps"][1]["matrix"], {"trajectory": "{{inputs.trajectories}}"})

    def test_no_dirty_git_unchanged_and_clean_modes(self):
        # Start with a pre-existing unstaged edit (common for review --input depth=fast!)
        (self.repo / "src" / "auth.py").write_text(
            "def verify_token(token):\n"
            "    if not token:\n"
            "        return False\n"
            "    return token.startswith('ok_')  # edited\n",
            encoding="utf-8",
        )
        run = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast")
        rid = run["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim")

        # Mutate the file DURING the read-only step -> no_dirty_git(unchanged) rejects!
        (self.repo / "src" / "auth.py").write_text(
            "def verify_token(token):\n"
            "    return True  # sneaky mutation\n",
            encoding="utf-8",
        )
        # Lease renewal must NOT overwrite original claimed fingerprint!
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim")
        rej = self.cli("--project-path", str(self.repo), "scenario", "report", rid, "fast_check", "--json", "-",
                       stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": []}}))
        self.assertEqual(rej["status"], "rejected")
        self.assertIn("no_dirty_git (unchanged)", json.dumps(rej["reasons"]))

        # Restore original pre-existing dirty content -> accepted (even with empty findings []!)
        (self.repo / "src" / "auth.py").write_text(
            "def verify_token(token):\n"
            "    if not token:\n"
            "        return False\n"
            "    return token.startswith('ok_')  # edited\n",
            encoding="utf-8",
        )
        acc = self.cli("--project-path", str(self.repo), "scenario", "report", rid, "fast_check", "--json", "-",
                       stdin_text=json.dumps({"status": "done", "summary": "No issues found", "data": {"findings": []}}))
        self.assertEqual(acc["status"], "accepted")

        # Also test clean mode rejects dirty worktree
        clean_def = {
            "format": "richi-scenario", "format_version": 1, "id": "clean-only", "title": "Clean Only",
            "steps": [
                {"id": "s1", "type": "instruction", "title": "Check", "params": {"text": "Check"},
                 "checks": [{"kind": "no_dirty_git", "mode": "clean"}]},
            ],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": clean_def}))
        r2 = self.cli("--project-path", str(self.repo), "scenario", "run", "clean-only")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r2, "--claim")
        rej2 = self.cli("--project-path", str(self.repo), "scenario", "report", r2, "s1", "--json", "-",
                        stdin_text=json.dumps({"status": "done", "summary": "Tried"}))
        self.assertEqual(rej2["status"], "rejected")
        self.assertIn("no_dirty_git (clean)", json.dumps(rej2["reasons"]))

    def test_findings_grounded_rejects_hallucinations_and_accepts_valid(self):
        # Create an escaping symlink to test symlink boundary
        outside = self.root / "outside.txt"
        outside.write_text("secret\nline2\n", encoding="utf-8")
        (self.repo / "escape.py").symlink_to(outside)

        run = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast")
        rid = run["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim")

        # 1. Hallucinated line out of range + .git target + symlink escape + bad severity
        bad_findings = [
            {"file": "src/auth.py", "line": 999, "severity": "P0", "title": "Out of range", "evidence": "return token.startswith('ok_')"},
            {"file": ".git/HEAD", "line": 1, "severity": "P1", "title": "Git internals", "evidence": "ref: refs/heads/main"},
            {"file": "escape.py", "line": 1, "severity": "P1", "title": "Symlink escape", "evidence": "secret line content here"},
            {"file": "src/auth.py", "line": 2, "severity": "CRITICAL", "title": "Bad sev", "evidence": "if not token: return False"},
            {"file": "src/auth.py", "line": 2, "severity": "P2", "title": "Short ev", "evidence": "too short"},
        ]
        rej = self.cli("--project-path", str(self.repo), "scenario", "report", rid, "fast_check", "--json", "-",
                       stdin_text=json.dumps({"status": "done", "summary": "Found 5", "data": {"findings": bad_findings}}))
        self.assertEqual(rej["status"], "rejected")
        joined = "\n".join(rej["reasons"])
        self.assertIn("out of range", joined)
        self.assertIn(".git internals", joined)
        self.assertIn("escapes project root", joined)
        self.assertIn("severity must be one of", joined)
        self.assertIn("evidence must be", joined)

        # 2. Valid grounded finding accepted
        good_findings = [
            {
                "file": "src/auth.py",
                "line": 4,
                "severity": "P1",
                "title": "Weak prefix check in verify_token",
                "evidence": "return token.startswith('ok_') accepts any arbitrary suffix without HMAC verification",
            }
        ]
        acc = self.cli("--project-path", str(self.repo), "scenario", "report", rid, "fast_check", "--json", "-",
                       stdin_text=json.dumps({"status": "done", "summary": "Found 1 P1", "data": {"findings": good_findings}}))
        self.assertEqual(acc["status"], "accepted")

    def test_dedupe_findings_complete_linkage_disproved_boundary_and_consensus(self):
        # 1. Replicated passes finding same bug within 12 lines with overlapping identifiers -> consensus_ratio 2/3
        raw = [
            {
                "file": "src/auth.py", "line": 10, "severity": "P1",
                "title": "verify_token skips signature check",
                "evidence": "verify_token only checks token.startswith('ok_') without hmac_compare",
                "status": "confirmed", "step_id": "sweep", "step_key": "sweep.0",
                "matrix_label": "pass-1", "matrix_mode": "replicated",
            },
            {
                "file": "src/auth.py", "line": 14, "severity": "P0",
                "title": "Missing HMAC validation in verify_token",
                "evidence": "token.startswith('ok_') in verify_token allows forged tokens",
                "status": "confirmed", "step_id": "sweep", "step_key": "sweep.1",
                "matrix_label": "pass-2", "matrix_mode": "replicated",
            },
            # Disproved item on the exact same line must NEVER merge with confirmed findings!
            {
                "file": "src/auth.py", "line": 11, "severity": "P1",
                "title": "verify_token skips signature check",
                "evidence": "Disproved: verify_token is called after gateway hmac_compare",
                "status": "disproved", "step_id": "disprove", "step_key": "disprove",
                "matrix_label": "disprove", "matrix_mode": "orthogonal",
            },
            # Orthogonal corroboration (security + api) -> corroborated_by without consensus_ratio
            {
                "file": "src/pay.py", "line": 40, "severity": "P1",
                "title": "Race condition in charge_wallet balance update",
                "evidence": "charge_wallet reads balance before UPDATE without transaction lock",
                "status": "confirmed", "step_id": "angle", "step_key": "angle.0",
                "matrix_label": "security", "matrix_mode": "orthogonal",
            },
            {
                "file": "src/pay.py", "line": 42, "severity": "P2",
                "title": "Non-atomic balance update in charge_wallet",
                "evidence": "charge_wallet updates balance outside BEGIN IMMEDIATE lock",
                "status": "confirmed", "step_id": "angle", "step_key": "angle.1",
                "matrix_label": "api", "matrix_mode": "orthogonal",
            },
        ]
        deduped = scenario_findings.dedupe_findings(raw, replicated_totals={"sweep": 3})
        self.assertEqual(len(deduped), 3)

        auth_confirmed = next(f for f in deduped if f["file"] == "src/auth.py" and f["status"] == "confirmed")
        self.assertEqual(auth_confirmed["severity"], "P0")
        self.assertEqual(auth_confirmed["severity_votes"], {"P1": 1, "P0": 1})
        self.assertEqual(auth_confirmed["consensus_ratio"], {"votes": 2, "total": 3, "step_id": "sweep"})

        auth_disproved = next(f for f in deduped if f["file"] == "src/auth.py" and f["status"] == "disproved")
        self.assertEqual(auth_disproved["occurrences"], 1)

        pay = next(f for f in deduped if f["file"] == "src/pay.py")
        self.assertIsNone(pay["consensus_ratio"])
        self.assertEqual(pay["corroborated_by"], ["security", "api"])
        self.assertEqual(pay["severity"], "P1")
        self.assertEqual(pay["severity_votes"], {"P1": 1, "P2": 1})

    def test_sota_4layer_parity_and_retired_frozen_runs_compat(self):
        import shutil
        import sqlite3
        from contextlib import closing
        from richi import serve

        templates = scenarios.builtin_templates()
        retired = {"pre-commit-review", "baseline-check", "knowledge-curation", "block-human-signoff"}
        self.assertTrue(retired.isdisjoint(set(templates)))
        self.assertEqual(len(templates), 14)

        node = shutil.which("node")
        if node:
            scn_src = (serve.BASE / "map_assets" / "scenarios.js").read_text(encoding="utf-8")
            s0 = scn_src.index("  const SCN_BUILTIN_RU={")
            s1 = scn_src.index("\n  };\n", s0) + len("\n  };\n")
            res = subprocess.run(
                [node, "-"],
                input=scn_src[s0:s1] + "\nprocess.stdout.write(JSON.stringify(SCN_BUILTIN_RU));\n",
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            ru = json.loads(res.stdout)
            self.assertEqual(set(ru), set(templates))
            for tid, rec in templates.items():
                defn = rec["definition"]
                self.assertEqual(list(ru[tid]["steps"].keys()), [s["id"] for s in defn["steps"]], tid)
                self.assertEqual(list(ru[tid].get("inputs", {}).keys()), list((defn.get("inputs") or {}).keys()), tid)

            # Layer 3 & Layer 4 exact parity: rules.js fallback set equality + onboarding.js GOAL_PICKS & bypass endpoints (kills M8)
            rules_src = (serve.BASE / "map_assets" / "rules.js").read_text(encoding="utf-8")
            m_rules = re.search(r"for\(const sid of \[([^\]]+)\]\)\s*knownScenarioIds\.add\(sid\)", rules_src)
            self.assertIsNotNone(m_rules)
            rules_ids = set(json.loads("[" + m_rules.group(1).replace("'", '"') + "]"))
            self.assertEqual(rules_ids, set(templates))

            ob_src = (serve.BASE / "map_assets" / "onboarding.js").read_text(encoding="utf-8")
            gp0 = ob_src.index("  const GOAL_PICKS = [")
            gp1 = ob_src.index("];", gp0) + 2
            bd0 = ob_src.index("  const BUILTIN_DAGS = {")
            bd1 = ob_src.index("\n  };\n", bd0) + len("\n  };\n")
            res_ob = subprocess.run(
                [node, "-"],
                input=ob_src[gp0:gp1] + "\n" + ob_src[bd0:bd1] + "\nprocess.stdout.write(JSON.stringify({gp: GOAL_PICKS, dags: BUILTIN_DAGS}));\n",
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(res_ob.returncode, 0, res_ob.stderr)
            ob_data = json.loads(res_ob.stdout)
            self.assertEqual(set(ob_data["dags"]), set(templates))
            for pick in ob_data["gp"]:
                self.assertIn(pick["id"], ob_data["dags"])
            for did, dag in ob_data["dags"].items():
                step_ids = {s["id"] for s in dag["steps"]}
                if dag.get("bypass"):
                    self.assertIn(dag["bypass"]["from"], step_ids, did)
                    self.assertIn(dag["bypass"]["to"], step_ids, did)

        # Frozen historical runs of retired built-in IDs still render cleanly in status, runs, and review-hub!
        frozen_run = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", frozen_run, "--claim")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", frozen_run, "fast_check", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Legacy finding",
                "data": {"findings": [{
                    "file": "src/auth.py", "line": 4, "severity": "P1",
                    "title": "Legacy prefix bug", "evidence": "return token.startswith('ok_') without HMAC",
                }]},
            }),
        )
        self.cli("--project-path", str(self.repo), "scenario", "answer", frozen_run, "decision", "approve_as_is")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            row = conn.execute("SELECT definition_json FROM scenario_runs WHERE id = ?", (frozen_run,)).fetchone()
            legacy_def = json.loads(row[0])
            legacy_def["id"] = "pre-commit-review"
            legacy_def["title"] = "Pre-commit diff review"
            conn.execute(
                "UPDATE scenario_runs SET scenario_id = 'pre-commit-review', definition_json = ? WHERE id = ?",
                (json.dumps(legacy_def), frozen_run),
            )
        st = self.cli("scenario", "status", frozen_run, "--findings")
        self.assertEqual(st["scenario_id"], "pre-commit-review")
        self.assertEqual(len(st["findings"]), 1)
        listed = self.cli("scenario", "runs")
        self.assertIn(frozen_run, [r["run_id"] for r in listed["runs"]])
        hub = self.cli("scenario", "review-hub", "--project", "svc")
        self.assertTrue(any(f["run_id"] == frozen_run for f in hub["findings"]))

    def test_review_effort_scaling_and_cross_depth_likely_fixed(self):
        pp = ("--project-path", str(self.repo))
        # Run 1: standard depth (parallel angle -> validate storage step with confirmed + disproved)
        r_std = self.cli(
            *pp, "scenario", "run", "review",
            "--input", "target=HEAD", "--input", "angles=security-boundaries",
        )["run_id"]
        st_std = self.cli("scenario", "status", r_std)
        by_id = {s["id"]: s for s in st_std["steps"]}
        self.assertEqual(by_id["fast_check"]["status"], "skipped")
        angle_key = next(s["key"] for s in st_std["steps"] if s["id"] == "angle")
        self.cli(*pp, "scenario", "claim", r_std, angle_key)
        p0_bug = {
            "file": "src/auth.py", "line": 4, "severity": "P0",
            "title": "Forged prefix bypass", "evidence": "return token.startswith('ok_') accepts unverified tokens",
        }
        fp_cand = {
            "file": "src/auth.py", "line": 2, "severity": "nit",
            "title": "Empty token guard", "evidence": "if not token returns False safely for callers",
        }
        self.cli(
            *pp, "scenario", "report", r_std, angle_key, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "2 candidates", "data": {"findings": [p0_bug, fp_cand]}}),
        )
        val_claim = self.cli(*pp, "scenario", "claim", r_std, "validate")
        self.assertEqual(val_claim["step"]["type"], "storage")
        self.assertIn("storage", val_claim["step"])
        self.cli(
            *pp, "scenario", "report", r_std, "validate", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "1 confirmed, 1 disproved",
                "data": {"findings": [p0_bug], "disproved": [fp_cand]},
            }),
        )
        std_gate = self.cli(*pp, "scenario", "next", r_std)
        self.assertEqual(std_gate["step"]["key"], "decision")
        self.assertNotIn("skipped: if evaluated to false", std_gate["step"]["question"])
        self.assertIn("1 confirmed, 1 disproved", std_gate["step"]["question"])
        self.cli(*pp, "scenario", "answer", r_std, "decision", "fix_blockers")

        # Run 2: fast depth on the SAME target=HEAD -> tuning `depth` is ignored in _scope_target_key, marking Run 1 likely_fixed!
        r_fast = self.cli(*pp, "scenario", "run", "review", "--input", "target=HEAD", "--input", "depth=fast")["run_id"]
        self.cli(*pp, "scenario", "claim", r_fast, "fast_check")
        self.cli(
            *pp, "scenario", "report", r_fast, "fast_check", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean after fix", "data": {"findings": []}}),
        )
        fast_gate = self.cli(*pp, "scenario", "next", r_fast)
        self.assertNotIn("skipped: if evaluated to false", fast_gate["step"]["question"])
        self.assertIn("Clean after fix", fast_gate["step"]["question"])
        self.cli(*pp, "scenario", "answer", r_fast, "decision", "approve_as_is")
        hub = self.cli("scenario", "review-hub", "--project", "svc")
        self.assertTrue(set(hub["empty_cta_templates"]).issubset(set(scenarios.builtin_templates())))
        self.assertEqual(hub["kpis"]["disprove_yield"]["disproved"], 1)
        std_f = next(f for f in hub["findings"] if f["run_id"] == r_std and f["status"] != "disproved")
        self.assertTrue(std_f["likely_fixed"])

    def test_engineering_research_effort_scaling_and_baseline_compare(self):
        pp = ("--project-path", str(self.repo))
        # 1. Deep effort spawns two parallel clean-context scouts that feed formulate_hypotheses cleanly
        r_deep = self.cli(
            "scenario", "run", "engineering-research",
            "--input", "question=Compare lock strategies", "--input", "effort=deep",
        )["run_id"]
        st_deep = self.cli("scenario", "status", r_deep)
        ready_deep = {s["id"] for s in st_deep["steps"] if s["status"] == "ready"}
        self.assertEqual(ready_deep, {"explore_codebase", "explore_alternatives"})
        self.cli("scenario", "claim", r_deep, "explore_codebase")
        self.cli(
            "scenario", "report", r_deep, "explore_codebase", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "SQLite WAL constraint", "data": {"codebase_constraints": ["WAL single writer"]}}),
        )
        self.cli("scenario", "claim", r_deep, "explore_alternatives")
        self.cli(
            "scenario", "report", r_deep, "explore_alternatives", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "flock vs fcntl", "data": {"candidate_approaches": ["flock"]}}),
        )
        hyp_claim = self.cli("scenario", "claim", r_deep, "formulate_hypotheses")
        self.assertIn("SQLite WAL constraint", hyp_claim["step"]["text"])
        self.assertIn("flock vs fcntl", hyp_claim["step"]["text"])
        self.assertNotIn("skipped: if evaluated to false", hyp_claim["step"]["text"])
        self.cli("scenario", "cancel", r_deep)

        # 2. baseline_only skips hypotheses/approval, runs structured measurement + compare_baseline against pinned baseline!
        art = self.cli(
            *pp, "artifact", "put", "-", "--name", "bench.md", "--id", "svc-bench-base",
            "--title", "Bench", "--type", "report", "--base", "0", "--project", "svc", "--request-id", "req-b1",
            stdin_text="# Bench\n",
        )
        short = self.cli("artifact", "shorten", art["version_uri"])["short_uri"]
        r_b1 = self.cli(
            *pp, "scenario", "run", "engineering-research", "--project", "svc",
            "--input", "question=Core latency suite", "--input", "effort=baseline_only",
        )["run_id"]
        st_b1 = {s["id"]: s["status"] for s in self.cli("scenario", "status", r_b1)["steps"]}
        self.assertEqual(st_b1["formulate_hypotheses"], "skipped")
        self.assertEqual(st_b1["approve_experiment"], "skipped")
        self.assertEqual(st_b1["run_experiment"], "ready")
        exp1_claim = self.cli(*pp, "scenario", "claim", r_b1, "run_experiment")
        self.assertIn("plan: baseline measurement", exp1_claim["step"]["text"])
        self.assertNotIn("skipped: if evaluated to false", exp1_claim["step"]["text"])
        self.cli(
            *pp, "scenario", "report", r_b1, "run_experiment", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Measured 20ms", "artifacts": [short],
                "data": {
                    "measurements": [{"metric": "p95", "value": "20", "unit": "ms", "sample": "n=5", "artifact": short}],
                },
            }),
        )
        self.cli(*pp, "scenario", "claim", r_b1, "evidence_critic")
        self.cli(
            *pp, "scenario", "report", r_b1, "evidence_critic", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Baseline audited",
                "data": {
                    "conclusion": "Core latency suite p95 is 20 ms across 5 warm runs.",
                    "verified_observations": ["20 ms p95"], "options": ["keep baseline"],
                },
            }),
        )
        # Empty comment on record_experiment_only skips finalize_and_cleanup and completes via record_research!
        ans_rec = self.cli(*pp, "scenario", "answer", r_b1, "decision_gate", "record_experiment_only")
        self.assertEqual(ans_rec["run_status"], "done")
        self.cli("scenario", "baseline", r_b1)

        # 3. Standard effort with compare_baseline=true diffs structured data.measurements numeric values (kills M5 & F-03a)!
        r_b2 = self.cli(
            *pp, "scenario", "run", "engineering-research", "--project", "svc",
            "--input", "question=Core latency suite", "--input", "effort=standard", "--input", "compare_baseline=true",
        )["run_id"]
        hyp_std = self.cli(*pp, "scenario", "claim", r_b2, "formulate_hypotheses")
        self.assertIn("codebase scout (not run)", hyp_std["step"]["text"])
        self.cli(
            *pp, "scenario", "report", r_b2, "formulate_hypotheses", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "H1", "data": {"hypotheses": ["H1"], "kill_criteria": ["p95 > 25ms"]}}),
        )
        self.cli(*pp, "scenario", "answer", r_b2, "approve_experiment", "run_experiments")
        self.cli(*pp, "scenario", "claim", r_b2, "run_experiment")
        self.cli(
            *pp, "scenario", "report", r_b2, "run_experiment", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Measured 45ms", "artifacts": [short],
                "data": {
                    "measurements": [{"metric": "p95", "value": "45", "unit": "ms", "sample": "n=5 warm", "artifact": short}],
                },
            }),
        )
        cmp_step = self.cli("scenario", "status", r_b2, "--step", "compare_baseline")
        self.assertEqual(cmp_step["status"], "done")
        self.assertEqual(cmp_step["data"]["changed_count"], 1)
        self.assertIn("20 -> 45 [+25 (+125.0%)]", cmp_step["summary"])

    def test_incident_triage_confirmed_vs_hypothesis_and_bug_hunt_verify_fix(self):
        pp = ("--project-path", str(self.repo))
        # 1. Reproduced incident + hotfix + apply_fix -> confirmed entry with verified_at!
        it_ok = self.cli(*pp, "scenario", "run", "incident-triage", "--project", "svc", "--input", "symptom=Token crash")["run_id"]
        self.cli(*pp, "scenario", "claim", it_ok, "rca")
        self.cli(
            *pp, "scenario", "report", it_ok, "rca", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Reproduced None token crash",
                "data": {"root_cause": "verify_token crashes when non-string int is passed on line 4.", "reproduced": True},
            }),
        )
        self.cli(*pp, "scenario", "answer", it_ok, "mitigate_gate", "hotfix", "--comment", "Guard isinstance(token, str)")
        self.cli(*pp, "scenario", "claim", it_ok, "apply_fix")
        self.cli(
            *pp, "scenario", "report", it_ok, "apply_fix", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Fixed with Red-Green test",
                "data": {"mitigation_result": "Added failing int token test, guarded str type, all tests green.", "fix_verified": True},
            }),
        )
        st_it = {s["id"]: s["status"] for s in self.cli("scenario", "status", it_ok)["steps"]}
        self.assertEqual(st_it["record_confirmed_rca"], "done")
        self.assertEqual(st_it["record_rca"], "skipped")
        confirmed_rca = self.cli("entry", "get", f"investigation:scenario-{it_ok}-record_confirmed_rca")
        self.assertEqual(confirmed_rca["knowledge_state"], "confirmed")
        self.assertIsNotNone(confirmed_rca["verified_at"])

        # 1b. Single-clause boundaries & 3-attempt circuit breaker keep RCA as `hypothesis` (kills M4 & verifies A-07 + evidence_from)!
        rca_art = self.cli(
            *pp, "artifact", "put", "-", "--name", "rca.md", "--id", "svc-rca-trace",
            "--title", "RCA", "--type", "report", "--base", "0", "--project", "svc", "--request-id", "req-rca1",
            stdin_text="# RCA Trace\n",
        )
        rca_short = self.cli("artifact", "shorten", rca_art["version_uri"])["short_uri"]
        for sym, repro, gate_ans, fix_ver in (
            ("Unreproduced hotfix", False, "hotfix", True),
            ("Circuit breaker 3-attempt failure", True, "hotfix", False),
            ("Document only reproduced", True, "document_only", None),
        ):
            it_h = self.cli(*pp, "scenario", "run", "incident-triage", "--project", "svc", "--input", f"symptom={sym}")["run_id"]
            self.cli(*pp, "scenario", "claim", it_h, "rca")
            self.cli(
                *pp, "scenario", "report", it_h, "rca", "--json", "-",
                stdin_text=json.dumps({"status": "done", "summary": "Traced", "artifacts": [rca_short],
                                       "data": {"root_cause": "Suspected race.", "reproduced": repro}}),
            )
            self.cli(*pp, "scenario", "answer", it_h, "mitigate_gate", gate_ans)
            if fix_ver is not None:
                self.cli(*pp, "scenario", "claim", it_h, "apply_fix")
                self.cli(
                    *pp, "scenario", "report", it_h, "apply_fix", "--json", "-",
                    stdin_text=json.dumps({"status": "done", "summary": "Attempted",
                                           "data": {"mitigation_result": "Outcome recorded.", "fix_verified": fix_ver}}),
                )
            st_h = {s["id"]: s["status"] for s in self.cli("scenario", "status", it_h)["steps"]}
            self.assertEqual(st_h["record_confirmed_rca"], "skipped", sym)
            self.assertEqual(st_h["record_rca"], "done", sym)
            hyp_entry = self.cli("entry", "get", f"investigation:scenario-{it_h}-record_rca")
            self.assertEqual(hyp_entry["knowledge_state"], "hypothesis")
            self.assertTrue(any(s.get("type") == "artifact" for s in hyp_entry["sources"]))

        # 2. Bug hunt with Red-Green fix + clean-context verify_fix gating (A-06) + cross-trajectory likely_fixed (kills M7)
        bh_unver = self.cli(
            *pp, "scenario", "run", "bug-hunt", "--project", "svc",
            "--input", "target=src/auth.py", "--input", "trajectories=state-and-concurrency",
        )["run_id"]
        sw_u = next(s["key"] for s in self.cli("scenario", "status", bh_unver)["steps"] if s["id"] == "sweep")
        self.cli(*pp, "scenario", "claim", bh_unver, sw_u)
        bug_item = {
            "file": "src/auth.py", "line": 4, "severity": "P1",
            "title": "Prefix check bypass", "evidence": "return token.startswith('ok_') accepts unverified suffix",
        }
        self.cli(*pp, "scenario", "report", bh_unver, sw_u, "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "1 candidate", "data": {"findings": [bug_item]}}))
        self.cli(*pp, "scenario", "claim", bh_unver, "disprove")
        self.cli(*pp, "scenario", "report", bh_unver, "disprove", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Confirmed 1", "data": {"findings": [bug_item], "disproved": []}}))
        self.cli(*pp, "scenario", "answer", bh_unver, "triage", "fix_blockers")
        self.cli(*pp, "scenario", "claim", bh_unver, "fix_and_verify")
        self.cli(*pp, "scenario", "report", bh_unver, "fix_and_verify", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Tautological patch", "data": {"fixed_files": ["src/auth.py"], "tests_passed": True}}))
        # Before verify_fix completes (and when verify_fix reports verified=False), finding MUST remain open!
        self.assertEqual(self.cli("scenario", "status", bh_unver, "--findings")["findings"][0]["resolution"], "open")
        self.cli(*pp, "scenario", "claim", bh_unver, "verify_fix")
        self.cli(*pp, "scenario", "report", bh_unver, "verify_fix", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Bypass still open", "data": {"verified": False, "residual_risks": ["Still exploitable"]}}))
        self.assertEqual(self.cli("scenario", "status", bh_unver, "--findings")["findings"][0]["resolution"], "open")

        # Clean run on SAME target=src/auth.py with DIFFERENT trajectory marks bh_unver finding likely_fixed (kills M7)!
        bh_clean = self.cli(
            *pp, "scenario", "run", "bug-hunt", "--project", "svc",
            "--input", "target=src/auth.py", "--input", "trajectories=trust-and-io-boundaries",
        )["run_id"]
        sw_c = next(s["key"] for s in self.cli("scenario", "status", bh_clean)["steps"] if s["id"] == "sweep")
        self.cli(*pp, "scenario", "claim", bh_clean, sw_c)
        self.cli(*pp, "scenario", "report", bh_clean, sw_c, "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "0 candidates", "data": {"findings": []}}))
        self.cli(*pp, "scenario", "claim", bh_clean, "disprove")
        self.cli(*pp, "scenario", "report", bh_clean, "disprove", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": [], "disproved": []}}))
        self.cli(*pp, "scenario", "skip", bh_clean, "triage", "--reason", "No bugs")
        hub_bh = self.cli("scenario", "review-hub", "--project", "svc")
        unver_f = next(f for f in hub_bh["findings"] if f["run_id"] == bh_unver)
        self.assertEqual(unver_f["resolution"], "open")
        self.assertTrue(unver_f["likely_fixed"])

        bh = self.cli(
            *pp, "scenario", "run", "bug-hunt", "--project", "svc",
            "--input", "trajectories=trust-and-io-boundaries",
        )["run_id"]
        sw_key = next(s["key"] for s in self.cli("scenario", "status", bh)["steps"] if s["id"] == "sweep")
        self.cli(*pp, "scenario", "claim", bh, sw_key)
        self.cli(
            *pp, "scenario", "report", bh, sw_key, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 candidate", "data": {"findings": [bug_item]}}),
        )
        self.cli(*pp, "scenario", "claim", bh, "disprove")
        self.cli(
            *pp, "scenario", "report", bh, "disprove", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Confirmed 1", "data": {"findings": [bug_item], "disproved": []}}),
        )
        self.cli(*pp, "scenario", "answer", bh, "triage", "fix_blockers")
        self.cli(*pp, "scenario", "claim", bh, "fix_and_verify")
        self.cli(
            *pp, "scenario", "report", bh, "fix_and_verify", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Fixed", "data": {"fixed_files": ["src/auth.py"], "tests_passed": True}}),
        )
        vf = self.cli(*pp, "scenario", "claim", bh, "verify_fix")
        self.assertTrue(vf["step"]["hints"]["subagent"])
        fin = self.cli(
            *pp, "scenario", "report", bh, "verify_fix", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Verified patch", "data": {"verified": True, "residual_risks": []}}),
        )
        self.assertEqual(fin["run_status"], "done")
        self.assertEqual(self.cli("scenario", "status", bh, "--findings")["findings"][0]["resolution"], "fixed")

    def test_round1_deep_review_regressions_eval_tags_retired_and_knowledge_validation(self):
        import sqlite3
        from contextlib import closing
        from richi import scenario_findings, scenario_review

        pp = ("--project-path", str(self.repo))
        # 1. `_scope_target_key` ignores `"effort"` tuning input (M7)
        custom_eff = {"inputs": {"target": {"type": "string"}, "effort": {"type": "string"}}}
        self.assertEqual(
            scenario_review._scope_target_key('{"target":"src/auth.py","effort":"standard"}', custom_eff),
            scenario_review._scope_target_key('{"target":"src/auth.py","effort":"deep"}', custom_eff),
        )

        # 2. `release-notes` `since_ref="auto"` resolves latest tag (including when HEAD itself carries the new tag)
        #    and single-ref `target=<commit>` never leaks dirty worktree files (F-04 / A-04)
        c1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        subprocess.run(["git", "tag", "v1.0.0"], cwd=self.repo, check=True)
        (self.repo / "src" / "rel.py").write_text("REL = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/rel.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "v1.1 changes"], cwd=self.repo, check=True)
        c2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        spec_auto = scenario_findings.resolve_brief_git_spec(self.repo, {"since_ref": "auto"}, {})
        self.assertEqual(spec_auto["base"], c1)
        self.assertEqual(spec_auto["changed_files"], ["src/rel.py"])
        subprocess.run(["git", "tag", "v1.1.0"], cwd=self.repo, check=True)
        spec_tagged_head = scenario_findings.resolve_brief_git_spec(self.repo, {"since_ref": "auto"}, {})
        self.assertEqual(spec_tagged_head["base"], c1)
        self.assertEqual(spec_tagged_head["changed_files"], ["src/rel.py"])

        (self.repo / "src" / "dirty_tmp.py").write_text("TMP = 1\n", encoding="utf-8")
        spec_single = scenario_findings.resolve_brief_git_spec(self.repo, {"target": c2}, {})
        self.assertEqual(spec_single["target"], c2)
        self.assertFalse(spec_single["worktree"])
        self.assertEqual(spec_single["changed_files"], ["src/rel.py"])
        spec_root = scenario_findings.resolve_brief_git_spec(self.repo, {"target": c1}, {})
        self.assertEqual(spec_root["target"], c1)
        self.assertFalse(spec_root["worktree"])
        (self.repo / "src" / "dirty_tmp.py").unlink()

        # 3. `feature-development` under `scenario eval` advances cleanly into `independent_review` without blocking,
        #    and implicit `disproved` grounding rejects ungrounded `data.disproved` (F-02 & F-05)
        self.cli(
            *pp, "scenario", "golden", "add", "--json", "-",
            stdin_text=json.dumps({
                "id": "fd-eval-case", "title": "FD eval", "project": "svc",
                "base_rev": c1, "head_rev": c2,
                "expected_bugs": [{"id": "b1", "file": "src/rel.py", "line_range": [1, 1]}],
            }),
        )
        ev_fd = self.cli(*pp, "scenario", "eval", "feature-development", "--case", "fd-eval-case", "--input", "feature=Release constant")["run_id"]
        self.cli(*pp, "scenario", "claim", ev_fd, "design_plan")
        self.cli(*pp, "scenario", "report", ev_fd, "design_plan", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Spec", "data": {"affected_files": ["src/rel.py"], "invariants": ["REL==2"]}}))
        self.cli(*pp, "scenario", "answer", ev_fd, "approve_design", "implement")
        self.cli(*pp, "scenario", "claim", ev_fd, "implement")
        self.cli(*pp, "scenario", "report", ev_fd, "implement", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Impl", "data": {"changed_files": ["src/rel.py"]}}))
        self.cli(*pp, "scenario", "claim", ev_fd, "verify_tests")
        self.cli(*pp, "scenario", "report", ev_fd, "verify_tests", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Green", "data": {"tests_passed": True}}))
        ir_claim = self.cli(*pp, "scenario", "next", ev_fd, "--claim")
        self.assertEqual(ir_claim["step"]["key"], "independent_review__audit")
        self.assertIn(f"{c1}...{c2}", ir_claim["step"]["text"])
        rej_disp = self.cli(
            *pp, "scenario", "report", ev_fd, "independent_review__audit", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Bad disproved",
                "data": {
                    "findings": [], "has_issues": False,
                    "disproved": [{"file": "../../etc/passwd", "line": 999, "severity": "P1", "title": "Bad", "evidence": "ungrounded"}],
                },
            }),
        )
        self.assertEqual(rej_disp["status"], "rejected")
        acc_ir = self.cli(
            *pp, "scenario", "report", ev_fd, "independent_review__audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean review", "data": {"findings": [], "has_issues": False}}),
        )
        self.assertEqual(acc_ir["status"], "accepted")

        # 4. `knowledge-validation` full multi-step execution including `refresh_dates_only` (kills M6)
        kv = self.cli("scenario", "run", "knowledge-validation", "--input", "scope_hint=svc")["run_id"]
        self.cli("scenario", "claim", kv, "diagnostic_sweep")
        self.cli("scenario", "report", kv, "diagnostic_sweep", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Swept", "data": {"candidates": ["entry:a"], "git_drift": [], "curation_items": []}}))
        self.cli("scenario", "claim", kv, "code_reverification")
        self.cli("scenario", "report", kv, "code_reverification", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Verified", "data": {"verdicts": ["still_valid:entry:a"]}}))
        ans_kv = self.cli("scenario", "answer", kv, "approve_updates", "refresh_dates_only")
        self.assertEqual(ans_kv["run_status"], "running")
        self.cli("scenario", "claim", kv, "apply_validated_changes")
        done_kv = self.cli("scenario", "report", kv, "apply_validated_changes", "--json", "-",
                           stdin_text=json.dumps({"status": "done", "summary": "Refreshed", "data": {"updated_refs": ["entry:a"]}}))
        self.assertEqual(done_kv["run_status"], "done")

        # 5. Upgraded stores with custom scenarios embedding `block-human-signoff` expand/run cleanly, while new refs & rules get migration hints (F-07 / A-05)
        new_bad = {
            "format": "richi-scenario", "format_version": 1, "id": "uses-retired", "title": "Uses Retired",
            "steps": [{"id": "sign", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "inputs": {"subject": "S", "summary_text": "T"}}}],
        }
        err_new = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": new_bad}), ok=False)
        self.assertIn("block-human-signoff was retired", err_new["error"])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            stored_rec = {
                "id": "legacy-custom-flow", "scope": "global", "project_id": None, "version": 1,
                "sha256": "0" * 64, "definition": dict(new_bad, id="legacy-custom-flow"),
                "source": None, "changed_by": "test", "changed_by_agent": "claude",
                "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
            }
            conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", ("scenario:global:legacy-custom-flow", json.dumps(stored_rec)))
            legacy_rule = {
                "id": "precommit-rule", "title": None, "scope": "global", "project_id": None,
                "text": "Run pre-commit review before committing.", "skill": None, "skills": None,
                "scenario": "pre-commit-review", "source": None, "changed_by": "test", "changed_by_agent": "claude",
                "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z", "check": None,
            }
            conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", ("rule:precommit-rule", json.dumps(legacy_rule)))
        leg_run = self.cli("scenario", "run", "legacy-custom-flow")["run_id"]
        self.assertEqual(self.cli("scenario", "answer", leg_run, "sign__approve", "hold")["run_status"], "done")
        r_show = self.cli("rules", "show", "--agent", "claude")
        self.assertIn("scenario_problem", r_show)
        self.assertEqual(r_show["scenario_problem"]["rules"][0]["replacement"], "review")
        err_rule = self.cli("rules", "add", "bad-scn-rule", "--global", "--text", "Check", "--scenario", "pre-commit-review", ok=False)
        self.assertIn("review", err_rule["error"])


if __name__ == "__main__":
    unittest.main()
