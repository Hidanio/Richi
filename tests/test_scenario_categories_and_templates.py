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
        subprocess.run(["git", "add", "."], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(self.repo), check=True)

        self.cli("init", chat=None)
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Service")

    def cli(self, *args, stdin_text=None, chat="antigravity:scn-cat-chat", ok=True):
        argv = ["--compact-json", "--db", str(self.db)]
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

    def test_all_18_builtin_templates_categories_and_execution_contracts(self):
        templates = scenarios.builtin_templates()
        expected_categories = {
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
        for tid, expected_cat in expected_categories.items():
            defn = templates[tid]["definition"]
            self.assertEqual(scenario_format.normalize(defn), defn, tid)
            self.assertEqual(defn.get("category"), expected_cat, tid)

        # System scenarios + project-onboarding + engineering-research run workspace-wide without --project!
        for workspace_ready_id, extra_inputs in (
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

        # Full end-to-end execution of architecture-review through grounded critic -> gate -> verified memory.record
        pp = ("--project-path", str(self.repo))
        ar = self.cli(*pp, "scenario", "run", "architecture-review", "--input", "scope_target=src/service.py")
        ar_id = ar["run_id"]
        # context (memory.brief) auto-completed; structural_audit and runtime_risk_audit are ready in parallel!
        self.cli(*pp, "scenario", "claim", ar_id, "structural_audit")
        self.cli(*pp, "scenario", "claim", ar_id, "runtime_risk_audit")
        finding = {
            "file": "src/service.py",
            "line": 3,
            "severity": "P1",
            "title": "Unchecked dictionary lookup on boundary input",
            "evidence": "Line 3 accesses req['user'] directly without validating request schema.",
        }
        self.cli(
            *pp, "scenario", "report", ar_id, "structural_audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "1 boundary issue", "data": {"findings": [finding]}}),
        )
        self.cli(
            *pp, "scenario", "report", ar_id, "runtime_risk_audit", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "No extra runtime issues", "data": {"findings": []}}),
        )
        self.cli(*pp, "scenario", "claim", ar_id, "architecture_critic")
        self.cli(
            *pp, "scenario", "report", ar_id, "architecture_critic", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Confirmed 1 boundary contract risk in src/service.py",
                "data": {"findings": [finding], "disproved": []},
            }),
        )
        ans = self.cli(*pp, "scenario", "answer", ar_id, "roadmap_gate", "adopt_roadmap", "--comment", "Validate schema at boundary")
        self.assertEqual(ans["status"], "answered")
        self.assertEqual(ans["run_status"], "done")
        st_ar = self.cli("scenario", "status", ar_id)

        # Verify Review Hub sees architecture-review's grounded finding AND memory.record saved a confirmed investigation!
        revhub = self.cli("scenario", "review-hub", "--project", "svc")
        self.assertEqual(revhub["runs_analyzed"], 1)
        self.assertEqual(len(revhub["findings"]), 1)
        rec_step = next(s for s in st_ar["steps"] if s["id"] == "record_review")
        self.assertEqual(rec_step["status"], "done")
        entry_id = f"investigation:scenario-{ar_id}-record_review"
        saved_entry = self.cli("entry", "get", entry_id)
        self.assertEqual(saved_entry["knowledge_state"], "confirmed")
        self.assertIsNotNone(saved_entry["verified_at"])

    def test_category_format_digest_cli_crud_and_filtering(self):
        # Format validation: valid vs invalid category IDs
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

        for bad_cat in ("", "ML-Ops", "1bad", "bad space", "a" * 49):
            with self.assertRaises(scenario_format.FormatError):
                scenario_format.normalize(dict(base_def, category=bad_cat))

        # Category CLI CRUD + reserved built-in protection
        cat_list0 = self.cli("scenario", "category", "list")
        self.assertEqual(
            [c["id"] for c in cat_list0["builtin_categories"]],
            ["onboarding", "development", "review", "research", "system"],
        )
        self.assertEqual(cat_list0["custom_categories"], [])

        for reserved in ("system", "review", "onboarding", "all", "uncategorized"):
            err = self.cli("scenario", "category", "add", reserved, "--title", "Shadow", ok=False)
            self.assertIn(err["code"], ("invalid_request", "usage_error"))
        self.assertEqual(self.cli("scenario", "category", "remove", "system", ok=False)["code"], "invalid_request")

        added = self.cli("scenario", "category", "add", "ml-ops", "--title", "ML Ops", "--description", "Model pipelines")
        self.assertEqual(added["status"], "created")
        self.assertEqual(self.cli("scenario", "category", "add", "ml-ops", "--title", "Dup", ok=False)["code"], "conflict")

        unchanged = self.cli("scenario", "category", "update", "ml-ops", "--title", "ML Ops")
        self.assertEqual(unchanged["status"], "unchanged")
        updated = self.cli("scenario", "category", "update", "ml-ops", "--title", "ML Platform")
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(updated["category"]["description"], "Model pipelines")

        # Save scenario in ml-ops + one uncategorized scenario shadowing `review`
        created_scn = self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "global", "definition": with_cat}),
        )["scenario"]
        orig_sha = created_scn["sha256"]

        shadow_review = dict(base_def, id="review", title="Custom Uncategorized Review")
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "global", "definition": shadow_review}),
        )

        # Filtering by --category (and preserving shadowed=True even when shadow has another category!)
        ml_only = self.cli("scenario", "list", "--category", "ml-ops")
        self.assertEqual([s["id"] for s in ml_only["scenarios"]], ["custom-ml-check"])
        self.assertEqual(ml_only["builtin_templates"], [])

        rev_list = self.cli("scenario", "list", "--category", "review")
        self.assertEqual(rev_list["scenarios"], [])
        builtin_review = next(t for t in rev_list["builtin_templates"] if t["id"] == "review")
        self.assertTrue(builtin_review["shadowed"])

        uncat_list = self.cli("scenario", "list", "--category", "uncategorized")
        self.assertEqual([s["id"] for s in uncat_list["scenarios"]], ["review"])
        self.assertEqual(
            [t["id"] for t in uncat_list["builtin_templates"]],
            ["block-context-preflight", "block-human-signoff"],
        )

        sys_tpls = self.cli("scenario", "templates", "--category", "system")
        self.assertEqual(
            [t["id"] for t in sys_tpls["templates"]],
            ["knowledge-curation", "knowledge-validation", "workspace-hygiene"],
        )

        # Export & import --inspect surfaces category in security_summary
        out_path = self.root / "exported-ml.json"
        self.cli("scenario", "export", "custom-ml-check", "--out", str(out_path))
        insp = self.cli("scenario", "import", str(out_path), "--global", "--inspect")
        self.assertEqual(insp["security_summary"].get("category"), "ml-ops")

        # Removing custom category reports referenced_scenarios=1 and NEVER alters stored scenario sha256 or version!
        removed = self.cli("scenario", "category", "remove", "ml-ops")
        self.assertEqual(removed["status"], "removed")
        self.assertEqual(removed["referenced_scenarios"], 1)
        shown = self.cli("scenario", "show", "custom-ml-check")
        self.assertEqual(shown["sha256"], orig_sha)
        self.assertEqual(shown["version"], 1)
        self.assertEqual(shown["definition"]["category"], "ml-ops")


