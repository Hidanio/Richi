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
        stdin = io.StringIO(stdin_text or "")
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

    def test_all_19_builtin_templates_onboarding_tour_and_execution_contracts(self):
        templates = scenarios.builtin_templates()
        expected_categories = {
            "onboarding": "onboarding",
            "project-onboarding": "onboarding",
            "feature-development": "development",
            "spec-feature": "development",
            "pr-ready": "development",
            "release-notes": "development",
            "architecture-review": "review",
            "deep-review": "review",
            "review": "review",
            "pre-commit-review": "review",
            "bug-hunt": "review",
            "engineering-research": "research",
            "incident-triage": "research",
            "baseline-check": "research",
            "knowledge-validation": "system",
            "knowledge-curation": "system",
            "workspace-hygiene": "system",
            "block-context-preflight": None,
            "block-human-signoff": None,
        }
        self.assertEqual(set(templates), set(expected_categories))
        new_ids = {
            "onboarding", "project-onboarding", "architecture-review", "feature-development",
            "engineering-research", "knowledge-validation", "knowledge-curation", "workspace-hygiene",
        }
        for tid, expected_cat in expected_categories.items():
            defn = templates[tid]["definition"]
            self.assertEqual(scenario_format.normalize(scenario_format.normalize(defn)), scenario_format.normalize(defn), tid)
            if tid in new_ids:
                self.assertEqual(scenario_format.normalize(defn), defn, tid)
            self.assertEqual(defn.get("category"), expected_cat, tid)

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
                "data": {"connected_agents": ["claude", "codex", "cursor", "antigravity"], "environment_summary": {"projects": 0}},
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

        # Fast-track `--input depth=hands_on_setup` skips intermediate gates and saves card cleanly even when tour steps were skipped!
        ob_fast = self.cli("scenario", "run", "onboarding", "--input", "depth=hands_on_setup", db=fresh_db)
        ob_fast_id = ob_fast["run_id"]
        self.cli("scenario", "claim", ob_fast_id, "welcome_and_live_radar", db=fresh_db)
        rep_radar_fast = self.cli(
            "scenario", "report", ob_fast_id, "welcome_and_live_radar", "--json", "-", db=fresh_db,
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Fast radar ready.",
                "data": {"connected_agents": ["antigravity"], "environment_summary": {"projects": 0}},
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
            ("knowledge-curation", ()),
            ("workspace-hygiene", ()),
        ):
            plan_ws = self.cli("scenario", "plan", workspace_ready_id, *extra_inputs)
            self.assertTrue(plan_ws["ready_to_run"], workspace_ready_id)
            run_ws = self.cli("scenario", "run", workspace_ready_id, *extra_inputs)
            self.assertEqual(run_ws["status"], "running", workspace_ready_id)
            self.cli("scenario", "cancel", run_ws["run_id"])

        # Project-bound engineering templates (architecture-review, feature-development) require --project
        self.assertEqual(self.cli("scenario", "run", "architecture-review", ok=False)["code"], "invalid_input")
        self.assertEqual(
            self.cli("scenario", "run", "feature-development", "--input", "feature=Auth tokens", ok=False)["code"],
            "invalid_input",
        )

    def test_architecture_review_eval_pinning_roadmap_tasks_skip_safety_and_review_hub_isolation(self):
        pp = ("--project-path", str(self.repo))

        # 1. C-03: `scenario eval architecture-review` binds `target` to golden `head_rev`
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.repo), text=True).strip()
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "base-marker"], cwd=str(self.repo), check=True)
        head2_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.repo), text=True).strip()
        self.cli(
            "scenario", "golden", "add", "--json", "-",
            stdin_text=json.dumps({
                "id": "arch-case-1",
                "project": "svc",
                "base_rev": head_sha,
                "head_rev": head2_sha,
                "expected_bugs": [{"file": "src/service.py", "line_range": [1, 4], "description": "Unchecked boundary"}],
            }),
        )
        ev = self.cli(*pp, "scenario", "eval", "architecture-review", "--case", "arch-case-1", "--memory-mode", "clean")
        ev_status = self.cli("scenario", "status", ev["run_id"])
        self.assertEqual(ev_status["inputs"]["target"], f"{head_sha}...{head2_sha}")

        # 2. P-06: Deferred `feature-development` run must NOT pollute Review Hub `runs_analyzed`
        fd = self.cli(*pp, "scenario", "run", "feature-development", "--input", "feature=Add rate limiter")
        fd_id = fd["run_id"]
        self.cli(*pp, "scenario", "claim", fd_id, "design_plan")
        self.cli(
            *pp, "scenario", "report", fd_id, "design_plan", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Plan ready", "data": {"affected_files": ["src/service.py"], "invariants": ["idempotent"]}}),
        )
        ans_defer = self.cli(*pp, "scenario", "answer", fd_id, "approve_design", "defer")
        self.assertEqual(ans_defer["run_status"], "done")
        self.assertEqual(self.cli("scenario", "review-hub", "--project", "svc")["runs_analyzed"], 0)

        # 3. Full `architecture-review` run 1 on `target=src/service.py` with `adopt_roadmap` -> `create_roadmap_tasks` -> `record_review`
        ar = self.cli(*pp, "scenario", "run", "architecture-review", "--input", "target=src/service.py")
        ar_id = ar["run_id"]
        finding = {
            "file": "src/service.py",
            "line": 3,
            "severity": "P1",
            "title": "Unchecked dictionary lookup on boundary input",
            "evidence": "Line 3 accesses req['user'] directly without validating request schema.",
        }
        self.cli(*pp, "scenario", "claim", ar_id, "structural_audit")
        self.cli(*pp, "scenario", "claim", ar_id, "runtime_risk_audit")
        self.cli(
            *pp, "scenario", "report", ar_id, "structural_audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 boundary issue", "data": {"findings": [finding]}}),
        )
        self.cli(
            *pp, "scenario", "report", ar_id, "runtime_risk_audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": []}}),
        )
        self.cli(*pp, "scenario", "claim", ar_id, "architecture_critic")
        self.cli(
            *pp, "scenario", "report", ar_id, "architecture_critic", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Confirmed 1 boundary risk", "data": {"findings": [finding], "disproved": []}}),
        )
        ans = self.cli(*pp, "scenario", "answer", ar_id, "roadmap_gate", "adopt_roadmap", "--comment", "Capture task")
        self.assertEqual(ans["run_status"], "running")
        self.cli(*pp, "scenario", "claim", ar_id, "create_roadmap_tasks")
        rep_tasks = self.cli(
            *pp, "scenario", "report", ar_id, "create_roadmap_tasks", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Created 1 backlog task", "data": {"created_tasks": ["task:boundary-1"]}}),
        )
        self.assertEqual(rep_tasks["run_status"], "done")
        saved_entry = self.cli("entry", "get", f"investigation:scenario-{ar_id}-record_review")
        self.assertEqual(saved_entry["knowledge_state"], "confirmed")

        # 4. C-02: A newer clean `architecture-review` run on `target=src/other.py` must NOT mark `src/service.py` finding as `likely_fixed`!
        ar2 = self.cli(*pp, "scenario", "run", "architecture-review", "--input", "target=src/other.py")
        ar2_id = ar2["run_id"]
        for step_id in ("structural_audit", "runtime_risk_audit"):
            self.cli(*pp, "scenario", "claim", ar2_id, step_id)
            self.cli(*pp, "scenario", "report", ar2_id, step_id, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": []}}))
        self.cli(*pp, "scenario", "claim", ar2_id, "architecture_critic")
        self.cli(*pp, "scenario", "report", ar2_id, "architecture_critic", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Clean", "data": {"findings": [], "disproved": []}}))
        # Also verify C-04: skipping `roadmap_gate` cleanly skips downstream steps without blocking!
        skip_res = self.cli(*pp, "scenario", "skip", ar2_id, "roadmap_gate", "--reason", "Clean module")
        self.assertEqual(skip_res["run_status"], "done")

        revhub = self.cli("scenario", "review-hub", "--project", "svc")
        self.assertEqual(revhub["runs_analyzed"], 2)
        self.assertEqual(len(revhub["findings"]), 1)
        self.assertFalse(revhub["findings"][0]["likely_fixed"])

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
        err_mut = self.cli("scenario", "category", "add", "new-cat", "--title", "New", ok=False)
        self.assertEqual(err_mut["code"], "invalid_stored")
        with closing(memory.connect(self.db)) as conn:
            raw_still = conn.execute("SELECT value FROM metadata WHERE key = ?", (scenarios.CATEGORIES_KEY,)).fetchone()[0]
        self.assertEqual(raw_still, '{"future_version": 2}')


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
            for surf in ('/#map', '/#encyclopedia', '/#tools', '/tracker', '/board', '/#scenarios', '/#rules', '/#agents', '/#settings'):
                self.assertIn(f'href="{surf}"', ob_html)
            self.assertIn('Punisher', ob_html)
            self.assertIn('Санитайзер', ob_html)
            for banned in ('мини-сайт', 'mini-site', 'инфограф', 'infograph', 'карател'):
                self.assertNotIn(banned, ob_html.lower())

            client.request("GET", "/assets/onboarding.js", headers={"Host": f"127.0.0.1:{self.port}"})
            js_resp = client.getresponse()
            ob_js = js_resp.read().decode("utf-8")
            self.assertEqual(js_resp.status, 200)
            for banned in ('мини-сайт', 'mini-site', 'инфограф', 'infograph', 'карател'):
                self.assertNotIn(banned, ob_js.lower())
            for tpl_id in (
                'onboarding', 'project-onboarding', 'feature-development', 'spec-feature',
                'pr-ready', 'release-notes', 'architecture-review', 'deep-review', 'review',
                'bug-hunt', 'pre-commit-review', 'engineering-research', 'incident-triage',
                'baseline-check', 'knowledge-validation', 'knowledge-curation',
                'workspace-hygiene', 'block-context-preflight', 'block-human-signoff',
            ):
                self.assertIn(f"'{tpl_id}':", ob_js)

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

// 1. Complete SCN_BUILTIN_RU coverage across all 19 built-ins & every step
assert.equal(BUILTINS.length, 19);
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
        res = subprocess.run([node, "-e", script], text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

        # 4. Full VM DOM verification: shelves, C-01 blocks isolation, U-02 mapStore safety, bilingual search, clone localization, for_task filtering
        vm_script = r"""
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function makeEl(tag = 'div') {
  return {
    tagName: String(tag).toUpperCase(),
    className: '',
    textContent: '',
    hidden: false,
    open: false,
    children: [],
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
        if (typeof it === 'string') this.children.push({tagName: '#text', textContent: it, children: [], className: ''});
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
  createTextNode: txt => ({tagName: '#text', textContent: String(txt), children: [], className: ''}),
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
assert.equal(subtabs.find(b => b.textContent.startsWith('Сценарии (')).textContent, 'Сценарии (2 + 17)');
assert.equal(subtabs.find(b => b.textContent.startsWith('Кубики (')).textContent, 'Кубики (3)');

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
assert.ok(walk(elements.get('rule-dialog')).some(n => String(n.textContent).includes('Punisher, Санитайзер и ваш первый практический шаг')));

// Collapsible Richi system shelf is <details> open by default with 3 cards
const sysShelf = allNodes.find(n => String(n.className || '').includes('scn-system-shelf'));
assert.equal(sysShelf.tagName, 'DETAILS');
assert.equal(sysShelf.open, true);
assert.equal(walk(sysShelf).filter(n => n.tagName === 'ARTICLE').length, 3);

// C-01 / P-12 [P0]: Selecting category 'review' on Scenarios must NOT hide blocks on 'Кубики'!
vm.runInContext(`
  scenariosState.category = 'review';
  scenariosState.subtab = 'blocks';
  renderScenarios();
`, ctx);
const blockArticles = walk(elements.get('scenarios-content')).filter(n => n.tagName === 'ARTICLE');
assert.equal(blockArticles.length, 3, 'All 3 blocks must remain visible when category filter is active');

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
  scenariosState.query = 'архитектурное границ';
  renderScenarios();
`, ctx);
const searchHits = walk(elements.get('scenarios-content')).filter(n => n.tagName === 'ARTICLE');
assert.ok(searchHits.some(c => walk(c).some(n => n.textContent === 'architecture-review')));
vm.runInContext(`
  scenariosState.query = '';
  const archTpl = MOCK_BUILTINS.find(b => b.id === 'architecture-review');
  openScenarioEditor({copyFrom: archTpl});
`, ctx);
assert.ok(vm.runInContext(`scenariosState.editing.draft.title`, ctx).includes('Архитектурное ревью'));
assert.equal(vm.runInContext(`scenariosState.editing.draft.inputs.target.title`, ctx), 'Подсистема, путь или ветка');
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
        res_vm = subprocess.run([node, "-e", vm_script], cwd=str(REPO_ROOT), text=True, capture_output=True)
        self.assertEqual(res_vm.returncode, 0, f"stdout={res_vm.stdout}\nstderr={res_vm.stderr}")


if __name__ == "__main__":
    unittest.main()
