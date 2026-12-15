"""Tests for built-in scenario templates, scenario categories, Map HTTP category CRUD, and anti-clutter Catalog UI."""
from contextlib import closing, redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from cli_environment import cli_environment
from richi import map_access, memory, scenario_format, scenario_registry, scenarios, serve

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIOS_JS = serve.BASE / "map_assets" / "scenarios.js"
BLOCKS_JS = serve.BASE / "map_assets" / "scenario_blocks.js"


def _extract_pure_js(path: Path, begin_marker: str, end_marker: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(begin_marker)
    end = text.index(end_marker)
    return text[start:end]


class BuiltinTemplatesAndCategoriesCLITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="richi-scn-cats-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.db = self.root / "store.sqlite"
        self.repo = self.root / "svc-repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(self.repo), check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "service.py").write_text(
            "def handle(req):\n    # TODO: check boundary\n    return req['user']\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "other.py").write_text(
            "def calc(x):\n    return x + 1\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(self.repo), check=True)

        self.cli("init", chat=None)
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Service")

    def cli(self, *args, stdin_text=None, chat="antigravity:scn-cat-chat", ok=True, db=None):
        target_db = db or self.db
        argv = ["--compact-json", "--db", str(target_db)]
        if chat:
            argv.extend(["--chat", chat])
        argv.extend(args)
        env = cli_environment(self.root)
        if chat:
            env["ANTIGRAVITY_AGENT"] = "1"
        out, err = io.StringIO(), io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO((stdin_text or "").encode("utf-8")), encoding="utf-8")
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("sys.stdin", stdin),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                rc = memory.main(argv)
            except SystemExit as exc:
                rc = int(exc.code) if isinstance(exc.code, int) else 1
        stdout_txt, stderr_txt = out.getvalue(), err.getvalue()
        if ok:
            self.assertEqual(rc, 0, f"stdout={stdout_txt}\nstderr={stderr_txt}")
            return json.loads(stdout_txt)
        self.assertNotEqual(rc, 0, f"expected failure, got 0: {stdout_txt}")
        return json.loads(stderr_txt or stdout_txt)

    def test_interactive_onboarding_skips_the_mission_without_a_quickstart(self):
        run = self.cli("scenario", "run", "onboarding")["run_id"]
        self.cli("scenario", "skip", run, "welcome_and_live_radar", "--reason", "Skip the setup report")
        self.cli("scenario", "answer", run, "choose_tour_style", "jump_to_practice")
        result = self.cli("scenario", "status", run)
        self.assertEqual(result["status"], "done")
        statuses = {step["id"]: step["status"] for step in result["steps"]}
        for key in ("choose_hands_on", "execute_hands_on", "record_cheatsheet"):
            self.assertEqual(statuses[key], "skipped")

    def test_all_14_builtin_templates_onboarding_tour_and_execution_contracts(self):
        templates = scenarios.builtin_templates()
        expected_categories = {
            "onboarding": "onboarding",
            "project-onboarding": "onboarding",
            "feature-development": "development",
            "release-notes": "development",
            "deep-review": "review",
            "review": "review",
            "bug-hunt": "review",
            "engineering-research": "research",
            "incident-triage": "research",
            "knowledge-validation": "system",
            "workspace-hygiene": "system",
            "block-context-preflight": None,
            "block-grounded-review": None,
            "block-evidence-anchor": None,
        }
        self.assertEqual(set(templates), set(expected_categories))
        for tid, expected_cat in expected_categories.items():
            defn = templates[tid]["definition"]
            self.assertEqual(scenario_format.normalize(defn), defn, tid)
            self.assertEqual(defn.get("category"), expected_cat, tid)
            self.assertEqual(scenarios.memory_record_warnings(defn["steps"]), [], tid)

        # Freshly installed workspace with ZERO registered projects can run the 9-step interactive `onboarding` quest end-to-end!
        fresh_db = self.root / "fresh-install.sqlite"
        self.cli("init", chat=None, db=fresh_db)
        ob = self.cli("scenario", "run", "onboarding", db=fresh_db)
        ob_id = ob["run_id"]
        self.cli("scenario", "claim", ob_id, "welcome_and_live_radar", db=fresh_db)
        self.cli(
            "scenario", "report", ob_id, "welcome_and_live_radar", "--json", "-", db=fresh_db,
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Release runtime v1.4.0, 4 agents detected, live Map open.",
                "data": {"connected_agents": ["claude", "codex", "cursor", "antigravity"], "environment_summary": {"projects": 0},
                         "quickstart": "Run richi map --no-open and open the returned URL."},
            }),
        )
        ans_style = self.cli("scenario", "answer", ob_id, "choose_tour_style", "interactive_walkthrough", db=fresh_db)
        self.assertEqual(ans_style["run_status"], "running")
        self.cli("scenario", "claim", ob_id, "tour_memory_and_graph", db=fresh_db)
        self.cli(
            "scenario", "report", ob_id, "tour_memory_and_graph", "--json", "-", db=fresh_db,
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Live recall + hypothesis vs confirmed lifecycle demonstrated.",
                "data": {"demo_commands_run": ["richi query count", "richi recall architecture"]},
            }),
        )
        ans_mem = self.cli("scenario", "answer", ob_id, "memory_checkpoint", "focus_scenarios_and_review", db=fresh_db)
        self.assertEqual(ans_mem["run_status"], "running")
        self.cli("scenario", "claim", ob_id, "tour_workflows_and_hygiene", db=fresh_db)
        self.cli(
            "scenario", "report", ob_id, "tour_workflows_and_hygiene", "--json", "-", db=fresh_db,
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Covered rules, backlog/board, DAG scenarios, Review Hub and hygiene.",
                "data": {
                    "covered_contours": ["rules", "scenarios_and_review", "maintenance"],
                    "recommended_next": ["project-onboarding"],
                },
            }),
        )
        # Answer without --comment to prove `| default('none')` and `| default('')` never fail with Unresolved!
        ans_ob = self.cli("scenario", "answer", ob_id, "choose_hands_on", "mini_quest_and_save_card", db=fresh_db)
        self.assertEqual(ans_ob["run_status"], "running")
        self.cli("scenario", "claim", ob_id, "execute_hands_on", db=fresh_db)
        rep_ob = self.cli(
            "scenario", "report", ob_id, "execute_hands_on", "--json", "-", db=fresh_db,
            stdin_text=json.dumps({"status": "done", "summary": "Completed 3-click live Map quest.", "data": {"completed_steps": ["map"]}}),
        )
        self.assertEqual(rep_ob["run_status"], "done")
        cheatsheet = self.cli("entry", "get", f"procedure:scenario-{ob_id}-record_cheatsheet", db=fresh_db)
        self.assertEqual(cheatsheet["knowledge_state"], "confirmed")
        self.assertIsNotNone(cheatsheet["verified_at"])
        self.assertEqual(cheatsheet["summary"], "Run richi map --no-open and open the returned URL.")

        # Fast-track `--input depth=hands_on_setup` skips intermediate gates and saves card cleanly even when tour steps were skipped!
        ob_fast = self.cli("scenario", "run", "onboarding", "--input", "depth=hands_on_setup", db=fresh_db)
        ob_fast_id = ob_fast["run_id"]
        self.cli("scenario", "claim", ob_fast_id, "welcome_and_live_radar", db=fresh_db)
        rep_radar_fast = self.cli(
            "scenario", "report", ob_fast_id, "welcome_and_live_radar", "--json", "-", db=fresh_db,
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Fast radar ready.",
                "data": {"connected_agents": ["antigravity"], "environment_summary": {"projects": 0},
                         "quickstart": "Use richi project list to find the registered checkout."},
            }),
        )
        self.assertEqual(rep_radar_fast["run_status"], "waiting")
        fin_fast = self.cli("scenario", "answer", ob_fast_id, "choose_hands_on", "finish_clean", db=fresh_db)
        self.assertEqual(fin_fast["run_status"], "done")

        # System scenarios + onboarding + project-onboarding + engineering-research run workspace-wide without --project!
        for workspace_ready_id, extra_inputs in (
            ("onboarding", ()),
            ("project-onboarding", ()),
            ("engineering-research", ("--input", "question=Compare SQLite WAL vs rollback")),
            ("knowledge-validation", ()),
            ("workspace-hygiene", ()),
        ):
            plan_ws = self.cli("scenario", "plan", workspace_ready_id, *extra_inputs)
            self.assertTrue(plan_ws["ready_to_run"], workspace_ready_id)
            run_ws = self.cli("scenario", "run", workspace_ready_id, *extra_inputs)
            self.assertEqual(run_ws["status"], "running", workspace_ready_id)
            self.cli("scenario", "cancel", run_ws["run_id"])

        # Project-bound engineering templates (bug-hunt, feature-development) require --project
        self.assertEqual(self.cli("scenario", "run", "bug-hunt", ok=False)["code"], "invalid_input")
        self.assertEqual(
            self.cli("scenario", "run", "feature-development", "--input", "feature=Auth tokens", ok=False)["code"],
            "invalid_input",
        )

    def test_bug_hunt_eval_pinning_remediation_skip_safety_and_review_hub_isolation(self):
        pp = ("--project-path", str(self.repo))

        # 1. C-03: `scenario eval bug-hunt` binds `target` to golden `base_rev...head_rev`
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.repo), text=True).strip()
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "base-marker"], cwd=str(self.repo), check=True)
        head2_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.repo), text=True).strip()
        self.cli(
            "scenario", "golden", "add", "--json", "-",
            stdin_text=json.dumps({
                "id": "bug-case-1",
                "project": "svc",
                "base_rev": head_sha,
                "head_rev": head2_sha,
                "expected_bugs": [{"file": "src/service.py", "line_range": [1, 4], "description": "Unchecked boundary"}],
            }),
        )
        ev = self.cli(*pp, "scenario", "eval", "bug-hunt", "--case", "bug-case-1", "--memory-mode", "clean")
        ev_status = self.cli("scenario", "status", ev["run_id"])
        self.assertEqual(ev_status["inputs"]["target"], f"{head_sha}...{head2_sha}")

        # 2. P-06: Deferred `feature-development` run (with real `/#storage` spec artifact attached via `ra:<16>`)
        # must NOT pollute Review Hub `runs_analyzed`!
        fd = self.cli(*pp, "scenario", "run", "feature-development", "--input", "feature=Add rate limiter")
        fd_id = fd["run_id"]
        claimed_dp = self.cli(*pp, "scenario", "claim", fd_id, "design_plan")
        self.assertIn("artifact_put_hint", claimed_dp["step"])
        art_task = claimed_dp["step"]["artifact_task_id"]
        art_res = self.cli(
            *pp, "artifact", "put", "-", "--name", "spec.md", "--id", "svc-spec-rate-limiter",
            "--title", "Spec: Add rate limiter", "--type", "spec", "--base", "0",
            "--project", "svc", "--task", art_task, "--request-id", "req-spec-1",
            stdin_text="# Rate Limiter Spec\n- Token bucket per tenant\n",
        )
        # v2 update on same artifact omitting --title/--type + multi-project isolation (`svc2-spec-rate-limiter`)
        art_v2 = self.cli(
            *pp, "artifact", "put", "-", "--name", "spec.md", "--id", "svc-spec-rate-limiter",
            "--base", art_res["version_uid"],
            "--project", "svc", "--task", art_task, "--request-id", "req-spec-2",
            stdin_text="# Rate Limiter Spec\n- Token bucket per tenant\n- Burst cap 50\n",
        )
        diff_res = self.cli("artifact", "diff", art_res["version_uri"], art_v2["version_uri"])
        self.assertEqual(diff_res["files"][0]["change"], "changed")
        repo2 = self.root / "svc2-repo"
        repo2.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(repo2), check=True)
        self.cli("project", "add", str(repo2), "--id", "svc2", "--name", "Service 2")
        art_proj2 = self.cli(
            "artifact", "put", "-", "--name", "spec.md", "--id", "svc2-spec-rate-limiter",
            "--title", "Spec: Service 2 limiter", "--type", "spec", "--base", "0",
            "--project", "svc2", "--request-id", "req-spec-svc2",
            stdin_text="# Service 2 Spec\n",
        )
        self.assertTrue(art_proj2["version_uri"].startswith("richi://artifact/"))
        short_spec = self.cli("artifact", "shorten", art_v2["version_uri"])["short_uri"]
        self.assertTrue(short_spec.startswith("ra:"))
        self.cli(
            *pp, "scenario", "report", fd_id, "design_plan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Plan ready",
                "artifacts": [short_spec],
                "data": {"affected_files": ["src/service.py"], "invariants": ["idempotent"]},
            }),
        )
        ans_defer = self.cli(*pp, "scenario", "answer", fd_id, "approve_design", "defer")
        self.assertEqual(ans_defer["run_status"], "done")
        self.assertEqual(self.cli("scenario", "review-hub", "--project", "svc")["runs_analyzed"], 0)

        # 3. Full `bug-hunt` run 1 on `target=src/service.py` with `record_and_defer` -> finding stays open
        bh = self.cli(*pp, "scenario", "run", "bug-hunt", "--input", "target=src/service.py", "--input", "trajectories=state-and-concurrency")
        bh_id = bh["run_id"]
        finding = {
            "file": "src/service.py",
            "line": 3,
            "severity": "P1",
            "title": "Unchecked dictionary lookup on boundary input",
            "evidence": "Line 3 accesses req['user'] directly without validating request schema.",
        }
        sweep_key = [s["key"] for s in self.cli("scenario", "status", bh_id)["steps"] if s["id"] == "sweep"][0]
        self.cli(*pp, "scenario", "claim", bh_id, sweep_key)
        self.cli(
            *pp, "scenario", "report", bh_id, sweep_key, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 boundary issue", "data": {"findings": [finding]}}),
        )
        self.cli(*pp, "scenario", "claim", bh_id, "disprove")
        self.cli(
            *pp, "scenario", "report", bh_id, "disprove", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Confirmed 1 boundary bug", "data": {"findings": [finding], "disproved": []}}),
        )
        ans = self.cli(*pp, "scenario", "answer", bh_id, "triage", "record_and_defer", "--comment", "Defer to sprint")
        self.assertEqual(ans["run_status"], "done")

        # 4. C-02 & C-04: A newer clean `bug-hunt` run on `target=src/other.py` + `skip triage` finishes `done`
        # without blocking `fix_and_verify` and must NOT mark `src/service.py` finding as `likely_fixed`!
        bh2 = self.cli(*pp, "scenario", "run", "bug-hunt", "--input", "target=src/other.py", "--input", "trajectories=state-and-concurrency")
        bh2_id = bh2["run_id"]
        sweep_key_2 = [s["key"] for s in self.cli("scenario", "status", bh2_id)["steps"] if s["id"] == "sweep"][0]
        self.cli(*pp, "scenario", "claim", bh2_id, sweep_key_2)
        self.cli(*pp, "scenario", "report", bh2_id, sweep_key_2, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": []}}))
        self.cli(*pp, "scenario", "claim", bh2_id, "disprove")
        self.cli(*pp, "scenario", "report", bh2_id, "disprove", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": [], "disproved": []}}))
        skip_res = self.cli(*pp, "scenario", "skip", bh2_id, "triage", "--reason", "Clean module")
        self.assertEqual(skip_res["run_status"], "done")

        revhub = self.cli("scenario", "review-hub", "--project", "svc")
        self.assertEqual(revhub["runs_analyzed"], 2)
        self.assertEqual(len(revhub["findings"]), 1)
        self.assertFalse(revhub["findings"][0]["likely_fixed"])

        # 5. `bug-hunt` with `fix_blockers` -> `fix_and_verify` (`fixed_files`) + `verify_fix` marks finding `fixed`!
        bh3 = self.cli(*pp, "scenario", "run", "bug-hunt", "--input", "target=src/other.py", "--input", "trajectories=state-and-concurrency")
        bh3_id = bh3["run_id"]
        other_bug = {
            "file": "src/other.py",
            "line": 2,
            "severity": "P2",
            "title": "Unchecked type addition in calc()",
            "evidence": "Line 2 executes x + 1 without numeric guard.",
        }
        sweep_key_3 = [s["key"] for s in self.cli("scenario", "status", bh3_id)["steps"] if s["id"] == "sweep"][0]
        self.cli(*pp, "scenario", "claim", bh3_id, sweep_key_3)
        self.cli(*pp, "scenario", "report", bh3_id, sweep_key_3, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "1 bug", "data": {"findings": [other_bug]}}))
        self.cli(*pp, "scenario", "claim", bh3_id, "disprove")
        self.cli(*pp, "scenario", "report", bh3_id, "disprove", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Confirmed", "data": {"findings": [other_bug], "disproved": []}}))
        ans_fix = self.cli(*pp, "scenario", "answer", bh3_id, "triage", "fix_blockers")
        self.assertEqual(ans_fix["run_status"], "running")
        self.cli(*pp, "scenario", "claim", bh3_id, "fix_and_verify")
        rep_fix = self.cli(
            *pp, "scenario", "report", bh3_id, "fix_and_verify", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Patched other.py", "data": {"fixed_files": ["src/other.py"], "tests_passed": True}}),
        )
        self.assertEqual(rep_fix["run_status"], "running")
        self.cli(*pp, "scenario", "claim", bh3_id, "verify_fix")
        rep_ver = self.cli(
            *pp, "scenario", "report", bh3_id, "verify_fix", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean-context verified", "data": {"verified": True, "residual_risks": []}}),
        )
        self.assertEqual(rep_ver["run_status"], "done")
        bh3_st = self.cli("scenario", "status", bh3_id, "--findings")
        self.assertEqual(bh3_st["findings"][0]["resolution"], "fixed")

    def test_category_strict_fail_closed_and_clear_scenarios(self):
        base_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "custom-ml-check",
            "title": "ML Check",
            "steps": [{"id": "s1", "type": "instruction", "title": "Run", "needs": [], "params": {"text": "Check"}}],
        }
        d_no_cat = scenario_format.digest(scenario_format.normalize(base_def))
        with_cat = dict(base_def, category="ml-ops")
        d_with_cat = scenario_format.digest(scenario_format.normalize(with_cat))
        self.assertNotEqual(d_no_cat, d_with_cat)

        for bad_cat in ("", "ML-Ops", "1bad", "bad space", "a" * 49, "all", "uncategorized"):
            with self.assertRaises(scenario_format.FormatError, msg=bad_cat):
                scenario_format.normalize(dict(base_def, category=bad_cat))

        err_pp = self.cli("--project-path", str(self.repo), "scenario", "category", "list", ok=False)
        self.assertEqual(err_pp["code"], "usage_error")

        self.cli("scenario", "category", "add", "ml-ops", "--title", "ML Ops", "--description", "Model pipelines")
        self.cli("scenario", "category", "add", "sec-ops", "--title", "Sec Ops")
        created_scn = self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "global", "definition": with_cat}),
        )["scenario"]
        orig_sha = created_scn["sha256"]

        # 1. Default remove preserves SHA-256 and version
        removed = self.cli("scenario", "category", "remove", "ml-ops")
        self.assertEqual(removed["referenced_scenarios"], 1)
        self.assertEqual(removed["cleared_scenarios"], 0)
        shown = self.cli("scenario", "show", "custom-ml-check")
        self.assertEqual(shown["sha256"], orig_sha)
        self.assertEqual(shown["version"], 1)

        # 2. Re-add ml-ops and remove with --clear-scenarios -> strips category and recomputes SHA-256 to d_no_cat!
        self.cli("scenario", "category", "add", "ml-ops", "--title", "ML Ops")
        cleared = self.cli("scenario", "category", "remove", "ml-ops", "--clear-scenarios")
        self.assertEqual(cleared["referenced_scenarios"], 0)
        self.assertEqual(cleared["cleared_scenarios"], 1)
        shown_after = self.cli("scenario", "show", "custom-ml-check")
        self.assertEqual(shown_after["version"], 2)
        self.assertEqual(shown_after["sha256"], d_no_cat)
        self.assertNotIn("category", shown_after["definition"])

        # 3. C-05: Corrupt / unsupported `scenario_categories` metadata stays lenient on read (`list`) but fails closed on write!
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                (scenarios.CATEGORIES_KEY, '{"future_version": 2}'),
            )
        lenient = self.cli("scenario", "category", "list")
        self.assertEqual(lenient["custom_categories"], [])
        self.assertIn("categories_problem", lenient)
        err_mut = self.cli("scenario", "category", "add", "new-cat", "--title", "New", ok=False)
        self.assertEqual(err_mut["code"], "invalid_stored")
        with closing(memory.connect(self.db)) as conn:
            raw_still = conn.execute("SELECT value FROM metadata WHERE key = ?", (scenarios.CATEGORIES_KEY,)).fetchone()[0]
        self.assertEqual(raw_still, '{"future_version": 2}')

    def test_post_rebase_feature_dev_failed_tests_remediation_and_category_all(self):
        pp = ("--project-path", str(self.repo))
        all_tpls = self.cli("scenario", "templates", "--category", "all")
        self.assertEqual(len(all_tpls["templates"]), 14)

        # 1. `feature-development` with `tests_passed: false` MUST pause at `signoff` (never silently complete `done`)
        fd1 = self.cli(*pp, "scenario", "run", "feature-development", "--input", "feature=Broken test guard")
        fd1_id = fd1["run_id"]
        self.cli(*pp, "scenario", "claim", fd1_id, "design_plan")
        self.cli(
            *pp, "scenario", "report", fd1_id, "design_plan", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Plan", "data": {"affected_files": ["src/service.py"], "invariants": ["No regression"]}}),
        )
        self.cli(*pp, "scenario", "answer", fd1_id, "approve_design", "implement")
        self.cli(*pp, "scenario", "claim", fd1_id, "implement")
        self.cli(
            *pp, "scenario", "report", fd1_id, "implement", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Impl", "data": {"changed_files": ["src/service.py"]}}),
        )
        self.cli(*pp, "scenario", "claim", fd1_id, "verify_tests")
        rep_fail_tests = self.cli(
            *pp, "scenario", "report", fd1_id, "verify_tests", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 failing test", "data": {"tests_passed": False}}),
        )
        self.assertEqual(rep_fail_tests["run_status"], "waiting")
        ans_hold = self.cli(*pp, "scenario", "answer", fd1_id, "signoff", "confirm")
        self.assertEqual(ans_hold["run_status"], "done")
        # `record_outcome` must NOT have recorded a confirmed decision when `tests_passed` was false
        self.cli("entry", "get", f"decision:scenario-{fd1_id}-record_outcome", ok=False)

        # 2. `feature-development` finding remediated via `fix_and_retest` defaults to `resolution == 'fixed'` in `review-hub`
        fd2 = self.cli(*pp, "scenario", "run", "feature-development", "--input", "feature=Remediated feature")
        fd2_id = fd2["run_id"]
        self.cli(*pp, "scenario", "claim", fd2_id, "design_plan")
        self.cli(
            *pp, "scenario", "report", fd2_id, "design_plan", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Plan", "data": {"affected_files": ["src/service.py"], "invariants": ["No regression"]}}),
        )
        self.cli(*pp, "scenario", "answer", fd2_id, "approve_design", "implement")
        self.cli(*pp, "scenario", "claim", fd2_id, "implement")
        self.cli(
            *pp, "scenario", "report", fd2_id, "implement", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Impl", "data": {"changed_files": ["src/service.py"]}}),
        )
        self.cli(*pp, "scenario", "claim", fd2_id, "verify_tests")
        self.cli(
            *pp, "scenario", "report", fd2_id, "verify_tests", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Green", "data": {"tests_passed": True}}),
        )
        self.cli(*pp, "scenario", "claim", fd2_id, "independent_review__audit")
        finding = {
            "severity": "P1",
            "category": "bug",
            "title": "Unchecked key access in handle()",
            "file": "src/service.py",
            "line": 3,
            "evidence": "Line 3 indexes req['user'] directly.",
        }
        self.cli(
            *pp, "scenario", "report", fd2_id, "independent_review__audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 bug", "data": {"findings": [finding], "has_issues": True}}),
        )
        self.cli(*pp, "scenario", "answer", fd2_id, "remediation_gate", "fix_now")
        self.cli(*pp, "scenario", "claim", fd2_id, "fix_and_retest")
        self.cli(
            *pp, "scenario", "report", fd2_id, "fix_and_retest", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Fixed", "data": {"fixed_files": ["src/service.py"], "tests_passed": True}}),
        )
        self.cli(*pp, "scenario", "claim", fd2_id, "prepare_outcome")
        self.cli(*pp, "scenario", "report", fd2_id, "prepare_outcome", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Prepared notes.",
                                        "data": {"conclusion": "The handler checks missing keys after remediation."}}))
        ans_done = self.cli(*pp, "scenario", "answer", fd2_id, "signoff", "confirm")
        self.assertEqual(ans_done["run_status"], "done")
        entry = self.cli("entry", "get", f"decision:scenario-{fd2_id}-record_outcome")
        self.assertIn("checks missing keys after remediation", entry["summary"])
        self.assertNotIn("Prepared notes", entry["summary"])
        hub = self.cli("scenario", "review-hub", "--project", "svc")
        fd2_findings = [f for f in hub["findings"] if f["run_id"] == fd2_id]
        self.assertEqual(len(fd2_findings), 1)
        self.assertEqual(fd2_findings[0]["resolution"], "fixed")
        self.assertEqual(hub["kpis"]["open_blockers"]["total"], 0)

        # 2b. Triaging `verdict` alone on a remediated finding MUST preserve `resolution == 'fixed'`,
        # and task-linked run summaries (`scenario_tasks.runs_for_task`) must report 0 open/high findings!
        from richi import scenario_tasks
        fd2_fid = fd2_findings[0]["finding_id"]
        self.cli(*pp, "scenario", "link-task", fd2_id, "--new-task", "Remediated feature task")
        fd2_st_before_fb = self.cli("scenario", "status", fd2_id, "--findings")
        linked_tid = fd2_st_before_fb["user_task_id"]
        with closing(memory.connect(self.db)) as conn:
            task_runs_before = scenario_tasks.runs_for_task(conn, linked_tid, project_id="svc")
        self.assertEqual(task_runs_before["runs"][0]["findings"], {"total": 1, "open": 0, "high": 0})

        fb_verdict_only = self.cli(
            *pp, "scenario", "feedback", fd2_id, "--finding", fd2_fid, "--verdict", "actionable_bug",
        )
        self.assertEqual(fb_verdict_only["feedback"][fd2_fid]["resolution"], "fixed")
        fd2_st_after_fb = self.cli("scenario", "status", fd2_id, "--findings")
        self.assertEqual(fd2_st_after_fb["findings"][0]["verdict"], "actionable_bug")
        self.assertEqual(fd2_st_after_fb["findings"][0]["resolution"], "fixed")
        with closing(memory.connect(self.db)) as conn:
            task_runs_after = scenario_tasks.runs_for_task(conn, linked_tid, project_id="svc")
        self.assertEqual(task_runs_after["runs"][0]["findings"], {"total": 1, "open": 0, "high": 0})

        # 3. Custom review scenario with custom input `module` isolates `_scope_target_key` per module
        custom_rev = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "module-review",
            "title": "Module Review",
            "category": "review",
            "tags": ["review"],
            "inputs": {"module": {"type": "string", "required": True}},
            "steps": [{"id": "audit", "type": "instruction", "title": "Audit", "needs": [], "params": {"text": "Audit {{inputs.module}}"}}],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": custom_rev}))
        mr1 = self.cli(*pp, "scenario", "run", "module-review", "--input", "module=auth")["run_id"]
        self.cli(*pp, "scenario", "claim", mr1, "audit")
        self.cli(*pp, "scenario", "report", mr1, "audit", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "1 issue", "data": {"findings": [finding]}}))
        mr2 = self.cli(*pp, "scenario", "run", "module-review", "--input", "module=payments")["run_id"]
        self.cli(*pp, "scenario", "claim", mr2, "audit")
        self.cli(*pp, "scenario", "report", mr2, "audit", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": []}}))
        hub2 = self.cli("scenario", "review-hub", "--project", "svc")
        mr1_f = [f for f in hub2["findings"] if f["run_id"] == mr1]
        self.assertEqual(len(mr1_f), 1)
        self.assertFalse(mr1_f[0]["likely_fixed"])

        # 4. Control/bidi characters or forward-version keys injected into stored category entries surface `categories_problem` and fail closed on write
        for bad_payload in (
            {"version": 1, "categories": [{"id": "bad-cat", "title": "Bad\u202eTitle", "description": ""}]},
            {"version": 1, "categories": [{"id": "ml-ops", "title": "ML Ops", "future_schema_key": 2}]},
        ):
            raw_bad = json.dumps(bad_payload)
            with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
                conn.execute(
                    "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                    (scenarios.CATEGORIES_KEY, raw_bad),
                )
            cat_prob = self.cli("scenario", "category", "list")
            self.assertEqual(cat_prob["custom_categories"], [])
            self.assertIn("categories_problem", cat_prob)
            err_write = self.cli("scenario", "category", "add", "safe-cat", "--title", "Safe", ok=False)
            self.assertEqual(err_write["code"], "invalid_stored")
            with closing(memory.connect(self.db)) as conn:
                still_raw = conn.execute(
                    "SELECT value FROM metadata WHERE key = ?", (scenarios.CATEGORIES_KEY,)
                ).fetchone()[0]
            self.assertEqual(still_raw, raw_bad)

        # Clean up corrupt metadata before running further scenarios
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM metadata WHERE key = ?", (scenarios.CATEGORIES_KEY,))

        # 5. Built-in `review` preserves distinct `target` ranges in `_scope_target_key` while ignoring tuning `depth`/`angles`
        rev_b1_start = self.cli(
            *pp, "scenario", "run", "review",
            "--input", "target=HEAD~1...HEAD", "--input", "angles=security-boundaries",
        )
        rev_b1 = rev_b1_start["run_id"]
        angle_key_1 = [s["key"] for s in self.cli("scenario", "status", rev_b1)["steps"] if s["id"] == "angle"][0]
        self.cli(*pp, "scenario", "claim", rev_b1, angle_key_1)
        self.cli(
            *pp, "scenario", "report", rev_b1, angle_key_1, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 bug", "data": {"findings": [finding]}}),
        )
        self.cli(*pp, "scenario", "claim", rev_b1, "validate")
        self.cli(
            *pp, "scenario", "report", rev_b1, "validate", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Validated", "data": {"findings": [finding], "disproved": []}}),
        )
        self.cli(*pp, "scenario", "answer", rev_b1, "decision", "approve_as_is")

        rev_b2_start = self.cli(
            *pp, "scenario", "run", "review",
            "--input", "target=HEAD...HEAD", "--input", "angles=security-boundaries",
        )
        rev_b2 = rev_b2_start["run_id"]
        angle_key_2 = [s["key"] for s in self.cli("scenario", "status", rev_b2)["steps"] if s["id"] == "angle"][0]
        self.cli(*pp, "scenario", "claim", rev_b2, angle_key_2)
        self.cli(
            *pp, "scenario", "report", rev_b2, angle_key_2, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": []}}),
        )
        self.cli(*pp, "scenario", "claim", rev_b2, "validate")
        self.cli(
            *pp, "scenario", "report", rev_b2, "validate", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": [], "disproved": []}}),
        )
        self.cli(*pp, "scenario", "answer", rev_b2, "decision", "approve_as_is")

        hub_bases = self.cli("scenario", "review-hub", "--project", "svc")
        b1_f = [f for f in hub_bases["findings"] if f["run_id"] == rev_b1]
        self.assertEqual(len(b1_f), 1)
        self.assertFalse(b1_f[0]["likely_fixed"], "Different `base` input must not mark earlier branch review likely_fixed")

        # 6. File-path & DAG-ancestry aware `fixed_files` + cross-run `likely_fixed` after in-run remediation
        other_finding = {
            "severity": "P2",
            "category": "bug",
            "title": "Unchecked arithmetic overflow in calc()",
            "file": "src/other.py",
            "line": 2,
            "evidence": "Line 2 adds 1 without type check.",
        }
        remed_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "scoped-remed-review",
            "title": "Scoped Remediation Review",
            "category": "review",
            "tags": ["review"],
            "inputs": {"module": {"type": "string", "required": True}},
            "steps": [
                {
                    "id": "early_prep",
                    "type": "instruction",
                    "title": "Prep",
                    "needs": [],
                    "params": {"text": "Prep {{inputs.module}}"},
                    "outputs": {"data": {"fixed_files": {"type": "list"}}},
                },
                {
                    "id": "audit",
                    "type": "instruction",
                    "title": "Audit",
                    "needs": ["early_prep"],
                    "params": {"text": "Audit {{inputs.module}}"},
                    "outputs": {"data": {"findings": {"type": "list"}}},
                },
                {
                    "id": "remediate",
                    "type": "instruction",
                    "title": "Fix",
                    "needs": ["audit"],
                    "params": {"text": "Fix {{inputs.module}}"},
                    "outputs": {"data": {"fixed_files": {"type": "list"}}},
                },
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": remed_def}))

        # Run A: `early_prep` (BEFORE `audit`) reports `fixed_files: ["src/service.py"]`, `audit` reports both findings,
        # and `remediate` (AFTER `audit`) only fixes `src/other.py` -> `src/service.py` MUST stay `open`, `src/other.py` becomes `fixed`!
        sra = self.cli(*pp, "scenario", "run", "scoped-remed-review", "--input", "module=core")["run_id"]
        self.cli(*pp, "scenario", "claim", sra, "early_prep")
        self.cli(*pp, "scenario", "report", sra, "early_prep", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Early", "data": {"fixed_files": ["src/service.py"]}}))
        self.cli(*pp, "scenario", "claim", sra, "audit")
        self.cli(*pp, "scenario", "report", sra, "audit", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "2 issues", "data": {"findings": [finding, other_finding]}}))
        self.cli(*pp, "scenario", "claim", sra, "remediate")
        self.cli(*pp, "scenario", "report", sra, "remediate", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Fixed other.py only", "data": {"fixed_files": ["src/other.py"]}}))

        sra_status = self.cli("scenario", "status", sra, "--findings")
        by_file_a = {f["file"]: f["resolution"] for f in sra_status["findings"]}
        self.assertEqual(by_file_a, {"src/service.py": "open", "src/other.py": "fixed"})

        # Run B on same scope `module=core`: `audit` reports `src/service.py` and `remediate` fixes `src/service.py` ->
        # Run B's finding is `fixed`, AND Run A's open `src/service.py` finding becomes `likely_fixed: True`!
        srb = self.cli(*pp, "scenario", "run", "scoped-remed-review", "--input", "module=core")["run_id"]
        self.cli(*pp, "scenario", "claim", srb, "early_prep")
        self.cli(*pp, "scenario", "report", srb, "early_prep", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Prep", "data": {}}))
        self.cli(*pp, "scenario", "claim", srb, "audit")
        self.cli(*pp, "scenario", "report", srb, "audit", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "1 issue", "data": {"findings": [finding]}}))
        self.cli(*pp, "scenario", "claim", srb, "remediate")
        self.cli(*pp, "scenario", "report", srb, "remediate", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Fixed service.py", "data": {"fixed_files": ["src/service.py"]}}))

        hub_remed = self.cli("scenario", "review-hub", "--project", "svc")
        sra_svc = [f for f in hub_remed["findings"] if f["run_id"] == sra and f["file"] == "src/service.py"][0]
        srb_svc = [f for f in hub_remed["findings"] if f["run_id"] == srb and f["file"] == "src/service.py"][0]
        self.assertEqual(sra_svc["resolution"], "open")
        self.assertTrue(sra_svc["likely_fixed"], "In-run remediation in newer same-scope run must mark older open finding likely_fixed")
        self.assertEqual(srb_svc["resolution"], "fixed")

    def test_storage_step_lifecycle_head_resolution_and_artifacts_required(self):
        from richi import scenario_eval

        pp = ("--project-path", str(self.repo))

        # 1. Secret inputs and invalid ASCII characters outside {{...}} are rejected in artifact_id / artifact_type
        for bad_params in (
            {"text": "ok", "artifact_id": "{{inputs.tok}}"},
            {"text": "ok", "artifact_type": "{{inputs.tok}}"},
            {"text": "ok", "artifact_id": "bad space"},
            {"text": "ok", "artifact_type": "report/v1"},
        ):
            with self.assertRaises(scenario_format.FormatError):
                scenario_format.normalize({
                    "format": "richi-scenario",
                    "format_version": 1,
                    "id": "bad-storage",
                    "title": "Bad Storage",
                    "inputs": {"tok": {"type": "secret"}},
                    "steps": [{"id": "s1", "type": "storage", "title": "Store", "needs": [], "params": bad_params}],
                })

        # 2. Define a custom scenario with `type: "storage"`, `artifacts_required`, and embedded `block-evidence-anchor`
        other_repo = self.root / "other-repo"
        other_repo.mkdir()
        self.cli("project", "add", str(other_repo), "--id", "other", "--name", "Other")
        # Foreign project owns bare `audit-log` — `svc` runs MUST NOT leak or collide with it!
        self.cli(
            "artifact", "put", "-",
            "--name", "foreign.md",
            "--id", "audit-log",
            "--title", "Foreign Secret Title",
            "--type", "report",
            "--project", "other",
            "--base", "0",
            "--request-id", "foreign-v1",
            stdin_text="# Foreign\n",
        )

        storage_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "custom-storage-flow",
            "title": "Custom Storage Flow",
            "inputs": {"slug": {"type": "string", "default": "audit-log"}},
            "steps": [
                {
                    "id": "publish",
                    "type": "storage",
                    "title": "Publish audit log to /#storage",
                    "needs": [],
                    "params": {
                        "text": "Publish audit dossier for {{inputs.slug}} into /#storage.",
                        "artifact_id": "{{inputs.slug}}",
                        "artifact_type": "report",
                    },
                    "checks": [{"kind": "artifacts_required", "count": 1}],
                },
                {
                    "id": "anchor_block",
                    "type": "scenario",
                    "title": "Anchor evidence",
                    "needs": ["publish"],
                    "params": {
                        "scenario": "block-evidence-anchor",
                        "scope": "builtin",
                        "inputs": {
                            "artifact_slug": "{{inputs.slug}}-bundle",
                            "evidence_summary": "{{steps.publish.summary}}",
                        },
                    },
                },
            ],
        }
        sec = scenario_eval.security_summary(scenario_format.normalize(storage_def))
        self.assertEqual(len(sec["storage_steps"]), 1)
        self.assertEqual(sec["storage_steps"][0]["artifact_id"], "{{inputs.slug}}")
        self.assertIn("artifacts_required", sec["checks"])

        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "global", "definition": storage_def}),
        )

        # Run 1: v1 creation (`recommended_base == "0"`, `--title` and `--type` present, foreign bare `audit-log` isolated)
        r1 = self.cli(*pp, "scenario", "run", "custom-storage-flow")["run_id"]
        c1 = self.cli(*pp, "scenario", "claim", r1, "publish")
        self.assertEqual(c1["step"]["type"], "storage")
        st1 = c1["step"]["storage"]
        self.assertEqual(st1["effective_artifact_id"], "svc-audit-log")
        self.assertIsNone(st1["existing"])
        self.assertEqual(st1["recommended_base"], "0")
        self.assertIn("--base 0", st1["commands"]["put_stdin"])
        self.assertIn("--title", st1["commands"]["put_stdin"])

        # Reporting without sealed artifacts is rejected by `artifacts_required` while keeping lease claimed
        rej = self.cli(
            *pp, "scenario", "report", r1, "publish", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Forgot artifact", "artifacts": []}),
        )
        self.assertEqual(rej["status"], "rejected")
        self.assertTrue(any("artifacts_required" in r for r in rej["reasons"]))

        # Publish v1 to `/#storage` and re-report with short `ra:<16>` URI
        put1 = self.cli(
            *pp, "artifact", "put", "-",
            "--name", "audit.md",
            "--id", st1["effective_artifact_id"],
            "--title", "Service Audit Log",
            "--type", "report",
            "--project", "svc",
            "--base", "0",
            "--request-id", "svc-audit-v1",
            stdin_text="# Audit v1\n",
        )
        short1 = self.cli("artifact", "shorten", put1["version_uri"])["short_uri"]
        acc1 = self.cli(
            *pp, "scenario", "report", r1, "publish", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Published v1", "artifacts": [short1]}),
        )
        self.assertEqual(acc1["step_status"], "done")

        # Claim embedded `block-evidence-anchor` step (`anchor_block__anchor`) and verify `type == "storage"` + rewritten `artifact_id`
        c_blk = self.cli(*pp, "scenario", "claim", r1, "anchor_block__anchor")
        self.assertEqual(c_blk["step"]["type"], "storage")
        self.assertEqual(c_blk["step"]["storage"]["effective_artifact_id"], "svc-audit-log-bundle")

        # Run 2: v2 update resolves existing HEAD UUID and omits `--title` / `--type` in `commands.put_stdin`
        r2 = self.cli(*pp, "scenario", "run", "custom-storage-flow")["run_id"]
        c2 = self.cli(*pp, "scenario", "claim", r2, "publish")
        st2 = c2["step"]["storage"]
        self.assertEqual(st2["existing"]["head_version_uid"], put1["version_uid"])
        self.assertEqual(st2["recommended_base"], put1["version_uid"])
        self.assertIn(f"--base {put1['version_uid']}", st2["commands"]["put_stdin"])
        self.assertNotIn("--title", st2["commands"]["put_stdin"])
        self.assertNotIn("--type", st2["commands"]["put_stdin"])
        put2 = self.cli(
            *pp, "artifact", "put", "-",
            "--name", "audit.md",
            "--id", st2["effective_artifact_id"],
            "--project", "svc",
            "--base", st2["recommended_base"],
            "--request-id", "svc-audit-v2",
            stdin_text="# Audit v2\n",
        )
        self.assertEqual(put2["version"], 2)

        # 3. [P1] Dotted, non-ASCII, and >110-char `project_id`s produce valid `[A-Za-z0-9_-]{1,120}` artifact IDs without colliding slugs
        dotted_repo = self.root / "api.v2"
        dotted_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(dotted_repo), check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=str(dotted_repo), check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(dotted_repo), check=True)
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "init"], cwd=str(dotted_repo), check=True)
        self.cli("project", "add", str(dotted_repo), "--id", "api.v2", "--name", "API v2")
        long_pid = "enterprise.service." + ("x" * 115)
        long_repo = self.root / "long-repo"
        long_repo.mkdir()
        self.cli("project", "add", str(long_repo), "--id", long_pid, "--name", "Long Project")

        r_dot = self.cli("--project-path", str(dotted_repo), "scenario", "run", "release-notes", "--input", "version=v1.0.0")["run_id"]
        c_audit = self.cli("--project-path", str(dotted_repo), "scenario", "next", r_dot, "--claim")
        self.assertEqual(c_audit["step"]["key"], "release_risk_audit")
        self.cli(
            "--project-path", str(dotted_repo), "scenario", "report", r_dot, "release_risk_audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Audited range", "data": {"resolved_base": "HEAD", "breaking_changes": [], "migration_notes": []}}),
        )
        c_dot = self.cli("--project-path", str(dotted_repo), "scenario", "next", r_dot, "--claim")
        dot_aid = c_dot["step"]["storage"]["effective_artifact_id"]
        self.assertRegex(dot_aid, r"^[A-Za-z0-9_-]{1,120}$")
        self.assertIn("release-notes", dot_aid)
        dot_put = self.cli(
            "--project-path", str(dotted_repo), "artifact", "put", "-",
            "--name", "rel.md", "--id", dot_aid, "--title", "API v2 Release",
            "--type", "report", "--project", "api.v2", "--base", "0", "--request-id", "dot-v1",
            stdin_text="# v1.0.0\n",
        )
        self.assertEqual(dot_put["version"], 1)

        r_long1 = self.cli("--project-path", str(long_repo), "scenario", "run", "custom-storage-flow", "--input", "slug=alpha-report")["run_id"]
        r_long2 = self.cli("--project-path", str(long_repo), "scenario", "run", "custom-storage-flow", "--input", "slug=beta-report")["run_id"]
        aid_l1 = self.cli("--project-path", str(long_repo), "scenario", "claim", r_long1, "publish")["step"]["storage"]["effective_artifact_id"]
        aid_l2 = self.cli("--project-path", str(long_repo), "scenario", "claim", r_long2, "publish")["step"]["storage"]["effective_artifact_id"]
        self.assertRegex(aid_l1, r"^[A-Za-z0-9_-]{1,120}$")
        self.assertRegex(aid_l2, r"^[A-Za-z0-9_-]{1,120}$")
        self.assertNotEqual(aid_l1, aid_l2, "Distinct slugs under long project IDs must not truncate into collisions")

        # 4. [P1] `fork` runs isolate `effective_artifact_id` (`-fork-<hash>`) instead of overwriting live production singleton,
        #         and `eval` (`memory_mode=clean`) runs hide live `/#storage` HEAD metadata and return dry-run URI with `put_stdin: None`
        self.cli(
            *pp, "scenario", "report", r2, "publish", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Published v2", "artifacts": [short1]}),
        )
        forked = self.cli(*pp, "scenario", "fork", r2, "--from", "publish")
        c_fork = self.cli(*pp, "scenario", "claim", forked["run_id"], "publish")
        st_fork = c_fork["step"]["storage"]
        self.assertEqual(st_fork["mode"], "fork_isolated")
        self.assertIn("-fork-", st_fork["effective_artifact_id"])
        self.assertNotEqual(st_fork["effective_artifact_id"], "svc-audit-log")
        self.assertIsNone(st_fork["existing"])
        self.assertEqual(st_fork["recommended_base"], "0")

        head_rev = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.repo), check=True, text=True, capture_output=True).stdout.strip()
        self.cli(
            "scenario", "golden", "add", "--json", "-",
            stdin_text=json.dumps({
                "id": "storage-clean-case",
                "project": "svc",
                "base_rev": head_rev,
                "head_rev": head_rev,
                "inputs": {"slug": "audit-log"},
                "expected_bugs": [{"file": "src/service.py", "line_range": [1, 3], "description": "Boundary check"}],
            }),
        )
        ev_run = self.cli(*pp, "scenario", "eval", "custom-storage-flow", "--case", "storage-clean-case", "--memory-mode", "clean")
        c_ev = self.cli(*pp, "scenario", "claim", ev_run["run_id"], "publish")
        st_ev = c_ev["step"]["storage"]
        self.assertEqual(st_ev["mode"], "eval_dry_run")
        self.assertIsNone(st_ev["existing"], "clean eval must not leak live production /#storage artifact metadata")
        self.assertIsNone(st_ev["commands"]["put_stdin"], "eval run must not instruct agent to mutate live /#storage")
        ev_rep = self.cli(
            *pp, "scenario", "report", ev_run["run_id"], "publish", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Dry-run eval", "artifacts": [st_ev["dry_run_artifact_uri"]]}),
        )
        self.assertEqual(ev_rep["step_status"], "done")

        # 5. [P2] Foreign collision auto-disambiguates `effective_artifact_id` when another project already squatted `<proj>-<slug>`,
        #         and workspace-wide v2+ updates in multi-project stores resolve `--project` from `existing["projects"][0]`
        self.cli(
            "artifact", "put", "-",
            "--name", "squatted.md", "--id", "svc-squatted-slug", "--title", "Foreign Squat",
            "--type", "report", "--project", "other", "--base", "0", "--request-id", "squat-v1",
            stdin_text="# Squatted by other\n",
        )
        r_squat = self.cli(*pp, "scenario", "run", "custom-storage-flow", "--input", "slug=squatted-slug")["run_id"]
        st_squat = self.cli(*pp, "scenario", "claim", r_squat, "publish")["step"]["storage"]
        self.assertTrue(st_squat.get("disambiguated_from_foreign"))
        self.assertNotEqual(st_squat["effective_artifact_id"], "svc-squatted-slug")
        self.assertIsNone(st_squat["existing"])
        self.assertEqual(st_squat["recommended_base"], "0")
        squat_put = self.cli(
            *pp, "artifact", "put", "-",
            "--name", "safe.md", "--id", st_squat["effective_artifact_id"], "--title", "Disambiguated",
            "--type", "report", "--project", "svc", "--base", "0", "--request-id", "squat-safe-v1",
            stdin_text="# Safe\n",
        )
        self.assertEqual(squat_put["version"], 1)

        # Workspace-wide v2+ update (`run_proj is None`, `len(registered_projects) >= 2`) resolves `--project other` for `audit-log`
        r_ws = self.cli("scenario", "run", "custom-storage-flow", "--input", "slug=audit-log")["run_id"]
        st_ws = self.cli("scenario", "claim", r_ws, "publish")["step"]["storage"]
        self.assertIsNotNone(st_ws["existing"])
        self.assertIn("--project other", st_ws["commands"]["put_stdin"])