class ScenarioCategoriesMapHTTPAndUITests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="richi-scn-cats-http-")
        self.addCleanup(root.cleanup)
        self.database = Path(root.name).resolve() / "store.db"
        with closing(memory.connect(self.database, create=True)) as conn:
            memory.initialize(conn, self.database)
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "alpha", "name": "Alpha"})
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

    def test_map_http_category_crud_and_snapshot(self):
        st0, snap0 = self.fetch("GET", "/api/scenarios", key=self.key)
        self.assertEqual(st0, 200)
        self.assertEqual(snap0["custom_categories"], [])
        self.assertEqual(
            [c["id"] for c in snap0["platform"]["builtin_categories"]],
            ["onboarding", "development", "review", "research", "system"],
        )

        # Without edit key -> 403
        st_ro, _ = self.fetch("POST", "/api/scenarios", {"action": "save_category", "id": "sec-ops", "title": "SecOps"})
        self.assertEqual(st_ro, 403)

        # Create, update, reject reserved ID, remove
        st_add, added = self.fetch(
            "POST", "/api/scenarios",
            {"action": "save_category", "id": "sec-ops", "title": "SecOps", "description": "Security audits", "mode": "add"},
            key=self.key,
        )
        self.assertEqual(st_add, 200)
        self.assertEqual(added["status"], "created")

        st_res, err_res = self.fetch(
            "POST", "/api/scenarios",
            {"action": "save_category", "id": "system", "title": "Override", "mode": "add"},
            key=self.key,
        )
        self.assertEqual(st_res, 400)
        self.assertEqual(err_res["code"], "invalid_request")

        st_upd, upd = self.fetch(
            "POST", "/api/scenarios",
            {"action": "save_category", "id": "sec-ops", "title": "Security & Compliance", "mode": "update"},
            key=self.key,
        )
        self.assertEqual(st_upd, 200)
        self.assertEqual(upd["category"]["title"], "Security & Compliance")

        st1, snap1 = self.fetch("GET", "/api/scenarios", key=self.key)
        self.assertEqual(st1, 200)
        self.assertEqual([c["id"] for c in snap1["custom_categories"]], ["sec-ops"])

        st_rm, rm = self.fetch("POST", "/api/scenarios", {"action": "remove_category", "id": "sec-ops"}, key=self.key)
        self.assertEqual(st_rm, 200)
        self.assertEqual(rm["status"], "removed")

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

