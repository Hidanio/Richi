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
        err_fk_lat = self.cli("--project-path", str(self.repo), "scenario", "fork", frozen_run, "--from", "fast_check", "--use-latest", ok=False)
        self.assertIn("depth=fast", err_fk_lat["error"])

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

        # 2. `release-notes` `since_ref="auto"` resolves non-root latest tag (including when HEAD or `until_ref`
        #    carries the new tag, killing Mut-E0), fails closed on explicit typos, and single-ref `target=<commit>`
        #    never leaks dirty worktree files (F-04 / A-04 / R2-F6 / R2-A3)
        c0 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        (self.repo / "src" / "rel.py").write_text("REL = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/rel.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "v1.0 baseline (non-root)"], cwd=self.repo, check=True)
        c1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        self.assertNotEqual(c0, c1)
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
        self.assertIsNone(scenario_findings.resolve_brief_git_spec(self.repo, {"since_ref": "v9.9.9-typo"}, {}))
        self.assertIsNone(scenario_findings.resolve_brief_git_spec(self.repo, {"since_ref": "auto", "until_ref": "v9.9.9-typo"}, {}))

        (self.repo / "src" / "dirty_tmp.py").write_text("TMP = 1\n", encoding="utf-8")
        spec_single = scenario_findings.resolve_brief_git_spec(self.repo, {"target": c2}, {})
        self.assertEqual(spec_single["target"], c2)
        self.assertFalse(spec_single["worktree"])
        self.assertEqual(spec_single["changed_files"], ["src/rel.py"])
        spec_root = scenario_findings.resolve_brief_git_spec(self.repo, {"target": c0}, {})
        self.assertEqual(spec_root["target"], c0)
        self.assertFalse(spec_root["worktree"])
        (self.repo / "src" / "dirty_tmp.py").unlink()

        # Advance HEAD to c3 after v1.1.0 to prove `until_ref` isolation in both `resolve_brief_git_spec` and `scenario eval release-notes`
        (self.repo / "src" / "post_release.py").write_text("POST = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/post_release.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "post-release commit"], cwd=self.repo, check=True)
        c3 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        spec_until_tag = scenario_findings.resolve_brief_git_spec(
            self.repo, {"since_ref": "auto", "until_ref": "v1.1.0"}, {}
        )
        self.assertEqual(spec_until_tag["base"], c1)
        self.assertEqual(spec_until_tag["target"], c2)
        self.assertEqual(spec_until_tag["changed_files"], ["src/rel.py"])

        # 3. `feature-development` & `release-notes` under `scenario eval` pin historical `c1..c2` even after HEAD moved to `c3`
        self.cli(
            *pp, "scenario", "golden", "add", "--json", "-",
            stdin_text=json.dumps({
                "id": "fd-eval-case", "title": "FD eval", "project": "svc",
                "base_rev": c1, "head_rev": c2,
                "expected_bugs": [{"id": "b1", "file": "src/rel.py", "line_range": [1, 1]}],
            }),
        )
        ev_rn = self.cli(*pp, "scenario", "eval", "release-notes", "--case", "fd-eval-case", "--input", "version=v1.1.0")["run_id"]
        rn_claim = self.cli(*pp, "scenario", "next", ev_rn, "--claim")
        self.assertEqual(rn_claim["step"]["key"], "release_risk_audit")
        self.assertIn(f"..{c2}", rn_claim["step"]["text"])
        self.assertNotIn("..HEAD", rn_claim["step"]["text"])
        self.assertNotIn(c3, rn_claim["step"]["text"])
        self.cli(*pp, "scenario", "report", ev_rn, "release_risk_audit", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Audited", "data": {"resolved_base": c1, "breaking_changes": [], "migration_notes": []}}))
        rn_draft = self.cli(*pp, "scenario", "next", ev_rn, "--claim")
        self.assertIn(f"{c1}..{c2}", rn_draft["step"]["text"])
        self.assertNotIn("..HEAD", rn_draft["step"]["text"])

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

        # 5. Upgraded stores with custom scenarios embedding `block-human-signoff`, retired `#rules`, and block validation (R2-F2..F4)
        new_bad = {
            "format": "richi-scenario", "format_version": 1, "id": "uses-retired", "title": "Uses Retired",
            "steps": [{"id": "sign", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "inputs": {"subject": "S", "summary_text": "T"}}}],
        }
        err_new = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": new_bad}), ok=False)
        self.assertIn("block-human-signoff was retired", err_new["error"])

        # R2-F2: global scenario with explicit `scope: "project"` forward-ref to a custom block named `block-human-signoff` must NOT crash with ValueError
        proj_fwd = {
            "format": "richi-scenario", "format_version": 1, "id": "global-calls-proj-shadow", "title": "Global Fwd",
            "steps": [{"id": "s1", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "scope": "project"}}],
        }
        self.assertEqual(
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": proj_fwd}))["status"],
            "created",
        )

        with closing(sqlite3.connect(self.db)) as conn, conn:
            stored_rec = {
                "id": "legacy-custom-flow", "scope": "global", "project_id": None, "version": 1,
                "sha256": "0" * 64, "definition": dict(new_bad, id="legacy-custom-flow"),
                "source": None, "changed_by": "test", "changed_by_agent": "claude",
                "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
            }
            conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", ("scenario:global:legacy-custom-flow", json.dumps(stored_rec)))
            for rid, rscn in (("precommit-rule", "pre-commit-review"), ("signoff-rule", "block-human-signoff")):
                legacy_rule = {
                    "id": rid, "title": None, "scope": "global", "project_id": None,
                    "text": f"Legacy rule for {rscn}.", "skill": None, "skills": None,
                    "scenario": rscn, "source": None, "changed_by": "test", "changed_by_agent": "claude",
                    "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z", "check": None,
                }
                conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", ("rule:" + rid, json.dumps(legacy_rule)))

        leg_run = self.cli("scenario", "run", "legacy-custom-flow")["run_id"]
        self.assertEqual(self.cli("scenario", "answer", leg_run, "sign__approve", "hold")["run_status"], "done")

        # R2-F4: `scenario export` resolves `block-human-signoff` identically to `scenario show`, and `copy`/`export`/`eval` emit retirement hints
        exp_leg = self.cli("scenario", "export", "legacy-custom-flow")
        self.assertEqual(exp_leg.get("missing_scenarios"), [])
        self.assertEqual(exp_leg["referenced_scenarios"][0]["scenario"], "block-human-signoff")
        for subcmd in (("copy", "pre-commit-review", "--global"), ("export", "pre-commit-review"), ("eval", "pre-commit-review", "--case", "fd-eval-case")):
            err_ret = self.cli(*pp, "scenario", *subcmd, ok=False)
            self.assertIn("depth=fast", err_ret["error"], subcmd)
        with closing(memory.connect(self.db)) as conn:
            from richi import rules as rules_mod
            partial_listed = rules_mod.listing(conn, memory, fields=("id", "scope", "project_id", "text"))
        self.assertIn("scenario_problem", partial_listed)

        # R2-F2 & R2-F4: updating `legacy-custom-flow` rejects adding a 2nd `block-human-signoff` step, bogus inputs, or secret leaks
        ts_leg = "2026-12-01T00:00:00.000000Z"
        dup_def = dict(new_bad, id="legacy-custom-flow", steps=[
            new_bad["steps"][0],
            {"id": "sign2", "type": "scenario", "needs": ["sign"], "params": {"scenario": "block-human-signoff", "inputs": {"subject": "S2", "summary_text": "T2"}}},
        ])
        err_dup = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "id": "legacy-custom-flow", "scope": "global", "expected_updated_at": ts_leg, "definition": dup_def,
        }), ok=False)
        self.assertIn("sign2", err_dup["error"])
        bogus_def = dict(new_bad, id="legacy-custom-flow", steps=[
            {"id": "sign", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "inputs": {"bogus": "1"}}},
        ])
        err_bogus = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "id": "legacy-custom-flow", "scope": "global", "expected_updated_at": ts_leg, "definition": bogus_def,
        }), ok=False)
        self.assertIn("bogus", err_bogus["error"])
        sec_leak_def = dict(
            new_bad, id="legacy-custom-flow", inputs={"tok": {"type": "secret"}},
            steps=[{"id": "sign", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "inputs": {"subject": "{{inputs.tok}}", "summary_text": "T"}}}],
        )
        err_sec = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "id": "legacy-custom-flow", "scope": "global", "expected_updated_at": ts_leg, "definition": sec_leak_def,
        }), ok=False)
        self.assertIn("secret", err_sec["error"].lower())

        # R2-F3: Both `rules show` and `rules list` emit `scenario_problem`, and executing `next` for `signoff-rule` (`replacement=None`) clears `scenario` to `None`!
        import shlex
        r_show = self.cli("rules", "show", "--agent", "claude")
        r_list = self.cli("rules", "list")
        self.assertIn("scenario_problem", r_show)
        self.assertIn("scenario_problem", r_list)
        by_rule = {r["rule_id"]: r for r in r_show["scenario_problem"]["rules"]}
        self.assertEqual(by_rule["precommit-rule"]["replacement"], "review")
        self.assertIsNone(by_rule["signoff-rule"]["replacement"])
        for rinfo in (by_rule["precommit-rule"], by_rule["signoff-rule"]):
            words = shlex.split(rinfo["next"])
            self.assertEqual(words[0], "richi")
            self.cli(*words[1:])
        r_after = self.cli("rules", "list")
        self.assertNotIn("scenario_problem", r_after)
        rules_map = {r["id"]: r for r in r_after["rules"]}
        self.assertEqual(rules_map["precommit-rule"]["scenario"], "review")
        self.assertIsNone(rules_map["signoff-rule"]["scenario"])
        err_rule = self.cli("rules", "add", "bad-scn-rule", "--global", "--text", "Check", "--scenario", "pre-commit-review", ok=False)
        self.assertIn("review", err_rule["error"])

    def test_round2_mutations_manual_skips_compare_overflow_nested_blocks_and_js_retired(self):
        """Kills Mut-E1..E4 and verifies R2-F1 (`r.meta_json` in review-hub & runs_for_task) and R2-F5 (`>2**53` & `inf`)."""
        from contextlib import closing
        import shutil
        from richi import scenario_artifacts, scenario_registry, scenario_tasks, serve

        pp = ("--project-path", str(self.repo))

        # 1. R2-F1 & Mut-E1: Manual skip of `verify_fix` with `--reason "if evaluated to false"` must NEVER mark bug fixed
        #    across `scenario status --findings`, `scenario review-hub`, or `scenario_tasks.runs_for_task`!
        t_res = self.cli(*pp, "tracker", "add", "Audit auth bug", "--outcome", "Verify fix anti-spoofing", "--project", "svc", "--request-id", "req-bh-spoof")
        task_id = t_res["task_id"]
        bh = self.cli(*pp, "scenario", "run", "bug-hunt", "--task", task_id, "--input", "trajectories=state-and-concurrency")["run_id"]
        sw_key = next(s["key"] for s in self.cli("scenario", "status", bh)["steps"] if s["id"] == "sweep")
        self.cli(*pp, "scenario", "claim", bh, sw_key)
        finding = [{"file": "src/auth.py", "line": 2, "severity": "P1", "title": "Token check bug", "evidence": "if not token:"}]
        self.cli(*pp, "scenario", "report", bh, sw_key, "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "1 candidate", "data": {"findings": finding},
                                        "checkpoint": {"task": task_id, "skip": "Pending verification."}}))
        self.cli(*pp, "scenario", "claim", bh, "disprove")
        self.cli(*pp, "scenario", "report", bh, "disprove", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Confirmed P1",
                                        "checkpoint": {"task": task_id, "point": dict(
                                            id="audit", topic="auth", base=None, stage="review", by="reviewer",
                                            status="done", summary="Confirmed P1", why="Missing check",
                                            sources=[{"reference": "src/auth.py", "locator": "line 2"}])},
                                        "data": {"findings": finding, "disproved": []}}))
        self.cli(*pp, "scenario", "answer", bh, "triage", "fix_blockers")
        self.cli(*pp, "scenario", "claim", bh, "fix_and_verify")
        self.cli(*pp, "scenario", "report", bh, "fix_and_verify", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Patched", "data": {"fixed_files": ["src/auth.py"], "tests_passed": True}}))
        self.cli(*pp, "scenario", "skip", bh, "verify_fix", "--reason", "if evaluated to false")

        st_bh = self.cli(*pp, "scenario", "status", bh, "--findings")
        self.assertEqual(st_bh["findings"][0]["resolution"], "open")
        hub_bh = self.cli(*pp, "scenario", "review-hub", "--project", "svc")
        bh_hub_item = next(f for f in hub_bh["findings"] if f["run_id"] == bh)
        self.assertEqual(bh_hub_item["resolution"], "open")
        self.assertGreaterEqual(hub_bh["kpis"]["open_blockers"]["p1"], 1)
        with closing(memory.connect(self.db)) as conn:
            task_runs = scenario_tasks.runs_for_task(conn, task_id, project_id="svc")
            cat_snap = scenario_registry.platform_catalog(conn)
        self.assertEqual(task_runs["runs"][0]["findings"], {"total": 1, "open": 1, "high": 1})

        # 2. R2-F5, Mut-E2a, Mut-E2b: `compare_step_data` unit mismatch, >6 changed-first sorting, >2**53 exact ints, and `inf`/`10**400` SQLite safety
        big_a, big_b = str(2**53), str(2**53 + 1)
        huge_a, huge_b = "1" + ("0" * 350), "1" + ("0" * 349) + "1"
        b_obs = [
            *[{"metric": f"m{i}", "value": "10", "unit": "ms"} for i in range(1, 7)],
            {"metric": "m7_regressed", "value": "10", "unit": "ms"},
            {"metric": "lat_unit", "value": "20", "unit": "ms"},
            {"metric": "seq64", "value": big_a, "unit": "id"},
            {"metric": "grouped", "value": "1,250.5", "unit": "ops/s"},
            {"metric": "allocs", "value": "40", "unit": "cnt", "sample": "cold"},
            {"metric": "allocs", "value": "10", "unit": "cnt", "sample": "warm"},
            {"metric": "huge_str", "value": huge_a, "unit": "raw"},
        ]
        c_obs = [
            *[{"metric": f"m{i}", "value": "10", "unit": "ms"} for i in range(1, 7)],
            {"metric": "m7_regressed", "value": "25", "unit": "ms"},
            {"metric": "lat_unit", "value": "20", "unit": "s"},
            {"metric": "seq64", "value": big_b, "unit": "id"},
            {"metric": "grouped", "value": "1,500.5", "unit": "ops/s"},
            {"metric": "allocs", "value": "35", "unit": "cnt", "sample": "cold"},
            {"metric": "allocs", "value": "10", "unit": "cnt", "sample": "warm"},
            {"metric": "huge_str", "value": huge_b, "unit": "raw"},
        ]
        diffs, parts, _ = scenario_artifacts.compare_step_data(
            {"measurements": b_obs, "tiny_overflow": 1e-300, "huge_int": 10**400},
            {"measurements": c_obs, "tiny_overflow": 1e20, "huge_int": 10**400 + 1},
        )
        self.assertTrue(diffs["measurements.lat_unit"]["unit_changed"])
        self.assertEqual(diffs["measurements.seq64 (id)"]["delta"], 1)
        self.assertTrue(diffs["measurements.seq64 (id)"]["changed"])
        self.assertEqual(diffs["measurements.grouped (ops/s)"]["delta"], 250.0)
        self.assertEqual(diffs["measurements.allocs (cnt, cold)"]["delta"], -5)
        self.assertFalse(diffs["measurements.allocs (cnt, warm)"]["changed"])
        self.assertIsNone(diffs["tiny_overflow"]["pct"])
        self.assertTrue(diffs["huge_int"]["changed"])
        # Changed entries MUST precede the 6 unchanged `m1..m6` metrics so `summary_parts[:6]` never drops regressions (kills Mut-E2b)
        self.assertTrue(any("m7_regressed" in p for p in parts[:6]), parts[:6])
        self.assertTrue(any("[unit changed]" in p for p in parts[:6]), parts[:6])
        f_diffs, _, f_chg = scenario_artifacts.compare_step_data(
            {"measurements": b_obs}, {"measurements": c_obs}, explicit_metrics=["seq64"]
        )
        self.assertEqual(list(f_diffs), ["measurements.seq64 (id)"])
        self.assertEqual(f_chg, 1)

        # Persist extreme `1e-300 -> 1e20` (`pct=None`, not `inf`) through a real SQLite `compare` step (`CHECK json_valid(result_json)`)
        cmp_scn = {
            "format": "richi-scenario", "format_version": 1, "id": "cmp-extreme", "title": "Compare Extreme",
            "steps": [
                {"id": "meas", "type": "instruction", "needs": [], "params": {"text": "Measure"}, "outputs": {"data": {"x": {"type": "number"}}}},
                {"id": "cmp", "type": "compare", "needs": ["meas"], "params": {"step": "meas"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": cmp_scn}))
        r_b = self.cli("scenario", "run", "cmp-extreme")["run_id"]
        self.cli("scenario", "claim", r_b, "meas")
        self.cli("scenario", "report", r_b, "meas", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "b", "data": {"x": 1e-300}}))
        self.cli("scenario", "baseline", r_b)
        r_c = self.cli("scenario", "run", "cmp-extreme")["run_id"]
        self.cli("scenario", "claim", r_c, "meas")
        rep_c = self.cli("scenario", "report", r_c, "meas", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "c", "data": {"x": 1e20}}))
        self.assertEqual(rep_c["run_status"], "done")
        cmp_step = self.cli("scenario", "status", r_c, "--step", "cmp")
        self.assertIsNone(cmp_step["data"]["diffs"]["x"]["pct"])

        # 3. Mut-E3: Nested block `all steps in block were skipped` auto-skip suppresses summary for `| default(...)`,
        #    whereas manual skip of the inner step preserves `"skipped: all steps in block were skipped"` (and across `fork`)!
        opt_blk = {
            "format": "richi-scenario", "format_version": 1, "id": "opt-inner-blk", "title": "Opt Block", "tags": ["block"],
            "inputs": {"run_inner": {"type": "boolean", "default": False}},
            "steps": [{"id": "inner", "type": "instruction", "needs": [], "if": "inputs.run_inner == true", "params": {"text": "Inner"}}],
        }
        opt_parent = {
            "format": "richi-scenario", "format_version": 1, "id": "opt-parent-flow", "title": "Opt Parent",
            "inputs": {"run_inner": {"type": "boolean", "default": False}},
            "steps": [
                {"id": "blk", "type": "scenario", "needs": [], "params": {"scenario": "opt-inner-blk", "inputs": {"run_inner": "{{inputs.run_inner}}"}}},
                {"id": "after", "type": "instruction", "needs": ["blk"], "params": {"text": "Result={{steps.blk.summary | default('clean fallback')}}"}},
            ],
        }
        for d_item in (opt_blk, opt_parent):
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": d_item}))
        r_auto = self.cli("scenario", "run", "opt-parent-flow")["run_id"]
        cl_auto = self.cli("scenario", "claim", r_auto, "after")
        self.assertEqual(cl_auto["step"]["text"], "Result=clean fallback")

        r_man = self.cli("scenario", "run", "opt-parent-flow", "--input", "run_inner=true")["run_id"]
        self.cli("scenario", "skip", r_man, "blk__inner", "--reason", "if evaluated to false")
        cl_man = self.cli("scenario", "claim", r_man, "after")
        self.assertIn("skipped: all steps in block were skipped", cl_man["step"]["text"])
        fk_man = self.cli("scenario", "fork", r_man, "--from", "after")["run_id"]
        cl_fk = self.cli("scenario", "claim", fk_man, "after")
        self.assertIn("skipped: all steps in block were skipped", cl_fk["step"]["text"])

        # 4. Mut-E4: Node VM check on `map_assets/scenario_blocks.js` `resolveScenarioTargetRecord` (both `builtin` and unscoped `retiredHit()`)
        node = shutil.which("node")
        if node:
            blk_src = (serve.BASE / "map_assets" / "scenario_blocks.js").read_text(encoding="utf-8")
            b0 = blk_src.index("  function resolveScenarioTargetRecord(")
            b1 = blk_src.index("  function downloadTextFile(", b0)
            js_harness = (
                "const assert = require('assert');\n"
                f"const retiredMapData = {json.dumps(cat_snap['retired_builtins'])};\n"
                "let storedList = [];\n"
                "const scenariosState = {scope: 'global', data: {platform: {retired_builtins: retiredMapData}}};\n"
                "function allScenarioCatalogEntries(){ return {stored: storedList, builtins: [{id: 'block-context-preflight', scope: 'builtin', builtin: true}]}; }\n"
                + blk_src[b0:b1]
                + "\nconst hitBuiltin = resolveScenarioTargetRecord('block-human-signoff', 'builtin');\n"
                  "assert.ok(hitBuiltin && hitBuiltin.retired === true);\n"
                  "assert.equal(hitBuiltin.definition.steps.length, 2);\n"
                  "const hitUnscoped = resolveScenarioTargetRecord('block-human-signoff', '');\n"
                  "assert.ok(hitUnscoped && hitUnscoped.retired === true);\n"
                  "assert.equal(resolveScenarioTargetRecord('block-human-signoff', 'global'), null);\n"
                  "storedList = [{id: 'block-human-signoff', scope: 'global', builtin: false, definition: {steps: [{id: 'custom'}]}}];\n"
                  "const hitShadow = resolveScenarioTargetRecord('block-human-signoff', '');\n"
                  "assert.equal(hitShadow.builtin, false);\n"
                  "assert.equal(hitShadow.definition.steps[0].id, 'custom');\n"
                  "process.stdout.write('OK\\n');\n"
            )
            res = subprocess.run([node, "-"], input=js_harness, capture_output=True, text=True, timeout=20)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "OK")

    def test_round3_nested_blocks_partial_rows_compare_keys_shadows_and_ui_contracts(self):
        import shutil
        from richi import scenario_artifacts, scenario_commands, scenario_findings, scenario_format, scenario_registry, scenario_runs, scenario_steps, serve

        # 1. F-2 / A-1 / Mut-6b: Depth-2 nested blocks (`top -> mid -> leaf`), `fork --use-latest`,
        #    and pre-upgrade historical runs (`manual_skips=()`) + expanded matrix manual skips.
        leaf_blk = {
            "format": "richi-scenario", "format_version": 1, "id": "r3-leaf-blk", "title": "Leaf", "tags": ["block"],
            "inputs": {"run_leaf": {"type": "boolean", "default": False}},
            "steps": [{"id": "work", "type": "instruction", "needs": [], "if": "inputs.run_leaf == true", "params": {"text": "Leaf work"}}],
        }
        mid_blk = {
            "format": "richi-scenario", "format_version": 1, "id": "r3-mid-blk", "title": "Mid", "tags": ["block"],
            "inputs": {"run_leaf": {"type": "boolean", "default": False}},
            "steps": [{"id": "sub", "type": "scenario", "needs": [], "params": {"scenario": "r3-leaf-blk", "inputs": {"run_leaf": "{{inputs.run_leaf}}"}}}],
        }
        top_flow = {
            "format": "richi-scenario", "format_version": 1, "id": "r3-top-flow", "title": "Top",
            "inputs": {"run_leaf": {"type": "boolean", "default": False}},
            "steps": [
                {"id": "outer", "type": "scenario", "needs": [], "params": {"scenario": "r3-mid-blk", "inputs": {"run_leaf": "{{inputs.run_leaf}}"}}},
                {"id": "after", "type": "instruction", "needs": ["outer"], "params": {"text": "Out={{steps.outer.summary | default('auto fallback')}}"}},
            ],
        }
        for item in (leaf_blk, mid_blk, top_flow):
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": item}))

        r_auto2 = self.cli("scenario", "run", "r3-top-flow")["run_id"]
        self.assertEqual(self.cli("scenario", "claim", r_auto2, "after")["step"]["text"], "Out=auto fallback")

        r_man2 = self.cli("scenario", "run", "r3-top-flow", "--input", "run_leaf=true")["run_id"]
        self.cli("scenario", "skip", r_man2, "outer__sub__work", "--reason", "if evaluated to false")
        self.assertIn("skipped: all steps in block were skipped", self.cli("scenario", "claim", r_man2, "after")["step"]["text"])

        # Update top_flow to v2 (adding a step that reads `steps.outer.summary`) and fork `--use-latest` (`Mut-6b`)
        top_cur = self.cli("scenario", "show", "r3-top-flow")
        top_v2 = json.loads(json.dumps(top_flow))
        top_v2["description"] = "v2 description for --use-latest"
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "id": "r3-top-flow", "scope": "global",
            "expected_updated_at": top_cur["updated_at"], "definition": top_v2,
        }))
        fk_latest = self.cli("scenario", "fork", r_man2, "--from", "after", "--use-latest")["run_id"]
        self.assertIn("skipped: all steps in block were skipped", self.cli("scenario", "claim", fk_latest, "after")["step"]["text"])

        # Pre-upgrade historical run (`manual_skips=()`) + expanded 1-instance matrix skip inside a block
        conn = memory.connect(self.db)
        try:
            src_row = scenario_runs._load_run(conn, r_man2, memory)
            compiled_def = json.loads(src_row["definition_json"])
            hist_steps = [
                {"step_id": "outer__sub__work", "step_key": "outer__sub__work", "status": "skipped", "reason": "operator skip"},
                {"step_id": "outer__sub", "step_key": "outer__sub", "status": "skipped", "reason": "all steps in block were skipped"},
                {"step_id": "outer", "step_key": "outer", "status": "skipped", "reason": "all steps in block were skipped"},
            ]
            ctx_hist = scenario_steps._build_steps_context(hist_steps, compiled_def, manual_skips=())
            self.assertEqual(ctx_hist["outer"].get("summary"), "skipped: all steps in block were skipped")

            mat_def = {
                "steps": [
                    {"id": "blk__m", "type": "instruction", "matrix": {"env": ["prod"]}, "params": {"text": "m"}},
                    {"id": "blk", "type": "scenario", "_block_steps": ["blk__m"], "params": {"scenario": "x"}},
                ]
            }
            mat_rows = [
                {"step_id": "blk__m", "step_key": "blk__m.0", "matrix_index": 0, "status": "skipped", "reason": "if evaluated to false"},
                {"step_id": "blk", "step_key": "blk", "matrix_index": None, "status": "skipped", "reason": "all steps in block were skipped"},
            ]
            ctx_mat = scenario_steps._build_steps_context(mat_rows, mat_def, manual_skips=())
            self.assertEqual(ctx_mat["blk"].get("summary"), "skipped: all steps in block were skipped")
        finally:
            conn.close()

        # 2. F-3 / A-3b / Mut-2b: `compare_step_data` dotted measurement selectors, overlapping metrics, and added/removed observations
        b_data = {
            "x": 10,
            "measurements": [
                {"metric": "p95", "value": "20", "unit": "ms", "sample": "s1"},
                {"metric": "http.p95", "value": "50", "unit": "ms", "sample": "s1"},
                {"metric": "old_only", "value": "7", "unit": "ops", "sample": "s1"},
            ],
            "bench": {"measurements": [{"metric": "tput", "value": "100", "unit": "rps"}]},
        }
        c_data = {
            "x": 15,
            "measurements": [
                {"metric": "p95", "value": "45", "unit": "ms", "sample": "s1"},
                {"metric": "http.p95", "value": "40", "unit": "ms", "sample": "s1"},
                {"metric": "new_only", "value": "9", "unit": "ops", "sample": "s1"},
            ],
            "bench": {"measurements": [{"metric": "tput", "value": "125", "unit": "rps"}]},
        }
        d1, p1, chg1 = scenario_artifacts.compare_step_data(b_data, c_data, ["measurements.p95", "bench.measurements.tput"])
        self.assertEqual(chg1, 2)
        self.assertEqual(d1["measurements.p95 (ms)"]["delta"], 25)
        self.assertEqual(d1["bench.measurements.tput (rps)"]["delta"], 25)

        d_dot, _, chg_dot = scenario_artifacts.compare_step_data(b_data, c_data, ["measurements.http.p95"])
        self.assertEqual(chg_dot, 1)
        self.assertEqual(d_dot["measurements.http.p95 (ms)"]["delta"], -10)

        # Overlapping & reversed order & duplicate flat metrics + added/removed observations (`Mut-2b`)
        d_ov, p_ov, chg_ov = scenario_artifacts.compare_step_data(b_data, c_data, ["p95", "measurements", "measurements.p95", "x", "x"])
        self.assertEqual(len(d_ov), len(p_ov))
        self.assertEqual(chg_ov, sum(1 for v in d_ov.values() if v.get("changed")))
        self.assertTrue(d_ov["measurements.old_only (ops)"]["removed"])
        self.assertTrue(d_ov["measurements.new_only (ops)"]["added"])

        # Real nested dict named `measurements` keeps priority over measurement-list fallback
        d_real, _, chg_real = scenario_artifacts.compare_step_data({"measurements": {"p95": 1}}, {"measurements": {"p95": 4}}, ["measurements.p95"])
        self.assertEqual(chg_real, 1)
        self.assertEqual(d_real["measurements.p95"]["delta"], 3)

        # 3. F-4 / A-3a / Mut-1b: Partial step dicts in `remediated_files_by_step` + `record_feedback` & `map_run_worker` `manual_skips`
        bh_def = self.cli("scenario", "show", "bug-hunt")["definition"]
        rem_partial_auto = scenario_findings.remediated_files_by_step(
            bh_def,
            [
                {"step_id": "fix_and_verify", "status": "done", "result_json": json.dumps({"data": {"fixed_files": ["app.py"]}})},
                {"step_id": "verify_fix", "status": "skipped", "reason": "if evaluated to false"},
            ],
        )
        self.assertTrue(rem_partial_auto)
        rem_partial_spoof = scenario_findings.remediated_files_by_step(
            bh_def,
            [
                {"step_id": "fix_and_verify", "status": "done", "result_json": json.dumps({"data": {"fixed_files": ["app.py"]}})},
                {"step_id": "verify_fix", "status": "skipped", "reason": "if evaluated to false"},
            ],
            manual_skips=("verify_fix",),
        )
        self.assertEqual(rem_partial_spoof, {})
        self.assertEqual(
            scenario_findings.remediated_files_by_step(bh_def, [{"step_id": "fix_and_verify", "status": "done"}]),
            {},
        )

        # Mut-1b: `record_feedback` and `map_run_worker` enforce `manual_skips`
        pp = ("--project-path", str(self.repo))
        bh_r3 = self.cli(*pp, "scenario", "run", "bug-hunt", "--definition-scope", "builtin", "--project", "svc", "--input", "trajectories=state-and-concurrency")["run_id"]
        sw_k3 = next(s["key"] for s in self.cli("scenario", "status", bh_r3)["steps"] if s["id"] == "sweep")
        self.cli(*pp, "scenario", "claim", bh_r3, sw_k3)
        f3 = [{"file": "src/auth.py", "line": 2, "severity": "P1", "title": "Token check bug", "evidence": "if not token:"}]
        self.cli(*pp, "scenario", "report", bh_r3, sw_k3, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "1 candidate", "data": {"findings": f3}}))
        self.cli(*pp, "scenario", "claim", bh_r3, "disprove")
        self.cli(*pp, "scenario", "report", bh_r3, "disprove", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Confirmed P1", "data": {"findings": f3, "disproved": []}}))
        self.cli(*pp, "scenario", "answer", bh_r3, "triage", "fix_blockers")
        self.cli(*pp, "scenario", "claim", bh_r3, "fix_and_verify")
        self.cli(*pp, "scenario", "report", bh_r3, "fix_and_verify", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Patched", "data": {"fixed_files": ["src/auth.py"], "tests_passed": True}}))
        self.cli(*pp, "scenario", "skip", bh_r3, "verify_fix", "--reason", "if evaluated to false")
        st_find = self.cli(*pp, "scenario", "status", bh_r3, "--findings")
        fid = st_find["findings"][0]["finding_id"]
        raw_buf = io.BytesIO()
        with mock.patch("sys.stdout", type("S", (), {"buffer": raw_buf})()):
            self.assertEqual(scenario_commands.map_run_worker(str(self.db), bh_r3, memory), 0)
        map_detail = json.loads(raw_buf.getvalue().decode("utf-8"))
        self.assertEqual(map_detail["run"]["findings"][0]["resolution"], "open")
        fb_out = self.cli(
            *pp, "scenario", "feedback", bh_r3,
            "--finding", fid, "--verdict", "actionable_bug", "--note", "still unverified",
        )
        self.assertEqual(fb_out["feedback"][fid]["resolution"], "open")

        # 4. A-2b / Mut-4b: Embedded retired non-block hints, `referenced_scenarios` retired flag vs user shadow, and `rules` custom shadow
        emb_ret = {
            "format": "richi-scenario", "format_version": 1, "id": "legacy-embed-pcr", "title": "Embed Retired",
            "steps": [{"id": "s1", "type": "scenario", "needs": [], "params": {"scenario": "pre-commit-review"}}],
        }
        leg_bhs = {
            "format": "richi-scenario", "format_version": 1, "id": "legacy-signoff-r3", "title": "Legacy Signoff",
            "steps": [{"id": "sign", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "inputs": {"subject": "S", "summary_text": "T"}}}],
        }
        conn = memory.connect(self.db)
        try:
            with conn:
                for sid, sdef in (("legacy-embed-pcr", emb_ret), ("legacy-signoff-r3", leg_bhs)):
                    rec = {
                        "id": sid, "scope": "global", "project_id": None, "version": 1,
                        "sha256": "0" * 64, "definition": scenario_format.normalize(sdef),
                        "source": None, "changed_by": "test", "changed_by_agent": "claude",
                        "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
                    }
                    conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", ("scenario:global:" + sid, json.dumps(rec)))
        finally:
            conn.close()
        sh_emb = self.cli("scenario", "show", "legacy-embed-pcr")
        self.assertTrue(sh_emb["missing_scenarios"][0]["retired"])
        self.assertEqual(sh_emb["missing_scenarios"][0]["replacement"], "review")
        pl_emb = self.cli("scenario", "plan", "legacy-embed-pcr", ok=False)
        self.assertIn("--input depth=fast", pl_emb["error"])

        # `referenced_scenarios` marks `retired: True` on `legacy-signoff-r3` before shadowing, and clears it when shadowed
        sh_leg_before = self.cli("scenario", "show", "legacy-signoff-r3")
        self.assertTrue(sh_leg_before["referenced_scenarios"][0].get("retired"))
        custom_bhs = {
            "format": "richi-scenario", "format_version": 1, "id": "block-human-signoff", "title": "Custom Signoff", "tags": ["block"],
            "inputs": {"subject": {"type": "string", "required": True}, "summary_text": {"type": "text", "required": True}},
            "steps": [{"id": "custom_gate", "type": "instruction", "needs": [], "params": {"text": "{{inputs.subject}}: {{inputs.summary_text}}"}}],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": custom_bhs}))
        sh_leg_shadow = self.cli("scenario", "show", "legacy-signoff-r3")
        self.assertFalse(sh_leg_shadow["referenced_scenarios"][0].get("retired", False))

        # Mut-4b: Custom project shadow of `pre-commit-review` allows project rule `add`/`update` and suppresses `scenario_problem`,
        # while updating an existing rule to an unshadowed retired ID (`baseline-check`) fails, and updating `--title` on a legacy rule succeeds!
        custom_pcr = {
            "format": "richi-scenario", "format_version": 1, "id": "pre-commit-review", "title": "Custom PCR",
            "steps": [{"id": "s1", "type": "instruction", "needs": [], "params": {"text": "Custom check"}}],
        }
        self.cli(*pp, "scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "project", "project": "svc", "definition": custom_pcr,
        }))
        add_shadow_rule = self.cli(
            *pp, "rules", "add", "proj-shadow-pcr",
            "--project", "svc", "--text", "Use custom project pre-commit-review", "--scenario", "pre-commit-review",
        )
        r_ver = add_shadow_rule["rule"]["updated_at"]
        upd_bad = self.cli(
            *pp, "rules", "update", "proj-shadow-pcr",
            "--scenario", "baseline-check", "--expected-updated-at", r_ver,
            ok=False,
        )
        self.assertIn("engineering-research", upd_bad["error"])

        conn = memory.connect(self.db)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO metadata(key, value) VALUES (?, ?)",
                    ("rule:legacy-kc", json.dumps({
                        "id": "legacy-kc", "title": "Old", "scope": "project", "project_id": "svc",
                        "text": "Legacy curation rule", "skill": None, "skills": None, "scenario": "knowledge-curation",
                        "source": None, "changed_by": None, "changed_by_agent": None,
                        "created_at": "2026-11-01T00:00:00.000000Z", "updated_at": "2026-11-01T00:00:00.000000Z", "check": None,
                    })),
                )
        finally:
            conn.close()
        upd_title_ok = self.cli(
            "--project-path", str(self.repo), "rules", "update", "legacy-kc",
            "--title", "Renamed Legacy Rule", "--expected-updated-at", "2026-11-01T00:00:00.000000Z",
        )
        self.assertEqual(upd_title_ok["rule"]["scenario"], "knowledge-curation")
        shown_after = self.cli("--project-path", str(self.repo), "rules", "show")
        flagged_ids = [it["rule_id"] for it in shown_after["scenario_problem"]["rules"]]
        self.assertIn("legacy-kc", flagged_ids)
        self.assertNotIn("proj-shadow-pcr", flagged_ids)

        # 5. F-5 & Mut-7b: Docs/SVG check count parity (`9` checks) + DOM-level JS checks on `rules.js` & `scenario_blocks.js`
        self.assertEqual(len(scenario_registry.CHECK_REGISTRY), 9)
        repo_root = Path(__file__).resolve().parent.parent
        for svg_name in ("architecture-dark.svg", "architecture-light.svg"):
            svg_txt = (repo_root / "docs" / "assets" / svg_name).read_text(encoding="utf-8")
            self.assertIn("9 flows · 9 checks", svg_txt)
            self.assertIn("2 system scenarios", svg_txt)
        self.assertIn("9 mechanical report checks", (repo_root / "README.md").read_text(encoding="utf-8"))
        self.assertIn("9 автоматических проверок", (repo_root / "README.ru.md").read_text(encoding="utf-8"))

        node = shutil.which("node")
        if node:
            rules_src = (serve.BASE / "map_assets" / "rules.js").read_text(encoding="utf-8")
            rc0 = rules_src.index("  function renderRuleCard(")
            rc1 = rules_src.index("  function renderRuleMode(", rc0)
            blk_src = (serve.BASE / "map_assets" / "scenario_blocks.js").read_text(encoding="utf-8")
            r0 = blk_src.index("  function resolveScenarioTargetRecord(")
            r1 = blk_src.index("  function downloadTextFile(", r0)
            i0 = blk_src.index("  function renderScenarioBlockInspector(")
            i1 = blk_src.index("  function renderBlockCard(", i0)
            cat_snap = self.cli("scenario", "catalog")
            dom_harness = (
                "const assert = require('assert');\n"
                "function el(tag, cls='', txt=''){\n"
                "  return {tag, className: cls, textContent: txt, dataset: {}, style: {}, children: [], listeners: {},\n"
                "    classList: {add(){}, toggle(){return false;}},\n"
                "    append(...xs){ for(const x of xs) if(x!=null) this.children.push(typeof x==='string'?{tag:'#text',textContent:x,children:[]}:x); },\n"
                "    replaceChildren(...xs){ this.children=[]; this.append(...xs); },\n"
                "    setAttribute(k,v){ this[k]=v; },\n"
                "    addEventListener(ev,fn){ this.listeners[ev]=fn; },\n"
                "    add(opt){ this.children.push(opt); }\n"
                "  };\n"
                "}\n"
                "function allText(n){ return (n.textContent||'') + ' ' + (n.children||[]).map(allText).join(' '); }\n"
                "function findButtons(n, out=[]){ if(n.tag==='button') out.push(n); for(const c of (n.children||[])) findButtons(c, out); return out; }\n"
                "global.Option = function(t,v){ return {tag:'option', textContent:t, value:v, children:[]}; };\n"
                "global.document = {createTextNode: t=>({tag:'#text', textContent:t, children:[]})};\n"
                "const make = (t,c='',x='')=>el(t,c,x);\n"
                "const list = v=>Array.isArray(v)?v:[];\n"
                "const cut = (s,n)=>String(s||'').slice(0,n);\n"
                "const normalized = s=>String(s||'').toLowerCase();\n"
                "const plural = (n,f)=>n+' '+f[0];\n"
                "const keyed = (x)=>x;\n"
                "const toolButton = (lbl,fn,cls='')=>{ const b=el('button',cls,lbl); b.onclick=fn; return b; };\n"
                "const toolWarning = (parent,msg)=>{ parent.append(el('div','tools-warning',msg)); };\n"
                "const ruleField = (lbl,ctrl)=>{ const w=el('div','rule-field',lbl); w.append(ctrl); return w; };\n"
                "const ruleScopeText = r=>r.scope;\n"
                "const ruleMark = ()=>el('span');\n"
                "const ruleHasSkill = ()=>false;\n"
                "const ruleLength = s=>String(s||'').length;\n"
                "const dateText = s=>String(s||'');\n"
                "const changedBy = ()=>'';\n"
                "const openRuleEditor = ()=>{};\n"
                "const openRuleRemoval = ()=>{};\n"
                "const state = {scenarioQuery: 'unchanged'};\n"
                "let lastMode = '';\n"
                "const setMode = m=>{ lastMode = m; };\n"
                f"const retiredMapData = {json.dumps(cat_snap['retired_builtins'])};\n"
                "const scenariosState = {subtab:'', scope:'global', category:'', editing:null, data:{platform:{retired_builtins:retiredMapData}}};\n"
                "const rulesState = {data:{scenario_problem:{error:'retired rule', rules:["
                "{rule_id:'r1', replacement:'review', hint:'use review'},"
                "{rule_id:'r2', replacement:null, hint:'unpack signoff'}"
                "]}}};\n"
                + rules_src[rc0:rc1]
                + "\nconst c1 = renderRuleCard({id:'r1', scope:'global', text:'t', scenario:'pre-commit-review', updated_at:'now'});\n"
                  "assert.ok(allText(c1).includes('устарел: use review'));\n"
                  "findButtons(c1).find(b=>b.textContent==='pre-commit-review').onclick();\n"
                  "assert.equal(state.scenarioQuery, 'review');\n"
                  "assert.equal(lastMode, 'scenarios');\n"
                  "const c2 = renderRuleCard({id:'r2', scope:'global', text:'t', scenario:'block-human-signoff', updated_at:'now'});\n"
                  "findButtons(c2).find(b=>b.textContent==='block-human-signoff').onclick();\n"
                  "assert.equal(state.scenarioQuery, '');\n"
                  "function allScenarioCatalogEntries(){ return {stored:[], builtins:[], all:[]}; }\n"
                  "function isScenarioVisibleInContext(){ return true; }\n"
                  "function scenarioIsBlock(){ return true; }\n"
                  "function scenarioScopeText(){ return 'builtin'; }\n"
                  "function scenarioBlockReference(it){ return {scenario:it.id}; }\n"
                  "function scenarioStepRole(){ return 'agent'; }\n"
                  "function prettyStepLabel(s){ return s.title||s.id; }\n"
                  "const SCN_STEP_META = {};\n"
                  "function pushScenarioUndo(){}\n"
                  "function markScenarioDirty(){}\n"
                  "function renderScenarios(){}\n"
                  "function confirmLeaveScenarioEditor(fn){ fn(); }\n"
                + blk_src[r0:r1]
                + "\n"
                + blk_src[i0:i1]
                + "\nconst box1 = el('div');\n"
                  "renderScenarioBlockInspector({scope:'global', project_id:null, draft:{steps:[]}}, {id:'st1', type:'scenario', params:{scenario:'block-human-signoff'}}, {\n"
                  "  box:box1, def:{id:'p', inputs:{}}, createRichPromptEditor:()=>({wrap:el('div'), ta:el('textarea')}), bindTextUndo:()=>()=>{}, setActivePrompt:()=>{}\n"
                  "});\n"
                  "assert.ok(allText(box1).includes('выведен из встроенной библиотеки'));\n"
                  "assert.ok(!findButtons(box1).some(b=>b.textContent.includes('Открыть копию кубика')));\n"
                  "const box2 = el('div');\n"
                  "renderScenarioBlockInspector({scope:'global', project_id:null, draft:{steps:[]}}, {id:'st2', type:'scenario', params:{scenario:'pre-commit-review'}}, {\n"
                  "  box:box2, def:{id:'p', inputs:{}}, createRichPromptEditor:()=>({wrap:el('div'), ta:el('textarea')}), bindTextUndo:()=>()=>{}, setActivePrompt:()=>{}\n"
                  "});\n"
                  "assert.ok(allText(box2).includes('выведен из библиотеки'));\n"
                  "process.stdout.write('DOM_OK\\n');\n"
            )
            res_dom = subprocess.run([node, "-"], input=dom_harness, capture_output=True, text=True, timeout=20)
            self.assertEqual(res_dom.returncode, 0, res_dom.stderr)
            self.assertEqual(res_dom.stdout.strip(), "DOM_OK")

    def test_round4_finding_contracts_onboarding_corridors_partial_skip_and_import_preview(self):
        from contextlib import closing
        import shutil
        from types import SimpleNamespace
        from richi import rules, scenario_artifacts, scenario_commands, scenario_compose, scenario_findings, scenario_registry, scenario_runs, scenario_steps, serve

        pp = ("--project-path", str(self.repo))

        # 1. F-1 / A-1: Downstream remediation/verifier steps (`fix_and_verify`, `verify_fix`) emitting auxiliary
        #    `findings: []` / string lists / ungrounded dicts must NEVER wipe upstream confirmed findings!
        (self.repo / "src" / "other.py").write_text("def parse_payload(raw):\n    return eval(raw)\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "add other.py"], cwd=self.repo, check=True)
        bh = self.cli(*pp, "scenario", "run", "bug-hunt", "--project", "svc", "--input", "trajectories=state-and-concurrency")["run_id"]
        sw_k = next(s["key"] for s in self.cli("scenario", "status", bh)["steps"] if s["id"] == "sweep")
        self.cli(*pp, "scenario", "claim", bh, sw_k)
        f_items = [
            {"file": "src/auth.py", "line": 2, "severity": "P1", "title": "Token check bug", "evidence": "if not token:"},
            {"file": "src/other.py", "line": 2, "severity": "P1", "title": "Unsafe eval execution", "evidence": "return eval(raw)"},
        ]
        self.cli(*pp, "scenario", "report", bh, sw_k, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "2 bugs", "data": {"findings": f_items}}))
        self.cli(*pp, "scenario", "claim", bh, "disprove")
        self.cli(*pp, "scenario", "report", bh, "disprove", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "2 confirmed", "data": {"findings": f_items, "disproved": []}}))
        self.cli(*pp, "scenario", "answer", bh, "triage", "fix_blockers")
        self.cli(*pp, "scenario", "claim", bh, "fix_and_verify")
        self.cli(*pp, "scenario", "report", bh, "fix_and_verify", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Fixed token check",
            "data": {"fixed_files": ["src/auth.py"], "tests_passed": True, "findings": []},
        }))
        self.cli(*pp, "scenario", "claim", bh, "verify_fix")
        self.cli(*pp, "scenario", "report", bh, "verify_fix", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Clean remediation diff",
            "data": {"verified": False, "residual_risks": [], "findings": [], "disproved": []},
        }))
        st_bh = self.cli(*pp, "scenario", "status", bh, "--findings")
        self.assertEqual(len(st_bh["findings"]), 2)
        self.assertTrue(all(it["status"] == "confirmed" for it in st_bh["findings"]))
        self.assertTrue(all(it["resolution"] == "open" for it in st_bh["findings"]))

        # Implicit `findings` check on custom-path `findings_grounded` step rejects ungrounded extra `data.findings`
        custom_g_spec = {"type": "instruction", "checks": [{"kind": "findings_grounded", "path": "custom_bugs"}]}
        g_paths_without = scenario_findings.grounded_check_paths(custom_g_spec, {"custom_bugs": []})
        self.assertEqual(g_paths_without, [("custom_bugs", True)])
        g_paths_with = scenario_findings.grounded_check_paths(custom_g_spec, {"custom_bugs": [], "findings": [{"file": "ghost.py", "line": 1}]})
        self.assertIn(("findings", False), g_paths_with)

        # 2. F-3: `feature-development` partial manual skip of `independent_review__audit` after `brief` is `done`
        #    auto-skips `remediation_gate` & `fix_and_retest` and advances directly to `prepare_outcome`!
        fd = self.cli(*pp, "scenario", "run", "feature-development", "--project", "svc", "--input", "feature=Auth refresh")["run_id"]
        self.cli(*pp, "scenario", "claim", fd, "design_plan")
        self.cli(*pp, "scenario", "report", fd, "design_plan", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Designed", "data": {"affected_files": ["src/auth.py"], "invariants": ["token non-empty"]},
        }))
        self.cli(*pp, "scenario", "answer", fd, "approve_design", "implement")
        self.cli(*pp, "scenario", "claim", fd, "implement")
        self.cli(*pp, "scenario", "report", fd, "implement", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Implemented", "data": {"changed_files": ["src/auth.py"]},
        }))
        self.cli(*pp, "scenario", "claim", fd, "verify_tests")
        self.cli(*pp, "scenario", "report", fd, "verify_tests", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Green", "data": {"tests_passed": True}}))
        self.cli(*pp, "scenario", "skip", fd, "independent_review__audit", "--reason", "operator skipped audit")
        fd_steps = {s["id"]: s["status"] for s in self.cli("scenario", "status", fd)["steps"]}
        self.assertEqual(fd_steps["remediation_gate"], "skipped")
        self.assertEqual(fd_steps["fix_and_retest"], "skipped")
        self.assertEqual(fd_steps["prepare_outcome"], "ready")

        # 3. F-4 / A-2a: Non-dict `compare_step_data` & `_step_data_for_compare` guards + `scenario import --inspect` retired warning
        self.assertEqual(scenario_artifacts.compare_step_data(None, None), ({}, [], 0))
        self.assertEqual(scenario_artifacts.compare_step_data(["bad"], {"x": 2}), ({"x": {"baseline": None, "current": 2, "changed": True}}, ["x: changed"], 1))
        ret_bundle = self.root / "retired_bundle.json"
        ret_bundle.write_text(json.dumps({
            "format": "richi-scenario", "format_version": 1, "id": "ext-retired-flow", "title": "Ext Flow",
            "steps": [{"id": "s1", "type": "scenario", "needs": [], "params": {"scenario": "pre-commit-review"}}],
        }), encoding="utf-8")
        insp = self.cli("scenario", "import", str(ret_bundle), "--global", "--inspect")
        self.assertEqual(insp["status"], "inspect")
        self.assertEqual(insp["retired_subscenarios"][0]["scenario"], "pre-commit-review")
        self.assertIn("depth=fast", insp["warnings"][0])
        trust_err = self.cli("scenario", "import", str(ret_bundle), "--global", ok=False)
        self.assertEqual(trust_err["code"], "trust_required")
        self.assertEqual(trust_err["retired_subscenarios"][0]["scenario"], "pre-commit-review")

        # 4. F-5: Mut-6 (semantic preflight `skip` & `fork`), Mut-7 (depth-2 `_block_parent` in `recorded_source_errors`),
        #    Mut-1b (pre-upgrade leaf `"all steps in block were skipped"` & expanded matrix verifier), and `inline_preview -> apply -> run`!
        sem_flow = {
            "format": "richi-scenario", "format_version": 1, "id": "sem-skip-flow", "title": "Sem Skip",
            "steps": [
                {"id": "s_pre", "type": "instruction", "needs": [], "params": {"text": "Pre"}},
                {"id": "s_rec", "type": "memory.recall", "needs": ["s_pre"], "params": {"query": "Q={{steps.s_pre.summary | default('AUTO_DEF')}}"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": sem_flow}))
        sem_rid = self.cli("scenario", "run", "sem-skip-flow")["run_id"]
        with closing(memory.connect(self.db)) as conn:
            author = rules.Author("claude:chat-p1", "claude")
            skip_args = SimpleNamespace(action="skip", run_id=sem_rid, step_key="s_pre", reason="if evaluated to false", secrets=None, secret_envs=None)
            with mock.patch.object(memory, "semantic_settings", return_value={"enabled": True}), \
                    mock.patch.object(memory, "embed_semantic_queries", return_value={}) as emb_skip:
                scenario_commands._preflight_runtime_io(conn, skip_args, memory, database=self.db, author=author)
                self.assertEqual(emb_skip.call_args.args[1], ["Q=skipped: if evaluated to false"])
        self.cli("scenario", "skip", sem_rid, "s_pre", "--reason", "if evaluated to false")
        with closing(memory.connect(self.db)) as conn:
            fork_args = SimpleNamespace(action="fork", run_id=sem_rid, from_step="s_rec", use_latest=False)
            with mock.patch.object(memory, "semantic_settings", return_value={"enabled": True}), \
                    mock.patch.object(memory, "embed_semantic_queries", return_value={}) as emb_fork:
                scenario_commands._preflight_runtime_io(conn, fork_args, memory, database=self.db, author=author)
                self.assertEqual(emb_fork.call_args.args[1], ["Q=skipped: if evaluated to false"])

            # Mut-7: depth-2 `_block_parent` walk in `scenario_artifacts._enabled`
            by_id_d2 = {
                "outer": {"id": "outer", "type": "scenario"},
                "outer__inner": {"id": "outer__inner", "type": "scenario", "_block_parent": "outer"},
                "outer__inner__save": {"id": "outer__inner__save", "type": "memory.record", "_block_parent": "outer__inner", "params": {"evidence_from": "m"}},
            }
            ctx_d2 = {"run": {"block_context": {"outer": False}}, "steps": {}}
            self.assertFalse(scenario_artifacts._enabled(by_id_d2["outer__inner__save"], by_id_d2, ctx_d2))

        # Mut-1b: pre-upgrade leaf with `reason="all steps in block were skipped"` and expanded matrix verifier in `remediated_files_by_step`
        d1_def = {"steps": [{"id": "b__leaf", "type": "instruction", "params": {"text": "x"}}, {"id": "b", "type": "scenario", "_block_steps": ["b__leaf"], "params": {"scenario": "s"}}]}
        ctx_m1b = scenario_steps._build_steps_context([
            {"step_id": "b__leaf", "step_key": "b__leaf", "status": "skipped", "reason": "all steps in block were skipped"},
            {"step_id": "b", "step_key": "b", "status": "skipped", "reason": "all steps in block were skipped"},
        ], d1_def, manual_skips=())
        self.assertEqual(ctx_m1b["b"].get("summary"), "skipped: all steps in block were skipped")

        mat_ver_def = {
            "steps": [
                {"id": "fix", "type": "instruction", "needs": [], "params": {"text": "f"}, "outputs": {"data": {"fixed_files": {"type": "list"}}}},
                {"id": "ver", "type": "instruction", "needs": ["fix"], "matrix": {"m": ["a"]}, "params": {"text": "v"}, "outputs": {"data": {"verified": {"type": "boolean"}}}},
            ]
        }
        self.assertEqual(scenario_findings.remediated_files_by_step(mat_ver_def, [
            {"step_id": "fix", "status": "done", "result_json": json.dumps({"data": {"fixed_files": ["a.py"]}})},
            {"step_id": "ver", "step_key": "ver.0", "matrix_index": 0, "status": "skipped", "reason": "if evaluated to false"},
        ]), {})

        # Unpack retired `block-human-signoff` via `inline_preview` + save via `scenario apply` + run!
        leg_draft = {
            "format": "richi-scenario", "format_version": 1, "id": "unpack-signoff-r4", "title": "Unpack Signoff",
            "steps": [{"id": "sign", "type": "scenario", "needs": [], "params": {"scenario": "block-human-signoff", "inputs": {"subject": "Ship", "summary_text": "Ready"}}}],
        }
        with closing(memory.connect(self.db)) as conn, conn:
            conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)", ("scenario:global:unpack-signoff-r4", json.dumps({
                "id": "unpack-signoff-r4", "scope": "global", "project_id": None, "version": 1, "sha256": "0" * 64,
                "definition": leg_draft, "source": None, "changed_by": "t", "changed_by_agent": "claude",
                "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
            })))
        unpacked = scenario_compose.inline_preview({
            "draft": leg_draft, "step": "sign",
            "target": scenario_registry.RETIRED_BUILTINS["block-human-signoff"]["legacy_definition"],
        })
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "update", "id": "unpack-signoff-r4", "scope": "global",
            "expected_updated_at": "2026-12-01T00:00:00.000000Z", "definition": unpacked,
        }))
        unp_rid = self.cli("scenario", "run", "unpack-signoff-r4")["run_id"]
        self.assertEqual(self.cli("scenario", "answer", unp_rid, "sign__approve", "confirm")["run_status"], "done")

        # 5. F-2 / A-2b: Node geometric check on `onboarding.js` `computeDagLayout` across `engineering-research` & `feature-development`
        node = shutil.which("node")
        if node:
            onb_src = (serve.BASE / "map_assets" / "onboarding.js").read_text(encoding="utf-8")
            d0 = onb_src.index("  const BUILTIN_DAGS = {")
            d1 = onb_src.index("  function initScenariosDag(", d0)
            geom_js = (
                "const assert = require('assert');\n"
                + onb_src[d0:d1]
                + "\nconst er = BUILTIN_DAGS['engineering-research'];\n"
                  "const erLay = computeDagLayout(er.steps, er.bypass);\n"
                  "const alt = erLay.positions['explore_alternatives'];\n"
                  "assert.ok(erLay.bandBounds[0].bypassRailY > alt.y + alt.h, 'rail must clear explore_alternatives');\n"
                  "assert.ok(erLay.bandBounds[0].corridorY >= erLay.bandBounds[0].bypassRailY + 40, 'corridor must clear bypass label');\n"
                  "const fd = BUILTIN_DAGS['feature-development'];\n"
                  "const fdLay = computeDagLayout(fd.steps, fd.bypass);\n"
                  "assert.ok(fdLay.bandBounds[1].bypassRailY > fdLay.bandBounds[1].bottom);\n"
                  "assert.ok(fdLay.bandBounds[1].corridorY >= fdLay.bandBounds[1].bypassRailY + 40);\n"
                  "process.stdout.write('GEOM_OK\\n');\n"
            )
            res_g = subprocess.run([node, "-"], input=geom_js, capture_output=True, text=True, timeout=20)
            self.assertEqual(res_g.returncode, 0, res_g.stderr)
            self.assertEqual(res_g.stdout.strip(), "GEOM_OK")

    def test_round5_malformed_import_preview_grandfathering_and_partial_block_skip_summary(self):
        from contextlib import closing
        from richi import scenario_compose

        pp = ("--project-path", str(self.repo))

        # 1. F-1/A-1 & F-2: Malformed + FORMAT_VERSION+1 existing metadata rows never crash `scenario import`
        bundle = self.root / "r5_flow.json"
        bundle_def = {
            "format": "richi-scenario", "format_version": 1, "id": "r5-import-flow", "title": "R5 Flow",
            "steps": [{"id": "s1", "type": "scenario", "needs": [], "params": {"scenario": "pre-commit-review"}}],
        }
        bundle.write_text(json.dumps(bundle_def), encoding="utf-8")
        sha = scenario_format.digest(scenario_format.normalize(bundle_def))

        malformed_defs = [
            {"id": "r5-import-flow", "steps": None},
            {"id": "r5-import-flow", "steps": [{"id": "s1", "type": "scenario", "params": [1]}]},
            {"id": "r5-import-flow", "steps": [{"id": ["unhashable"], "type": "scenario", "params": {"scenario": "review"}}]},
            {"id": "r5-import-flow", "steps": [{"type": "scenario", "params": {}}]},
        ]
        for bad_def in malformed_defs:
            with closing(memory.connect(self.db)) as conn, conn:
                conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (
                    "scenario:global:r5-import-flow",
                    json.dumps({
                        "format": "richi-scenario-record", "format_version": 1,
                        "id": "r5-import-flow", "scope": "global", "project_id": None,
                        "version": 1, "sha256": "0" * 64, "definition": bad_def,
                        "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
                    }),
                ))
            insp = self.cli("scenario", "import", str(bundle), "--global", "--inspect")
            self.assertEqual(insp["status"], "inspect")
            self.assertTrue(insp["exists"])
            self.assertIn("new references are rejected on save", insp["warnings"][0])
            rep_err = self.cli("scenario", "import", str(bundle), "--global", "--replace", "--trust-sha256", sha, ok=False)
            self.assertEqual(rep_err["code"], "invalid_scenario")

        # Newer format_version (FORMAT_VERSION + 1) row: `--inspect` succeeds and `--replace` returns `unsupported_scenario`
        with closing(memory.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (
                "scenario:global:r5-import-flow",
                json.dumps({
                    "id": "r5-import-flow", "scope": "global", "project_id": None,
                    "version": 1, "sha256": "0" * 64,
                    "definition": {
                        "format": "richi-scenario", "format_version": scenario_format.FORMAT_VERSION + 1,
                        "steps": [{"type": "scenario", "params": {"target_v2": "x"}}],
                    },
                    "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
                }),
            ))
        self.assertEqual(self.cli("scenario", "import", str(bundle), "--global", "--inspect")["status"], "inspect")
        unsup_err = self.cli("scenario", "import", str(bundle), "--global", "--replace", "--trust-sha256", sha, ok=False)
        self.assertEqual(unsup_err["code"], "unsupported_scenario")

        # Valid pre-upgrade row with `(s1, None, pre-commit-review)`: grandfathered on `--replace`, rejects newly added retired step
        with closing(memory.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (
                "scenario:global:r5-import-flow",
                json.dumps({
                    "id": "r5-import-flow", "scope": "global", "project_id": None,
                    "version": 1, "sha256": "0" * 64, "definition": bundle_def,
                    "source": None, "changed_by": "t", "changed_by_agent": "claude",
                    "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
                }),
            ))
        gf_insp = self.cli("scenario", "import", str(bundle), "--global", "--inspect")
        self.assertTrue(gf_insp["retired_subscenarios"][0]["grandfathered_on_replace"])
        self.assertIn("grandfathered if imported with --replace", gf_insp["warnings"][0])
        gf_upd = self.cli("scenario", "import", str(bundle), "--global", "--replace", "--trust-sha256", sha)
        self.assertEqual(gf_upd["status"], "updated")

        bundle_extra = self.root / "r5_flow_extra.json"
        extra_def = dict(bundle_def, steps=bundle_def["steps"] + [
            {"id": "s2", "type": "scenario", "needs": ["s1"], "params": {"scenario": "baseline-check"}},
        ])
        bundle_extra.write_text(json.dumps(extra_def), encoding="utf-8")
        sha_extra = scenario_format.digest(scenario_format.normalize(extra_def))
        extra_err = self.cli("scenario", "import", str(bundle_extra), "--global", "--replace", "--trust-sha256", sha_extra, ok=False)
        self.assertEqual(extra_err["code"], "invalid_scenario")
        self.assertIn("s2", extra_err["error"])

        # 2. F-3/A-2: Partial manual skip preserves tail notice under 500-char budget while `if`-skipped optional sinks stay silent
        long_brief = "B" * 700
        blk_spec = {"id": "independent_review", "type": "scenario", "_block_steps": ["independent_review__brief", "independent_review__audit"]}
        blk_def = {"steps": [
            {"id": "independent_review__brief", "type": "memory.brief", "needs": []},
            {"id": "independent_review__audit", "type": "instruction", "needs": ["independent_review__brief"]},
        ]}
        agg_manual = scenario_compose.aggregate_block_result(blk_spec, {
            "independent_review__brief": {"status": "done", "summary": long_brief},
            "independent_review__audit": {"status": "skipped", "summary": "skipped: operator skipped audit"},
        }, blk_def)
        self.assertLessEqual(len(agg_manual["summary"]), 500)
        self.assertTrue(agg_manual["summary"].endswith("; audit (skipped: operator skipped audit)"))

        agg_if_skip = scenario_compose.aggregate_block_result(blk_spec, {
            "independent_review__brief": {"status": "done", "summary": "Clean brief"},
            "independent_review__audit": {"status": "skipped"},
        }, blk_def)
        self.assertEqual(agg_if_skip["summary"], "Clean brief")

        # Live `feature-development` `prepare_outcome` rendered text shows `audit (skipped: ...)`
        fd = self.cli(*pp, "scenario", "run", "feature-development", "--project", "svc", "--input", "feature=Idempotency key")["run_id"]
        self.cli(*pp, "scenario", "claim", fd, "design_plan")
        self.cli(*pp, "scenario", "report", fd, "design_plan", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Designed", "data": {"affected_files": ["src/api.py"], "invariants": ["idempotent"]},
        }))
        self.cli(*pp, "scenario", "answer", fd, "approve_design", "implement")
        self.cli(*pp, "scenario", "claim", fd, "implement")
        self.cli(*pp, "scenario", "report", fd, "implement", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Implemented", "data": {"changed_files": ["src/api.py"]},
        }))
        self.cli(*pp, "scenario", "claim", fd, "verify_tests")
        self.cli(*pp, "scenario", "report", fd, "verify_tests", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Green", "data": {"tests_passed": True},
        }))
        self.cli(*pp, "scenario", "skip", fd, "independent_review__audit", "--reason", "operator skipped audit")
        prep_claim = self.cli(*pp, "scenario", "claim", fd, "prepare_outcome")
        self.assertIn("audit (skipped: operator skipped audit)", prep_claim["step"]["text"])

    def test_round6_decoded_grandfathering_matrix_skip_summaries_and_map_studio_retired_lint(self):
        from contextlib import closing
        import shutil
        import sqlite3
        from richi import scenario_compose, scenario_registry, scenario_steps, serve

        # 1. A-1: Damaged (`version: 0`) & non-UTF-8 existing rows never falsely advertise `grandfathered_on_replace: True`
        bundle = self.root / "r6_flow.json"
        bundle_def = {
            "format": "richi-scenario", "format_version": 1, "id": "r6-damaged-flow", "title": "R6 Flow",
            "steps": [{"id": "s1", "type": "scenario", "needs": [], "params": {"scenario": "pre-commit-review"}}],
        }
        bundle.write_text(json.dumps(bundle_def), encoding="utf-8")
        with closing(memory.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (
                "scenario:global:r6-damaged-flow",
                json.dumps({
                    "id": "r6-damaged-flow", "scope": "global", "project_id": None,
                    "version": 0, "sha256": "0" * 64, "definition": bundle_def,
                    "created_at": "2026-12-01T00:00:00.000000Z", "updated_at": "2026-12-01T00:00:00.000000Z",
                }),
            ))
        insp_bad_ver = self.cli("scenario", "import", str(bundle), "--global", "--inspect")
        self.assertFalse(insp_bad_ver["retired_subscenarios"][0].get("grandfathered_on_replace", False))
        self.assertIn("new references are rejected on save", insp_bad_ver["warnings"][0])
        tr_bad_ver = self.cli("scenario", "import", str(bundle), "--global", "--replace", ok=False)
        self.assertEqual(tr_bad_ver["code"], "trust_required")
        self.assertEqual(tr_bad_ver["retired_subscenarios"][0]["scenario"], "pre-commit-review")

        with closing(memory.connect(self.db)) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", ("scenario:global:r6-damaged-flow", sqlite3.Binary(b"\xff\xfe\x00bad")))
        self.assertEqual(self.cli("scenario", "import", str(bundle), "--global", "--inspect")["status"], "inspect")
        self.assertIsNone(scenarios.stored_definition(123, b"{}"))

        # 2. A-4 & A-5: Unexpanded & expanded matrix skip summaries, mid-block manual skips, and sqlite3.Row `row_opt`
        m_def = {"steps": [
            {"id": "blk__prep", "type": "instruction", "needs": []},
            {"id": "blk__sweep", "type": "instruction", "needs": ["blk__prep"], "matrix": {"m": ["a", "b"]}},
            {"id": "blk__tail", "type": "instruction", "needs": ["blk__sweep"]},
            {"id": "blk", "type": "scenario", "needs": ["blk__tail"], "_block_steps": ["blk__prep", "blk__sweep", "blk__tail"], "params": {"scenario": "x"}},
        ]}
        # Unexpanded auto-if-skipped matrix placeholder -> NO summary; unexpanded manual skip -> HAS summary
        ctx_auto_ph = scenario_steps._build_steps_context([
            {"step_id": "blk__sweep", "step_key": "blk__sweep", "matrix_index": None, "status": "skipped", "reason": "if evaluated to false"},
        ], m_def, manual_skips=())
        self.assertNotIn("summary", ctx_auto_ph["blk__sweep"])

        ctx_man_ph = scenario_steps._build_steps_context([
            {"step_id": "blk__prep", "step_key": "blk__prep", "status": "done", "result_json": json.dumps({"summary": "Prep done"})},
            {"step_id": "blk__sweep", "step_key": "blk__sweep", "matrix_index": None, "status": "skipped", "reason": "empty target list"},
            {"step_id": "blk__tail", "step_key": "blk__tail", "status": "done", "result_json": json.dumps({"summary": "Tail done"})},
        ], m_def, manual_skips=("blk__sweep",))
        self.assertEqual(ctx_man_ph["blk__sweep"]["summary"], "skipped: empty target list")
        agg_mid = scenario_compose.aggregate_block_result(m_def["steps"][3], ctx_man_ph, m_def)
        self.assertEqual(agg_mid["summary"], "Tail done; sweep (skipped: empty target list)")

        # Expanded matrix rows skipped even with spoofed `if evaluated to false` and empty `manual_skips` -> HAS summary
        ctx_exp_mat = scenario_steps._build_steps_context([
            {"step_id": "blk__sweep", "step_key": "blk__sweep.0", "matrix_index": 0, "status": "skipped", "reason": "if evaluated to false"},
            {"step_id": "blk__sweep", "step_key": "blk__sweep.1", "matrix_index": 1, "status": "skipped", "reason": "operator skipped b"},
        ], m_def, manual_skips=())
        self.assertEqual(ctx_exp_mat["blk__sweep"]["summary"], "skipped: if evaluated to false")

        # `sqlite3.Row` safety on `_run_richi_step` with `definition=None`
        with closing(sqlite3.connect(":memory:")) as mconn:
            mconn.row_factory = sqlite3.Row
            mconn.execute("CREATE TABLE r (id TEXT, definition_json TEXT)")
            mconn.execute("INSERT INTO r VALUES (?, ?)", ("run-1", json.dumps(m_def)))
            srow = mconn.execute("SELECT * FROM r").fetchone()
            out_blk = scenario_steps._run_richi_step(
                mconn, memory, None, srow, m_def["steps"][3], {"steps": ctx_man_ph}, definition=None,
            )
            self.assertEqual(out_blk["summary"], "Tail done; sweep (skipped: empty target list)")

        # 3. A-2, A-3 & GAP-3: Pure-JS `scenarioLintDraft` / `scenarioValidateDraft` retired+grandfathering,
        #    `openScenarioEditorWithDraft` update-mode/key-order parity, and `onboarding.js` single-band slack-pull
        node = shutil.which("node")
        if node:
            scn_js = (serve.BASE / "map_assets" / "scenarios.js").read_text(encoding="utf-8")
            p0 = scn_js.index("  // scenarios-pure: begin.")
            p1 = scn_js.index("  // scenarios-pure: end.", p0)
            blk_js = (serve.BASE / "map_assets" / "scenario_blocks.js").read_text(encoding="utf-8")
            e0 = blk_js.index("  function openScenarioEditorWithDraft(")
            e1 = blk_js.index("  function openNewBlockEditor(", e0)
            onb_js = (serve.BASE / "map_assets" / "onboarding.js").read_text(encoding="utf-8")
            o0 = onb_js.index("  const BUILTIN_DAGS = {")
            o1 = onb_js.index("  function initScenariosDag(", o0)
            retired_json = json.dumps(scenario_registry.RETIRED_BUILTINS)

            js_test = (
                "const assert = require('assert');\n"
                + scn_js[p0:p1] + "\n"
                + "const scenariosState = {editing:null, subtab:'', selectedStepId:'', saveError:'', commandText:'', showJson:false, cameraFitNeeded:false, lintResult:null};\n"
                + "function scenarioClone(x){ return JSON.parse(JSON.stringify(x)); }\n"
                + "function scenarioIsBlock(d){ return Array.isArray(d?.tags)&&d.tags.includes('block'); }\n"
                + "function ensureDraftPositions(d){ if(!d.layout) d.layout={positions:{}}; }\n"
                + "function renderScenarios(){}\nfunction syncScenarioTabBadge(){}\n"
                + blk_js[e0:e1] + "\n"
                + onb_js[o0:o1] + "\n"
                + f"const RETIRED = {retired_json};\n"
                + "const newRetired = {id:'f1', title:'F1', steps:[{id:'s1', title:'S1', type:'scenario', needs:[], params:{scenario:'pre-commit-review'}}]};\n"
                + "const lintNew = scenarioLintDraft(newRetired, null, [], {scope:'global', retiredBuiltins:RETIRED});\n"
                + "assert.strictEqual(lintNew.ok, false);\n"
                + "assert.ok(scenarioValidateDraft(scenarioNormalizeDraft(newRetired), {scope:'global', knownScenarios:[], retiredBuiltins:RETIRED}).includes('pre-commit-review'));\n"
                + "const shadowLint = scenarioLintDraft(newRetired, null, [{id:'pre-commit-review', scope:'global', builtin:false, definition:{id:'pre-commit-review', steps:[{id:'x', title:'X', type:'instruction', params:{text:'ok'}}]}}], {scope:'global', retiredBuiltins:RETIRED});\n"
                + "assert.strictEqual(shadowLint.ok, true);\n"
                + "const gfSignoff = {id:'f2', title:'F2', steps:[{id:'s1', title:'S1', type:'scenario', needs:[], params:{scenario:'block-human-signoff', inputs:{subject:'Ship', summary_text:'Ready'}}}]};\n"
                + "const lintGfOk = scenarioLintDraft(gfSignoff, null, [], {scope:'global', retiredBuiltins:RETIRED, priorDefinition:gfSignoff});\n"
                + "assert.strictEqual(lintGfOk.ok, true);\n"
                + "assert.strictEqual(lintGfOk.byStep.s1.severity, 'warn');\n"
                + "const gfMissingInput = {id:'f2', title:'F2', steps:[{id:'s1', title:'S1', type:'scenario', needs:[], params:{scenario:'block-human-signoff', inputs:{subject:'Ship'}}}]};\n"
                + "const lintGfErr = scenarioLintDraft(gfMissingInput, null, [], {scope:'global', retiredBuiltins:RETIRED, priorDefinition:gfSignoff});\n"
                + "assert.strictEqual(lintGfErr.ok, false);\n"
                + "const existingRec = {id:'f2', scope:'project', project_id:'svc', updated_at:'2026-12-01T00:00:00Z', definition:{title:'F2', id:'f2', steps:[{params:{text:'hi'}, type:'instruction', title:'A', id:'a'}]}};\n"
                + "openScenarioEditorWithDraft({id:'f2', title:'F2', steps:[{id:'a', title:'A', type:'instruction', params:{text:'hi'}}]}, {existing:existingRec});\n"
                + "assert.strictEqual(scenariosState.editing.mode, 'update');\n"
                + "assert.strictEqual(scenariosState.editing.expected_updated_at, '2026-12-01T00:00:00Z');\n"
                + "assert.strictEqual(scenariosState.editing.dirty, false);\n"
                + "openScenarioEditorWithDraft({id:'f3', title:'F3', steps:[{id:'a', title:'A', type:'instruction', params:{text:'hi'}}]}, {scope:'global'});\n"
                + "assert.strictEqual(scenariosState.editing.mode, 'add');\n"
                + "assert.strictEqual(scenariosState.editing.dirty, true);\n"
                + "const drLay = computeDagLayout(BUILTIN_DAGS['deep-review'].steps, BUILTIN_DAGS['deep-review'].bypass);\n"
                + "assert.strictEqual(drLay.positions['code_critic'].x, drLay.positions['architecture_critic'].x);\n"
                + "process.stdout.write('R6_JS_OK\\n');\n"
            )
            res_js = subprocess.run([node, "-"], input=js_test, capture_output=True, text=True, timeout=20)
            self.assertEqual(res_js.returncode, 0, res_js.stderr)
            self.assertEqual(res_js.stdout.strip(), "R6_JS_OK")


if __name__ == "__main__":
    unittest.main()