class ScenarioCategoriesMapHTTPAndUITests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="richi-scn-cats-http-")
        self.addCleanup(root.cleanup)
        self.database = Path(root.name).resolve() / "store.db"
        with closing(memory.connect(self.database, create=True)) as conn:
            memory.initialize(conn, self.database)
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "alpha", "name": "Alpha"})
                memory.project_put(conn, {"id": "beta", "name": "Beta"})
        self.server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.database, workspace="sandbox"))
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        _, sess = self.fetch("POST", "/api/session", {"ticket": map_access.issue_ticket(self.database)})
        self.key = sess["secret"]

    def fetch(self, method, path, body=None, key=None):
        headers = {"Origin": self.origin}
        if key:
            headers[map_access.HEADER] = key
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method, path, body=encoded, headers=headers)
            resp = client.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)

    def test_map_http_category_crud_and_clear_scenarios(self):
        st0, snap0 = self.fetch("GET", "/api/scenarios", key=self.key)
        self.assertEqual(st0, 200)
        self.assertEqual(snap0["custom_categories"], [])
        self.assertEqual(
            [c["id"] for c in snap0["platform"]["builtin_categories"]],
            ["onboarding", "development", "review", "research", "system"],
        )

        st_ro, _ = self.fetch("POST", "/api/scenarios", {"action": "save_category", "id": "sec-ops", "title": "SecOps"})
        self.assertEqual(st_ro, 403)

        # Dedicated `/onboarding` page (`Richi · Onboarding`) serves with strict CSP (`script-src 'self'`) and 3 drawn SVGs
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request("GET", "/onboarding?run=run-onboarding-1", headers={"Host": f"127.0.0.1:{self.port}"})
            ob_resp = client.getresponse()
            ob_html = ob_resp.read().decode("utf-8")
            self.assertEqual(ob_resp.status, 200)
            self.assertEqual(ob_resp.getheader("Content-Type"), "text/html; charset=utf-8")
            self.assertIn("script-src 'self';", ob_resp.getheader("Content-Security-Policy") or "")
            self.assertIn('/assets/onboarding.css', ob_html)
            self.assertIn('/assets/onboarding.js', ob_html)
            self.assertIn('Richi · Onboarding', ob_html)
            self.assertIn('Engineering Decision Operating System for AI Agents', ob_html)
            for svg_id in ('id="arch-svg"', 'id="graph-svg"', 'id="dag-svg"'):
                self.assertIn(svg_id, ob_html)
            for surf in ('/#map', '/#encyclopedia', '/#storage', '/#tools', '/tracker', '/board', '/#scenarios', '/#rules', '/#agents', '/#settings'):
                self.assertIn(f'href="{surf}"', ob_html)
            self.assertIn('Punisher', ob_html)
            self.assertIn('Санитайзер', ob_html)
            for banned in ('мини-сайт', 'mini-site', 'инфограф', 'infograph', 'карател'):
                self.assertNotIn(banned, ob_html.lower())

            # Trailing slash `/onboarding/` also resolves cleanly with 200 OK
            client.request("GET", "/onboarding/", headers={"Host": f"127.0.0.1:{self.port}"})
            ob_slash = client.getresponse()
            ob_slash.read()
            self.assertEqual(ob_slash.status, 200)

            # Query validation on `/onboarding`: unknown params -> 400, oversized query -> 414
            client.request("GET", "/onboarding?foo=1", headers={"Host": f"127.0.0.1:{self.port}"})
            bad_q = client.getresponse()
            bad_q.read()
            self.assertEqual(bad_q.status, 400)

            client.request("GET", "/onboarding?run=" + ("a" * 2100), headers={"Host": f"127.0.0.1:{self.port}"})
            long_q = client.getresponse()
            long_q.read()
            self.assertEqual(long_q.status, 414)

            client.request("GET", "/assets/onboarding.js", headers={"Host": f"127.0.0.1:{self.port}"})
            js_resp = client.getresponse()
            ob_js = js_resp.read().decode("utf-8")
            self.assertEqual(js_resp.status, 200)
            for banned in ('мини-сайт', 'mini-site', 'инфограф', 'infograph', 'карател'):
                self.assertNotIn(banned, ob_js.lower())
            for tpl_id in (
                'onboarding', 'project-onboarding', 'feature-development',
                'release-notes', 'deep-review', 'review', 'bug-hunt',
                'engineering-research', 'incident-triage',
                'knowledge-validation',
                'workspace-hygiene', 'block-context-preflight', 'block-grounded-review',
                'block-evidence-anchor',
            ):
                self.assertIn(f"'{tpl_id}':", ob_js)

            # Every CLI command string in onboarding.js and onboarding.html must parse through memory.parser()
            import re as _re
            import shlex as _shlex
            cli_parser = memory.parser()
            extracted_cmds = []
            for m in _re.finditer(r"([\"\'])(richi (?:[^\"\'\\]|\\.)+)\1", ob_js):
                raw_cmd = m.group(2).replace("\\'", "'").replace('\\"', '"')
                if raw_cmd.strip().endswith(("run", "show")):
                    continue
                extracted_cmds.append(raw_cmd)
            for m in _re.finditer(r'data-copy="(richi [^"]+)"', ob_html):
                extracted_cmds.append(m.group(1))
            self.assertGreaterEqual(len(extracted_cmds), 50)
            for cmd_str in extracted_cmds:
                cli_parser.parse_args(_shlex.split(cmd_str)[1:])

        st_add, added = self.fetch(
            "POST", "/api/scenarios",
            {"action": "save_category", "id": "sec-ops", "title": "SecOps", "description": "Security audits", "mode": "add"},
            key=self.key,
        )
        self.assertEqual(st_add, 200)
        self.assertEqual(added["status"], "created")

        st_scn, _ = self.fetch(
            "POST", "/api/scenarios",
            {
                "action": "add",
                "scope": "global",
                "definition": {
                    "format": "richi-scenario",
                    "format_version": 1,
                    "id": "sec-audit-1",
                    "title": "Sec Audit",
                    "category": "sec-ops",
                    "steps": [{"id": "s1", "type": "instruction", "title": "Audit", "needs": [], "params": {"text": "Audit"}}],
                },
            },
            key=self.key,
        )
        self.assertEqual(st_scn, 200)

        st_rm, rm = self.fetch(
            "POST", "/api/scenarios",
            {"action": "remove_category", "id": "sec-ops", "clear_scenarios": True},
            key=self.key,
        )
        self.assertEqual(st_rm, 200)
        self.assertEqual(rm["cleared_scenarios"], 1)
        self.assertEqual(rm["referenced_scenarios"], 0)

    def test_node_pure_and_dom_anti_clutter_catalog_rendering(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        pure_scn = _extract_pure_js(SCENARIOS_JS, "// scenarios-pure: begin.", "// scenarios-pure: end.")
        pure_blk = _extract_pure_js(BLOCKS_JS, "// scenario-blocks-pure: begin.", "// scenario-blocks-pure: end.")
        builtins_json = json.dumps([
            dict(rec, builtin=True, shadowed=False)
            for rec in scenarios.builtin_templates().values()
        ])

        script = (
            pure_scn
            + "\n"
            + pure_blk
            + "\nconst BUILTINS = "
            + builtins_json
            + r""";
const assert = require('node:assert/strict');

// 1. Complete SCN_BUILTIN_RU coverage across all 14 built-ins & every step
assert.equal(BUILTINS.length, 14);
for (const b of BUILTINS) {
  const ru = SCN_BUILTIN_RU[b.id];
  assert.ok(ru && ru.title && ru.description && ru.when_to_use, 'Missing RU metadata for ' + b.id);
  for (const st of b.definition.steps) {
    assert.ok(ru.steps && ru.steps[st.id], 'Missing RU step title for ' + b.id + '.' + st.id);
  }
}

// 2. C-07: CLI command generation uses --title= (safe for leading dash) & supports --clear-scenarios
assert.equal(
  scenarioCategoryCommand('add', 'ml-ops', '-ML Ops', 'Pipelines', ['--workspace', 'richi']),
  "richi --workspace richi scenario category add ml-ops --title='-ML Ops' --description=Pipelines"
);
assert.equal(
  scenarioCategoryCommand('remove', 'ml-ops', '', '', ['--workspace', 'richi'], {clearScenarios: true}),
  "richi --workspace richi scenario category remove ml-ops --clear-scenarios"
);

// 3. V-01: Multi-row backward edge routes cleanly through inter-row alley (y1+y2)/2 without +64 overshoot
const dInter = scenarioEdgePath(1000, 85, 36, 245, 1);
assert.ok(dInter.includes(',165 '), 'Expected inter-row midpoint loopY=165, got: ' + dInter);

// 3b. Reserved 'all' and 'uncategorized' rejected in draft validation/lint and never inferred as custom category
for (const rCat of ['all', 'uncategorized']) {
  const rDraft = {id: 't1', title: 'T', category: rCat, steps: [{id: 's1', type: 'instruction', title: 'S', needs: [], params: {text: 'ok'}}]};
  assert.ok(scenarioValidateDraft(rDraft).includes('зарезервирована'), rCat);
  assert.equal(scenarioLintDraft(rDraft).ok, false, rCat);
}
assert.equal(scenarioResolveCategories([], [{definition: {category: 'all'}}]).custom.length, 0);
"""
        )
        res = subprocess.run([node, "-"], input=script, text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

        # 4. Full VM DOM verification: shelves, C-01 blocks isolation, U-02 mapStore safety, bilingual search, clone localization, for_task filtering
        vm_script = r"""
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeEl(tag = 'div') {
  return {
    nodeType: tag === '#fragment' ? 11 : 1,
    tagName: String(tag).toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    open: false,
    children: [],
    get childNodes() { return this.children; },
    events: {},
    attrs: {},
    dataset: {},
    style: {},
    focus() {},
    add(opt) { this.children.push(opt); },
    close() {},
    showModal() {},
    getBoundingClientRect: () => ({top: 300, left: 0, width: 100, height: 30}),
    get childElementCount() { return this.children.length; },
    addEventListener(name, fn) { this.events[name] = fn; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    append(...items) {
      for (const it of items) {
        if (typeof it === 'string') this.children.push({nodeType: 3, nodeValue: it, tagName: '#text', textContent: it, children: [], childNodes: [], className: ''});
        else if (it && it.nodeType === 11) this.children.push(...it.children);
        else if (it) this.children.push(it);
      }
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    classList: {
      toggle(cls, force) {
        const has = this.contains(cls);
        const next = force === undefined ? !has : Boolean(force);
        if (next && !has) this.add(cls);
      },
      contains(cls) { return false; },
      add(...cls) { this.className = (this.className + ' ' + cls.join(' ')).trim(); },
      remove() {},
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
}
const elements = new Map();
const storage = new Map();
const document = {
  readyState: 'loading',
  body: makeEl('body'),
  documentElement: {lang: 'ru', style: {setProperty() {}}},
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
  createElement: tag => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  createDocumentFragment: () => makeEl('#fragment'),
  createTextNode: txt => ({nodeType: 3, nodeValue: String(txt), tagName: '#text', textContent: String(txt), children: [], childNodes: [], className: ''}),
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl('div'));
    return elements.get(id);
  },
};
const ctx = vm.createContext({
  document, window: {addEventListener() {}}, URL, URLSearchParams, AbortController,
  localStorage: {
    getItem: k => storage.has(k) ? storage.get(k) : null,
    setItem: (k, v) => storage.set(k, String(v)),
  },
  Option: class { constructor(text, val) { this.textContent = text; this.value = val; this.children = []; } },
  ResizeObserver: class { observe() {} },
  history: {state: null},
  location: new URL('http://127.0.0.1/'),
  setTimeout() {}, clearTimeout() {}, queueMicrotask,
  requestAnimationFrame: () => {},
  fetch: () => new Promise(() => {}),
});
const files = [
  'src/richi/map_assets/core.js',
  'src/richi/map_assets/rules.js',
  'src/richi/map_assets/scenarios.js',
  'src/richi/map_assets/scenario_blocks.js',
  'src/richi/map_assets/scenario_tasks.js',
  'src/richi/map_assets/scenario_run_window.js',
  'src/richi/map_assets/freshness.js',
  'src/richi/map_assets/boot.js',
];
for (const f of files) vm.runInContext(fs.readFileSync(f, 'utf8'), ctx, {filename: f});

ctx.MOCK_BUILTINS = """ + builtins_json + r""";
ctx.MOCK_STORED = [
  {
    id: 'my-ml-flow', scope: 'global', version: 2,
    definition: {
      id: 'my-ml-flow', title: 'My ML Pipeline', category: 'ml-ops',
      steps: [{id: 's1', type: 'instruction', title: 'Train', needs: [], params: {text: 'train'}}]
    }
  },
  {
    id: 'beta-only', scope: 'project', project_id: 'beta', version: 1,
    definition: {
      id: 'beta-only', title: 'Beta Only Flow', category: 'development',
      steps: [{id: 's1', type: 'instruction', title: 'Run', needs: [], params: {text: 'run'}}]
    }
  },
  {
    id: 'my-block', scope: 'global', version: 1,
    definition: {
      id: 'my-block', title: 'Reusable Block', tags: ['block'],
      steps: [{id: 'b1', type: 'instruction', title: 'Prep', needs: [], params: {text: 'prep'}}]
    }
  }
];
ctx.MOCK_CUSTOM_CATS = [
  {id: 'ml-ops', title: 'ML Ops', description: 'Custom ML category'},
  {id: 'empty-cat', title: 'Пустая рубрика', description: 'Ready for scenarios'}
];

function walk(node) {
  if (!node) return [];
  return [node, ...(node.children || []).flatMap(walk)];
}

// U-02: scenarioCommandHint works even if state.mapStore is temporarily undefined
vm.runInContext(`
  state.mapStore = undefined;
  assertCheckHint = scenarioCommandHint('Проверка');
`, ctx);
assert.ok(ctx.assertCheckHint.includes('Проверка'));

vm.runInContext(`
  state.mapStore = ['--workspace', 'sandbox'];
  state.mode = 'scenarios';
  scenariosState.subtab = 'definitions';
  scenariosState.data = {
    workspace: 'sandbox',
    scenarios: MOCK_STORED,
    builtin_templates: MOCK_BUILTINS,
    custom_categories: MOCK_CUSTOM_CATS,
    projects: [{id: 'alpha', name: 'Alpha'}, {id: 'beta', name: 'Beta'}],
    tasks: [{id: 'task:alpha-1', title: 'Fix webhook retries', project: 'alpha'}],
    runs: [],
    log: [],
    platform: {domain_views: [{id: 'review', available: true}]}
  };
  renderScenarios();
`, ctx);

let allNodes = walk(elements.get('scenarios-content'));
const subtabs = allNodes.filter(n => String(n.className || '').includes('scn-subtab'));
assert.equal(subtabs.find(b => b.textContent.startsWith('Сценарии (')).textContent, 'Сценарии (2 + 11)');
assert.equal(subtabs.find(b => b.textContent.startsWith('Кубики (')).textContent, 'Кубики (4)');

// V-08: No double parentheses in prettyStepLabel, hero badge on `onboarding`, Russian titles rendered
assert.equal(vm.runInContext(`prettyStepLabel({title: 'Bug sweep ({{matrix.pass_name}})'})`, ctx), 'Bug sweep (по каждому пункту)');
const heroCard = allNodes.find(n => n.tagName === 'ARTICLE' && String(n.className).includes('is-hero'));
assert.ok(heroCard, 'Hero Richi onboarding card must render first');
assert.ok(walk(heroCard).some(n => String(n.textContent).includes('Онбординг: интерактивное знакомство с возможностями Richi')));
const landLink = walk(heroCard).find(n => n.tagName === 'A' && n.href === '/onboarding');
assert.ok(landLink, 'Hero onboarding card must link directly to /onboarding');
assert.equal(landLink.textContent, '🧭 Onboarding ↗');
const guideBtn = walk(heroCard).find(n => n.tagName === 'BUTTON' && String(n.textContent).includes('Быстрый гид-песочница'));
assert.ok(guideBtn, 'Hero onboarding card menu must expose quick interactive sandbox guide');
guideBtn.events.click();
const dlgNodes = walk(elements.get('rule-dialog'));
assert.ok(dlgNodes.some(n => String(n.textContent).includes('Engineering Decision OS: единая инфраструктура решений и совместной работы ИИ-агентов')));
// Step through all 6 interactive stages in the guide modal
for (let s = 0; s < 5; s++) {
  const nxt = walk(elements.get('rule-dialog')).find(n => n.tagName === 'BUTTON' && n.textContent === 'Дальше →');
  assert.ok(nxt, 'Missing Next button on stage ' + s);
  nxt.events.click();
}
assert.ok(walk(elements.get('rule-dialog')).some(n => String(n.textContent).includes('Память и свежесть, Санитайзер и ваш первый практический шаг')));

// Collapsible Richi system shelf is <details> open by default with 2 cards
const sysShelf = allNodes.find(n => String(n.className || '').includes('scn-system-shelf'));
assert.equal(sysShelf.tagName, 'DETAILS');
assert.equal(sysShelf.open, true);
assert.equal(walk(sysShelf).filter(n => n.tagName === 'ARTICLE').length, 2);

// C-01 / P-12 [P0]: Selecting category 'review' on Scenarios must NOT hide blocks on 'Кубики'!
vm.runInContext(`
  scenariosState.category = 'review';
  scenariosState.subtab = 'blocks';
  renderScenarios();
`, ctx);
const blockArticles = walk(elements.get('scenarios-content')).filter(n => n.tagName === 'ARTICLE');
assert.equal(blockArticles.length, 4, 'All 4 blocks must remain visible when category filter is active');

// P-13: Empty custom category shows welcoming empty state with direct create CTA
vm.runInContext(`
  scenariosState.subtab = 'definitions';
  scenariosState.category = 'empty-cat';
  renderScenarios();
`, ctx);
assert.ok(walk(elements.get('scenarios-content')).some(n => String(n.textContent).includes('Категория «Пустая рубрика» пока пуста')));

// Bilingual search: Russian query finds English-stored built-in template, and cloning localizes draft
vm.runInContext(`
  scenariosState.category = 'all';
  scenariosState.query = 'аудит границ';
  renderScenarios();
`, ctx);
const searchHits = walk(elements.get('scenarios-content')).filter(n => n.tagName === 'ARTICLE');
assert.ok(searchHits.some(c => walk(c).some(n => n.textContent === 'deep-review')));
vm.runInContext(`
  scenariosState.query = '';
  const deepTpl = MOCK_BUILTINS.find(b => b.id === 'deep-review');
  openScenarioEditor({copyFrom: deepTpl});
`, ctx);
assert.ok(vm.runInContext(`scenariosState.editing.draft.title`, ctx).includes('Глубокое ревью'));
assert.equal(vm.runInContext(`scenariosState.editing.draft.inputs.target.title`, ctx), 'Изменения Git для ревью');
vm.runInContext(`scenariosState.editing = null;`, ctx);

// P-03: for_task mode hides foreign-project ('beta') scenario when task belongs to 'alpha', and ephemerally collapses system & onboarding shelves
vm.runInContext(`
  scenariosState.forTaskId = 'task:alpha-1';
  scenariosState.forTaskProject = 'alpha';
  scenariosState.category = 'all';
  renderScenarios();
`, ctx);
const forTaskNodes = walk(elements.get('scenarios-content'));
assert.equal(forTaskNodes.some(n => n.textContent === 'beta-only'), false, 'Foreign project scenario must be hidden in for_task mode');
const forTaskSys = forTaskNodes.find(n => String(n.className || '').includes('scn-system-shelf'));
assert.equal(forTaskSys.open, false, 'System shelf ephemerally collapsed during task launch');
"""
        res_vm = subprocess.run([node, "-"], input=vm_script, cwd=str(REPO_ROOT), text=True, capture_output=True)
        self.assertEqual(res_vm.returncode, 0, f"stdout={res_vm.stdout}\nstderr={res_vm.stderr}")

    def test_onboarding_dom_dag_geometry_live_hud_and_run_window_storage_links(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        script = r"""
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeNode(tag, id = '') {
  const n = {
    tagName: String(tag).toUpperCase(),
    id,
    className: '',
    textContent: '',
    href: '',
    value: '',
    hidden: false,
    open: false,
    attrs: {},
    dataset: {},
    style: {},
    events: {},
    children: [],
    focus() {},
    close() { this.open = false; },
    showModal() { this.open = true; },
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === 'id') this.id = String(v);
      if (k === 'class') this.className = String(v);
    },
    getAttribute(k) {
      if (k === 'id') return this.id || this.attrs.id || null;
      if (k === 'class') return this.className || this.attrs.class || null;
      return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    },
    addEventListener(ev, fn) { this.events[ev] = fn; },
    append(...items) {
      for (const it of items) {
        if (typeof it === 'string') this.children.push({tagName: '#text', textContent: it, children: [], attrs: {}});
        else if (it) this.children.push(it);
      }
    },
    replaceChildren(...items) { this.children = []; this.append(...items); },
    contains(target) {
      if (target === this) return true;
      return this.children.some(c => c && typeof c.contains === 'function' && c.contains(target));
    },
    scrollIntoView() {},
    classList: {
      add(...cls) { n.className = Array.from(new Set((n.className + ' ' + cls.join(' ')).trim().split(/\s+/).filter(Boolean))).join(' '); },
      remove(...cls) { n.className = n.className.split(/\s+/).filter(c => c && !cls.includes(c)).join(' '); },
      contains(c) { return n.className.split(/\s+/).includes(c); },
      toggle(c, force) {
        const has = this.contains(c);
        const next = force === undefined ? !has : Boolean(force);
        if (next) this.add(c); else this.remove(c);
      },
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const all = walk(this).slice(1);
      const mData = sel.match(/^\[([a-z0-9_-]+)="([^"]+)"\]$/i);
      if (mData) return all.filter(x => x.getAttribute && x.getAttribute(mData[1]) === mData[2]);
      const mData2 = sel.match(/^\[([a-z0-9_-]+)="([^"]+)"\]\[([a-z0-9_-]+)="([^"]+)"\]$/i);
      if (mData2) return all.filter(x => x.getAttribute && x.getAttribute(mData2[1]) === mData2[2] && x.getAttribute(mData2[3]) === mData2[4]);
      if (sel === 'summary') return all.filter(x => x.tagName === 'SUMMARY');
      if (sel === '.svg-node[data-arch]') return all.filter(x => x.getAttribute && x.getAttribute('data-arch'));
      if (sel === '.svg-node[data-graph]') return all.filter(x => x.getAttribute && x.getAttribute('data-graph'));
      return [];
    },
  };
  return n;
}

function walk(root) {
  if (!root) return [];
  return [root, ...(root.children || []).flatMap(walk)];
}

(async () => {
  const byId = new Map();
  const ensure = (id, tag = 'div') => {
    if (!byId.has(id)) byId.set(id, makeNode(tag, id));
    return byId.get(id);
  };
  const archSvg = ensure('arch-svg', 'svg');
  for (const k of ['agents','graph','search','rules','scenarios','review','hygiene','sqlite','artifacts','gitblobs','sync']) {
    const g = makeNode('g'); g.setAttribute('data-arch', k); archSvg.append(g);
  }
  const graphSvg = ensure('graph-svg', 'svg');
  for (const k of ['project','concept','task_decision_card','decision_v2','decision_v1','exp_dead_end','exp_hypothesis','artifact','git_source','measurements']) {
    const g = makeNode('g'); g.setAttribute('data-graph', k); graphSvg.append(g);
  }
  for (const id of [
    'arch-pill-bar','arch-inspector','graph-phase-bar','graph-pill-bar','graph-inspector',
    'g-badge-work','g-badge-card','g-dec2-bg','g-dec2-pill','g-dec2-state','tether-dec-git','g-punisher-box','g-punisher-line1','g-punisher-line2',
    'playbook-shell','workbench-shell','dag-goal-picks','dag-shelves','dag-scenarios','dag-header-bar','dag-svg','dag-step-detail','dag-reset-focus','catalog-matrix',
    'live-run-hud','stat-workspace','stat-projects','stat-rules-sub','stat-projects-cta','stat-scenarios-sub','stat-agents','stat-agents-sub','stat-agents-cta','surfaces-menu','qs-cli-code'
  ]) ensure(id);

  const mockRunPayload = {
    run: {
      run_id: 'run_ob_42',
      scenario_id: 'onboarding',
      status: 'waiting',
      updated_at: new Date().toISOString(),
      steps: [
        { key: 'check_workspace_memory', status: 'done' },
        { key: 'welcome_and_live_radar', status: 'done' },
        { key: 'choose_tour_style', status: 'waiting_human', gate: { options: ['interactive_walkthrough', 'quick_cheatsheet'] } },
      ],
    },
    log: [],
  };

  const doc = {
    readyState: 'complete',
    hidden: false,
    body: makeNode('body'),
    addEventListener() {},
    createElement: t => makeNode(t),
    createElementNS: (_ns, t) => makeNode(t),
    getElementById: id => byId.get(id) || null,
    querySelectorAll: () => [],
  };

  const obCtx = vm.createContext({
    document: doc,
    window: { location: { search: '?run=run_ob_42' }, addEventListener() {} },
    navigator: { clipboard: { writeText: async () => {} } },
    sessionStorage: { getItem: () => null, setItem() {} },
    URLSearchParams,
    setTimeout() { return 1; },
    clearTimeout() {},
    fetch: async (url) => {
      if (url === '/api/health') return { ok: true, json: async () => ({ workspace: 'sandbox', store_arguments: ['--workspace', 'sandbox'] }) };
      if (url === '/api/scenarios') return { ok: true, json: async () => ({
        workspace: 'sandbox',
        projects: [{id: 'alpha'}, {id: 'beta'}],
        custom_categories: [{id: 'ml-ops', title: 'ML Конвейеры'}],
        scenarios: [
          {id: 'review', scope: 'project', project_id: 'alpha', source: 'stored', definition: {title: 'Alpha Review', category: 'review', steps: [{id: 's1', type: 'instruction', title: 'Audit'}]}},
          {id: 'deploy', scope: 'project', project_id: 'alpha', source: 'stored', definition: {title: 'Deploy Flow', category: 'ml-ops', steps: [{id: 'd1', type: 'instruction', title: 'Ship'}]}},
          {id: 'deploy', scope: 'project', project_id: 'beta', source: 'stored', definition: {title: 'Deploy Flow', category: 'ml-ops', steps: [{id: 'd1', type: 'instruction', title: 'Ship'}]}},
        ],
        runs: []
      }) };
      if (url === '/api/tracker/agents') return { ok: true, json: async () => ({ agents: [{name: 'Codex', detected: true, connection: 'configured'}] }) };
      if (url === '/api/rules') return { ok: true, json: async () => ({ rules: [] }) };
      if (String(url).startsWith('/api/scenarios/run?id=run_ob_42')) return { ok: true, json: async () => mockRunPayload };
      return { ok: false, json: async () => ({}) };
    },
  });

  vm.runInContext(fs.readFileSync('src/richi/map_assets/onboarding.js', 'utf8'), obCtx, { filename: 'onboarding.js' });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  // 1. Live HUD rendered from `{ run: { steps: [{ status: 'waiting_human', gate: { options } }] } }` with positional `scenario answer`
  const hud = byId.get('live-run-hud');
  assert.equal(hud.hidden, false, 'HUD must be visible for active waiting_human run');
  const hudTexts = walk(hud).map(n => n.textContent || '').join(' | ');
  assert.ok(hudTexts.includes('Ждёт вашего выбора в чате'), hudTexts);
  assert.ok(hudTexts.includes('Пошаговый интерактивный тур с примерами'), hudTexts);
  const scnLink = walk(hud).find(n => n.tagName === 'A' && String(n.href).startsWith('/#scenarios?run='));
  assert.equal(scnLink.href, '/#scenarios?run=run_ob_42');
  const cliChip = walk(hud).find(n => String(n.className || '').includes('ob-cmd-chip'));
  assert.ok(cliChip, 'CLI scenario answer chip must exist');
  let copiedCmd = '';
  obCtx.navigator.clipboard.writeText = async (txt) => { copiedCmd = txt; };
  cliChip.events.click();
  await new Promise(r => setImmediate(r));
  assert.equal(copiedCmd, 'richi --workspace sandbox scenario answer run_ob_42 choose_tour_style interactive_walkthrough');
  assert.equal(byId.get('qs-cli-code').textContent, 'richi --workspace sandbox scenario run onboarding');
  assert.equal(byId.get('stat-agents').textContent, '1 подкл. / 1 доступно');
  assert.ok(byId.get('dag-shelves').children.some(b => b.textContent === 'ML Конвейеры (2)'), 'Custom category title and project-scoped scenarios from both alpha and beta must hydrate without colliding');

  // 1b. Roving tabindex + ArrowRight keyboard navigation on `#arch-pill-bar` + valid JSON in Workbench tab 2
  const archTabs = byId.get('arch-pill-bar').children;
  assert.equal(archTabs[0].getAttribute('tabindex'), '0');
  assert.equal(archTabs[1].getAttribute('tabindex'), '-1');
  archTabs[0].click = () => archTabs[0].events.click();
  archTabs[1].click = () => archTabs[1].events.click();
  byId.get('arch-pill-bar').events.keydown({ key: 'ArrowRight', target: archTabs[0], preventDefault() {} });
  assert.equal(archTabs[0].getAttribute('tabindex'), '-1');
  assert.equal(archTabs[1].getAttribute('tabindex'), '0');

  const wbTabs = walk(byId.get('workbench-shell')).filter(n => n.getAttribute && n.getAttribute('role') === 'tab');
  wbTabs[1].events.click();
  const compactJsonPre = walk(byId.get('workbench-shell')).find(n => n.tagName === 'PRE');
  const parsedCompact = JSON.parse(compactJsonPre.textContent);
  assert.equal(parsedCompact.schema_version, 2);
  assert.equal(parsedCompact.view, 'compact');
  assert.ok(parsedCompact.nodes.some(n => n.id === 'entry:BILL-418'));

  // 1c. Every GRAPH_NODES JSON payload rendered into `#graph-inspector` parses cleanly; export them to stdout for Python schema validation
  const graphPayloads = {};
  for (const btn of byId.get('graph-pill-bar').children) {
    btn.events.click();
    const pre = walk(byId.get('graph-inspector')).find(n => n.tagName === 'PRE');
    assert.ok(pre, 'Missing JSON pre for ' + btn.textContent);
    const parsed = JSON.parse(pre.textContent);
    graphPayloads[btn.textContent] = parsed;
  }
  console.log('GRAPH_PAYLOADS_JSON=' + JSON.stringify(graphPayloads));

  // 2. Check all 14 built-in + 3 project-scoped DAG layouts in `#dag-svg` have zero overlapping node rectangles and preserve built-in `review`
  const catButtons = walk(byId.get('catalog-matrix')).filter(n => n.tagName === 'BUTTON');
  assert.equal(catButtons.length, 17, 'All 14 built-ins + 3 project-scoped custom scenarios must coexist without colliding');
  const catCodes = catButtons.map(b => walk(b).find(n => n.tagName === 'CODE')?.textContent);
  assert.ok(catCodes.includes('review'), 'Built-in review must not be clobbered by project-scoped alpha:review');
  assert.ok(catCodes.includes('alpha:review'));
  assert.ok(catCodes.includes('alpha:deploy') && catCodes.includes('beta:deploy'));
  for (const btn of catButtons) {
    btn.events.click();
    const dagSvg = byId.get('dag-svg');
    const nodeRects = dagSvg.children
      .filter(c => c.tagName === 'G')
      .map(g => g.children.find(ch => ch.tagName === 'RECT'))
      .map(r => ({ x: Number(r.attrs.x), y: Number(r.attrs.y), w: Number(r.attrs.width), h: Number(r.attrs.height) }));
    assert.ok(nodeRects.length >= 1);
    for (let i = 0; i < nodeRects.length; i++) {
      for (let j = i + 1; j < nodeRects.length; j++) {
        const a = nodeRects[i], b = nodeRects[j];
        const overlap = a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
        assert.equal(overlap, false, 'Overlapping DAG nodes detected: ' + JSON.stringify([a, b]));
      }
    }
  }

  // 3. `scenario_run_window.js` renders clickable `/#storage?uri=...` links for `ra:...` step artifacts
  const rwElements = new Map([['scenarios-panel', makeNode('div', 'scenarios-panel')]]);
  const rwDoc = {
    readyState: 'complete',
    hidden: false,
    body: makeNode('body'),
    documentElement: { lang: 'ru' },
    addEventListener() {},
    contains: () => true,
    createElement: t => makeNode(t),
    createElementNS: (_ns, t) => makeNode(t),
    getElementById(id) { return rwElements.get(id) || null; },
  };
  const rwWin = {
    addEventListener() {},
    richiStoreArgs: () => ['--workspace', 'sandbox'],
  };
  const rwCtx = vm.createContext({
    document: rwDoc,
    window: rwWin,
    location: new URL('http://127.0.0.1/#scenarios'),
    history: { state: null, pushState() {}, replaceState() {}, back() {} },
    URL, URLSearchParams, AbortController, HTMLElement: class {},
    navigator: { clipboard: { writeText: async () => {} } },
    setInterval() { return 1; }, clearInterval() {}, setTimeout() {}, clearTimeout() {},
    fetch: async () => ({
      ok: true,
      json: async () => ({
        run: {
          run_id: 'run_art_1',
          scenario_id: 'engineering-research',
          scenario_title: 'Research',
          status: 'done',
          project_id: 'alpha',
          user_task_id: 'BILL-418',
          definition: { steps: [{ id: 's1', type: 'instruction', title: 'Bench', needs: [] }] },
          steps: [{
            key: 's1',
            title: 'Bench',
            type: 'instruction',
            status: 'done',
            summary: 'Recorded k6 report',
            artifacts: [{ uri: 'ra:7c9e41b02f8a6d13', title: 'k6.json' }, 'notes/local.txt'],
          }],
          findings: [],
        },
        log: [],
      }),
    }),
  });
  rwDoc.body.append = (...items) => {
    for (const it of items) {
      if (it && it.id) rwElements.set(it.id, it);
      rwDoc.body.children.push(it);
    }
  };
  vm.runInContext(fs.readFileSync('src/richi/map_assets/scenario_run_window.js', 'utf8'), rwCtx, { filename: 'scenario_run_window.js' });
  rwWin.openScenarioRunWindow('run_art_1');
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  const dlg = rwElements.get('run-dialog');
  assert.ok(dlg, 'run-dialog must exist');
  const artLinks = walk(dlg).filter(n => n.tagName === 'A' && String(n.className || '').includes('rw-artifact-link'));
  assert.equal(artLinks.length, 2, 'The run result and its originating step both link to the artifact');
  assert.ok(artLinks.every(a => a.href === '#storage?uri=ra%3A7c9e41b02f8a6d13&project=alpha'));

  // 4. Navigating away from `#scenarios` closes `#run-dialog` without overwriting the destination `#storage` hash
  assert.equal(dlg.open, true);
  rwCtx.location.href = 'http://127.0.0.1/#storage?uri=ra%3A7c9e41b02f8a6d13';
  rwWin.closeScenarioRunWindow({fromHistory: true});
  assert.equal(dlg.open, false);
  assert.equal(rwCtx.location.hash, '#storage?uri=ra%3A7c9e41b02f8a6d13');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        res = subprocess.run([node, "-"], input=script, cwd=str(REPO_ROOT), text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

        # 5. Validate extracted `onboarding.js` `GRAPH_NODES` payloads directly against canonical Richi Python schemas!
        from richi import artifacts, freshness, git_evidence, graph
        marker_line = [ln for ln in res.stdout.splitlines() if ln.startswith("GRAPH_PAYLOADS_JSON=")][0]
        payloads = json.loads(marker_line[len("GRAPH_PAYLOADS_JSON="):])

        schema_tmp = tempfile.TemporaryDirectory(prefix="richi-ob-schema-")
        self.addCleanup(schema_tmp.cleanup)
        schema_root = Path(schema_tmp.name).resolve()
        schema_db = schema_root / "schema.db"
        sample_file = schema_root / "k6.json"
        sample_file.write_text('{"p99_ms": 6.4}\n', encoding="utf-8")

        def _schema_cli(*cli_args):
            buf_out = io.StringIO()
            with (
                mock.patch.dict(os.environ, cli_environment(schema_root), clear=True),
                redirect_stdout(buf_out),
            ):
                rc = memory.main(["--compact-json", "--db", str(schema_db), *cli_args])
            self.assertEqual(rc, 0)
            return json.loads(buf_out.getvalue())

        _schema_cli("init")

        with closing(memory.connect(schema_db)) as conn:
            with memory.transaction(conn):
                # Project payload -> memory.project_put
                proj_res = memory.project_put(conn, payloads["Проект: billing"])
                self.assertEqual(proj_res["status"], "created")
                # Concept payload -> graph.put(..., "entity", memory)
                concept_res = graph.put(conn, payloads["Понятие: Slot"], "entity", memory)
                self.assertEqual(concept_res["status"], "created")
                # Task + decision_card, Decision v2, Decision v1, Hypothesis -> memory.entry_put
                for label in (
                    "Задача + decision_card",
                    "Решение v2 (confirmed)",
                    "Решение v1 (superseded)",
                    "Гипотеза (карантин)",
                ):
                    ent_res = memory.entry_put(conn, payloads[label])
                    self.assertEqual(ent_res["status"], "created", label)

        # Publish a real artifact via CLI (`richi artifact put` / `richi artifact show`) so `exp_dead_end` validates through `entry_put`
        published = _schema_cli(
            "artifact", "put", str(sample_file),
            "--id", "bill-418-k6",
            "--project", "billing",
            "--title", "Отчёт k6",
            "--type", "report",
            "--base", "0",
            "--task", "BILL-418",
            "--request-id", "bill-418-k6-v1",
        )
        shortened = _schema_cli("artifact", "shorten", published["version_uri"])
        shown_art = _schema_cli("artifact", "show", shortened["short_uri"])
        self.assertTrue(set(payloads["Артефакт ra:7c9e…"]).issubset(set(shown_art)))

        dead_end_payload = json.loads(json.dumps(payloads["Тупиковый опыт"]))
        self.assertRegex(dead_end_payload["sources"][0]["reference"], r"^ra:[0-9a-f]{16}$")
        dead_end_payload["sources"][0]["reference"] = shortened["short_uri"]
        with closing(memory.connect(schema_db)) as conn, memory.transaction(conn):
            de_res = memory.entry_put(conn, dead_end_payload)
            self.assertEqual(de_res["status"], "created")

        # Verify `decision_v2` and `git_source` anchors satisfy `git_evidence.validate_anchor` & `freshness._inspect_sources` (`git_only`, not `unanchored_code`)
        git_evidence.validate_anchor(payloads["Коммит и код в Git"])
        src_info = freshness._inspect_sources(payloads["Решение v2 (confirmed)"]["sources"])
        self.assertTrue(src_info["has_structured_git"])
        self.assertFalse(src_info["unanchored_code"])

    def test_storage_step_js_editor_lint_extract_block_and_inspector(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        pure_scn = _extract_pure_js(SCENARIOS_JS, "// scenarios-pure: begin.", "// scenarios-pure: end.")
        pure_blk = _extract_pure_js(BLOCKS_JS, "// scenario-blocks-pure: begin.", "// scenario-blocks-pure: end.")
        script = (
            pure_scn
            + "\n"
            + pure_blk
            + r"""
const assert = require('node:assert/strict');

// 1. SCN_STEP_TYPES exposes 12 authorable step types including `storage` («Хранилище»)
assert.equal(SCN_STEP_TYPES.length, 12);
const stMeta = SCN_STEP_META.storage;
assert.ok(stMeta && stMeta.label === 'Хранилище' && stMeta.role === 'agent');

const planningDraft = scenarioNormalizeDraft({
  id:'plan', title:'Plan', steps:[{id:'context',type:'memory.brief',params:{question:'Earlier experiments',for_planning:true}}]
});
assert.equal(planningDraft.steps[0].params.for_planning,true);
assert.equal(scenarioSummarizeImportSurface(planningDraft).memoryReads[0].forPlanning,true);
scenarioSetPlanning(planningDraft.steps[0].params,false);
assert.equal(scenarioNormalizeDraft(planningDraft).steps[0].params.for_planning,undefined);
assert.equal(scenarioNormalizeDraft(planningDraft).format_version,1);
scenarioSetPlanning(planningDraft.steps[0].params,true);
assert.equal(scenarioNormalizeDraft(planningDraft).format_version,2);

// 2. Normalize, validate, and lint `storage` step (including secret & invalid slug rejection)
const validDraft = scenarioNormalizeDraft({
  id: 'store-flow',
  title: 'Store Flow',
  inputs: { slug: { type: 'string', default: 'weekly-audit' }, api_key: { type: 'secret' } },
  steps: [
    { id: 'prep', type: 'instruction', title: 'Prep', needs: [], params: { text: 'Collect metrics' } },
    {
      id: 'save_art',
      type: 'storage',
      title: 'Save to /#storage',
      needs: ['prep'],
      params: {
        text: 'Publish {{steps.prep.summary}} into /#storage',
        artifact_id: 'audit-{{inputs.slug}}',
        artifact_type: 'report',
      },
      checks: [{ kind: 'artifacts_required', count: 1 }],
    },
  ],
});
assert.equal(scenarioValidateDraft(validDraft), '');
assert.equal(scenarioLintDraft(validDraft).ok, true);

const secretSlugDraft = JSON.parse(JSON.stringify(validDraft));
secretSlugDraft.steps[1].params.artifact_id = '{{inputs.api_key}}';
const secretLint = scenarioLintDraft(secretSlugDraft);
assert.equal(secretLint.ok, false);
assert.ok(secretLint.issues.some(i => i.message.includes('Секрет')));

const badCharsDraft = JSON.parse(JSON.stringify(validDraft));
badCharsDraft.steps[1].params.artifact_id = 'bad space';
assert.ok(scenarioValidateDraft(badCharsDraft).includes('ID артефакта'));
assert.equal(scenarioLintDraft(badCharsDraft).ok, false);

// 3. Extract `storage` step into a reusable Block («Сохранить в кубик»)
const extracted = scenarioExtractBlockFromSteps(validDraft, ['save_art'], {
  id: 'block-custom-storage',
  title: 'Custom Storage Block',
});
assert.equal(extracted.blockDef.steps.length, 1);
assert.equal(extracted.blockDef.steps[0].type, 'storage');
assert.equal(extracted.blockDef.steps[0].params.artifact_id, 'audit-{{inputs.slug}}');
assert.ok(extracted.blockDef.inputs.slug, 'Input slug preserved in extracted block');
assert.ok(
  Object.values(extracted.callBindings).includes('{{steps.prep.summary}}'),
  'Upstream step ref converted to block input binding: ' + JSON.stringify(extracted.callBindings)
);

// 4. Import security surface summarizes `storageSteps` and `artifacts_required`
const surf = scenarioSummarizeImportSurface(validDraft);
assert.equal(surf.storageSteps.length, 1);
assert.equal(surf.storageSteps[0].artifactId, 'audit-{{inputs.slug}}');
assert.ok(surf.checks.includes('artifacts_required'));
"""
        )
        res = subprocess.run([node, "-"], input=script, text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")



class OnboardingDagParityTests(unittest.TestCase):
    """The onboarding page draws built-in DAGs from its own copy; it must follow the templates."""

    def test_onboarding_dags_follow_builtin_templates(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        source = (serve.BASE / "map_assets" / "onboarding.js").read_text(encoding="utf-8")
        start = source.index("  const BUILTIN_DAGS = {")
        end = source.index("\n  };\n", start) + len("\n  };\n")
        script = source[start:end] + "\nprocess.stdout.write(JSON.stringify(BUILTIN_DAGS));\n"
        res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        drawn = json.loads(res.stdout)
        templates = scenarios.builtin_templates()

        def closure(steps):
            needs = {step["id"]: set(step.get("needs") or ()) for step in steps}
            reach = {}

            def ancestors(step_id):
                if step_id not in reach:
                    reach[step_id] = set()
                    for parent in needs[step_id]:
                        reach[step_id] |= {parent} | ancestors(parent)
                return reach[step_id]

            return {step_id: ancestors(step_id) for step_id in needs}

        self.assertEqual(set(drawn), set(templates))
        for template_id, dag in drawn.items():
            with self.subTest(template=template_id):
                self.assertIn(template_id, templates)
                expected = templates[template_id]["definition"]["steps"]
                self.assertEqual([step["id"] for step in dag["steps"]], [step["id"] for step in expected])
                self.assertEqual([step["type"] for step in dag["steps"]], [step["type"] for step in expected])
                for step, source_step in zip(dag["steps"], expected):
                    # The page may omit edges implied by others, never add new ones.
                    self.assertLessEqual(set(step["needs"]), set(source_step.get("needs") or ()), step["id"])
                    if not dag.get("isBlock"):
                        self.assertEqual(
                            step.get("role") == "subagent",
                            bool((source_step.get("hints") or {}).get("subagent")),
                            step["id"],
                        )
                    if template_id == "deep-review":
                        self.assertEqual(
                            list(step.get("checks") or ()),
                            [chk["kind"] for chk in (source_step.get("checks") or ())],
                            step["id"],
                        )
                self.assertEqual(closure(dag["steps"]), closure(expected))


if __name__ == "__main__":
    unittest.main()