// 1. Draft category normalization & validation
const norm = scenarioNormalizeDraft({
  id: 'my-flow', title: 'My Flow', category: '  ML-Ops ',
  steps: [{id: 's1', type: 'instruction', title: 'Run', params: {text: 'go'}}]
});
assert.equal(norm.category, 'ml-ops');
assert.equal(scenarioValidateDraft(norm), '');
assert.match(scenarioValidateDraft(Object.assign({}, norm, {category: '123-bad'})), /ID категории/);
const lintBad = scenarioLintDraft({id: 'my-flow', title: 'My Flow', category: 'Bad Space', steps: norm.steps});
assert.equal(lintBad.ok, false);

// 2. CLI command generation for custom categories
assert.equal(
  scenarioCategoryCommand('add', 'ml-ops', 'ML Ops', 'Pipelines', ['--workspace', 'richi']),
  "richi --workspace richi scenario category add ml-ops --title 'ML Ops' --description Pipelines"
);
assert.equal(
  scenarioCategoryCommand('remove', 'ml-ops', '', '', ['--workspace', 'richi']),
  "richi --workspace richi scenario category remove ml-ops"
);

// 3. scenarioResolveCategories merges built-in + custom + inferred JSON slugs
const resolved = scenarioResolveCategories(
  [{id: 'ml-ops', title: 'ML Ops', description: 'Saved custom'}],
  [...BUILTINS, {id: 'imported-1', scope: 'global', definition: {id: 'imported-1', title: 'Imp', category: 'data-eng', steps: []}}]
);
assert.deepEqual(resolved.engineering.map(c => c.id), ['onboarding', 'development', 'review', 'research']);
assert.equal(resolved.system.id, 'system');
assert.deepEqual(resolved.custom.map(c => [c.id, c.inferred]), [['ml-ops', false], ['data-eng', true]]);
"""
        )
        res = subprocess.run([node, "-e", script], text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

        # 4. Full VM DOM verification of anti-clutter shelves, block exclusion, system tray, and lazy card peek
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
      toggle() {},
      add(...cls) { this.className = (this.className + ' ' + cls.join(' ')).trim(); },
      remove() {},
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
}
const elements = new Map();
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
  Option: class { constructor(text, val) { this.textContent = text; this.value = val; this.children = []; } },
  ResizeObserver: class { observe() {} },
  history: {state: null},
  location: new URL('http://127.0.0.1/'),
  setTimeout() {}, clearTimeout() {}, queueMicrotask,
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
    id: 'my-block', scope: 'global', version: 1,
    definition: {
      id: 'my-block', title: 'Reusable Block', tags: ['block'],
      steps: [{id: 'b1', type: 'instruction', title: 'Prep', needs: [], params: {text: 'prep'}}]
    }
  }
];
ctx.MOCK_CUSTOM_CATS = [{id: 'ml-ops', title: 'ML Ops', description: 'Custom ML category'}];

vm.runInContext(`
  state.mode = 'scenarios';
  scenariosState.subtab = 'definitions';
  scenariosState.data = {
    scenarios: MOCK_STORED,
    builtin_templates: MOCK_BUILTINS,
    custom_categories: MOCK_CUSTOM_CATS,
    runs: [],
    log: [],
    platform: {domain_views: [{id: 'review', available: true}]}
  };
  renderScenarios();
`, ctx);

function walk(node) {
  if (!node) return [];
  return [node, ...(node.children || []).flatMap(walk)];
}
const root = elements.get('scenarios-content');
const allNodes = walk(root);

// Subtab count excludes blocks: 1 non-block stored + 16 non-block built-in templates, and 3 total blocks (1 stored + 2 built-in)
const subtabs = allNodes.filter(n => String(n.className || '').includes('scn-subtab'));
const defTab = subtabs.find(b => b.textContent.startsWith('Сценарии ('));
const blkTab = subtabs.find(b => b.textContent.startsWith('Кубики ('));
assert.equal(defTab.textContent, 'Сценарии (1 + 16)');
assert.equal(blkTab.textContent, 'Кубики (3)');

// Shelves: 4 engineering shelves (onboarding, development, review, research) + 1 dedicated .scn-system-shelf with 3 Richi system templates
const shelves = allNodes.filter(n => n.className === 'scn-cat-shelf');
assert.equal(shelves.length, 4);
const sysShelf = allNodes.find(n => String(n.className || '').includes('scn-system-shelf'));
assert.ok(sysShelf, 'dedicated Richi system maintenance shelf must render');
const sysCards = walk(sysShelf).filter(n => n.tagName === 'ARTICLE');
assert.equal(sysCards.length, 3);

// Cards are compact by default (SVG preview is NOT rendered until .scn-card-peek is opened!)
const firstCard = sysCards[0];
const peekDetails = walk(firstCard).find(n => n.className === 'scn-card-peek');
assert.ok(peekDetails, 'progressive disclosure peek drawer exists');
assert.equal(walk(peekDetails).filter(n => n.tagName === 'SVG').length, 0, 'SVG lazy-loaded only on toggle');
peekDetails.open = true;
peekDetails.events.toggle();
assert.equal(walk(peekDetails).filter(n => n.tagName === 'SVG').length, 1, 'SVG renders when peek opens');

// Selecting custom category pill shows focus bar with Изменить & Удалить…
vm.runInContext(`scenariosState.category = 'ml-ops'; renderScenarios();`, ctx);
const focusNodes = walk(elements.get('scenarios-content'));
const focusBar = focusNodes.find(n => String(n.className || '').includes('scn-cat-focus-bar'));
assert.ok(focusBar, 'custom category focus bar rendered');
assert.ok(walk(focusBar).some(n => n.textContent === 'Изменить'));
assert.ok(walk(focusBar).some(n => n.textContent === 'Удалить…'));
"""
        res_vm = subprocess.run([node, "-e", vm_script], cwd=str(REPO_ROOT), text=True, capture_output=True)
        self.assertEqual(res_vm.returncode, 0, f"stdout={res_vm.stdout}\nstderr={res_vm.stderr}")


if __name__ == "__main__":
    unittest.main()
