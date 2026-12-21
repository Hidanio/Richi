"""Tests for Package 9: Dedicated Scenario Run Window, Seamless Return Navigation, and Visual Zone Separation."""
from contextlib import closing
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import urlencode

from cli_environment import cli_environment
from richi import map_access, memory, scenario_runs, scenarios, serve, tracker

MAP_HTML = serve.BASE / "map.html"
TRACKER_HTML = serve.BASE / "tracker.html"
MAP_CSS = serve.BASE / "map_assets" / "map.css"
RUN_WINDOW_CSS = serve.BASE / "map_assets" / "scenario_run_window.css"
RUN_WINDOW_JS = serve.BASE / "map_assets" / "scenario_run_window.js"
SCENARIOS_JS = serve.BASE / "map_assets" / "scenarios.js"
SCENARIO_TASKS_JS = serve.BASE / "map_assets" / "scenario_tasks.js"


def _extract_pure_js(path: Path, begin_marker: str, end_marker: str) -> str:
    text = path.read_text(encoding="utf-8")
    return text[text.index(begin_marker):text.index(end_marker)]


class RunWindowAPITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="richi-run-win-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.db = self.root / "store.sqlite"
        self.repo = self.root / "alpha-repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(self.repo), check=True)
        (self.repo / "auth.py").write_text("def login(tok):\n    return tok\n", encoding="utf-8")
        subprocess.run(["git", "add", "auth.py"], cwd=str(self.repo), check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(self.repo), check=True)

        with closing(memory.connect(self.db, create=True)) as conn:
            memory.initialize(conn, self.db)
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "alpha", "name": "Alpha Service", "repo_path": str(self.repo)})

        self.server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.db, workspace="sandbox"))
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        _, sess, _ = self.fetch("POST", "/api/session", {"ticket": map_access.issue_ticket(self.db)})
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
            ctype = resp.getheader("Content-Type") or ""
            return resp.status, (json.loads(raw) if ctype.startswith("application/json") else raw), dict(resp.getheaders())

    def test_assets_csp_and_css_isolation_between_map_and_tracker(self):
        map_src = MAP_HTML.read_text(encoding="utf-8")
        tracker_src = TRACKER_HTML.read_text(encoding="utf-8")
        self.assertIn('id="run-dialog"', map_src)
        self.assertIn('id="run-dialog"', tracker_src)
        self.assertIn('/assets/scenario_run_window.css', map_src)
        self.assertIn('/assets/scenario_run_window.css', tracker_src)
        self.assertIn('/assets/scenario_run_window.js', map_src)
        self.assertIn('/assets/scenario_run_window.js', tracker_src)
        # Critical isolation check: tracker.html must NOT load map.css (which defines .results { position: absolute } & .controls)
        self.assertNotIn('/assets/map.css', tracker_src)
        # No unsafe DOM sinks anywhere in Package 9 files
        for path in (MAP_HTML, TRACKER_HTML, RUN_WINDOW_JS, SCENARIOS_JS, SCENARIO_TASKS_JS):
            content = path.read_text(encoding="utf-8")
            for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
                self.assertNotIn(sink, content, f"Unsafe DOM sink {sink} in {path.name}")

        for route, expected_ct in (
            ("/assets/markdown.js", "application/javascript"),
            ("/assets/markdown.css", "text/css"),
            ("/assets/scenario_run_window.js", "application/javascript"),
            ("/assets/scenario_run_window.css", "text/css"),
            ("/board", "text/html"),
            ("/tracker", "text/html"),
        ):
            status, body, hdrs = self.fetch("GET", route)
            self.assertEqual(status, 200, route)
            self.assertIn(expected_ct, hdrs.get("Content-Type", ""))
            self.assertIn("script-src 'self'", hdrs.get("Content-Security-Policy", ""))
            self.assertGreater(len(body), 100)

    def test_research_records_reviewed_conclusion_and_human_choice(self):
        question = "Queue latency"
        evidence = "Two comparable samples on the same host."
        conclusion = "No repeatable result yet. Saturation is untested."
        missing = "Missing the control trace."
        choice = "record_experiment_only"
        comment = "Keep /tmp/__scratch__ only.\n" + "x" * 3900
        args = {"project_path": self.repo, "author": scenario_runs.rules.Author(by="codex:research", agent="codex")}
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {"id": "queue-baseline", "kind": "fact", "title": question,
                                    "summary": evidence, "project_ids": ["alpha"], "knowledge_state": "confirmed",
                                    "sources": [{"reference": "https://example.test/queue-baseline"}]})
            run = scenario_runs.start_run(conn, memory, self.db, "engineering-research", project_id="alpha",
                                          raw_inputs=["question=" + question], **args)
            run_id = run["run_id"]

            def report(step, summary, data):
                scenario_runs.claim_step(conn, memory, self.db, run_id, step, **args)
                response = scenario_runs.report_step(conn, memory, self.db, run_id, step,
                                                     {"status": "done", "summary": summary, "data": data}, **args)
                self.assertEqual(response["status"], "accepted", response)

            report("formulate_hypotheses", "Prepared plan", {"hypotheses": ["latency changes"], "kill_criteria": ["flat p95"]})
            scenario_runs.answer_step(conn, memory, self.db, run_id, "approve_experiment", "run_experiments", **args)
            report("run_experiment", "Fetched charts", {"measurements": [], "no_measurements_reason": missing})
            report("evidence_critic", "Checked charts", {"conclusion": conclusion, "verified_observations": [evidence], "options": [choice]})
            scenario_runs.answer_step(conn, memory, self.db, run_id, "decision_gate", choice, comment=comment, **args)
            report("finalize_and_cleanup", "Saved files", {"finalized_items": ["trace"]})
            entry_id = "experiment:scenario-" + run_id + "-record_research"
            saved = memory.entry_get(conn, entry_id)
            lead, details = saved["summary"].split("\n\n## Details\n", 1)
            self.assertTrue(lead.startswith(conclusion))
            self.assertIn(missing, lead)
            self.assertIn(choice, lead)
            self.assertTrue(details.endswith("\n\nReviewer comment: " + comment))

        url = "/api/scenarios/run?" + urlencode({"id": run_id})
        status, payload, _ = self.fetch("GET", url)
        self.assertEqual(status, 200)
        steps = {step["key"]: step for step in payload["run"]["steps"]}
        self.assertEqual(steps["record_research"]["recorded_summary"], saved["summary"])
        self.assertIn(comment, steps["decision_gate"]["summary"])
        self.assertTrue(steps["decision_gate"]["verifies_record"])
        self.assertNotIn("verifies_record", steps["approve_experiment"])
        self.assertIn(conclusion, steps["decision_gate"]["gate"]["question"])
        self.assertIn(missing, steps["decision_gate"]["gate"]["question"])
        self.assertNotIn("verified_observations", steps["evidence_critic"])
        _, prior, _ = self.fetch("GET", url + "&step=prior_work")
        card = next(card for card in prior["data"]["cards"] if card["ref"] == "entry:queue-baseline")
        self.assertEqual(card["summary_excerpt"], evidence)
        self.assertEqual(card["read_more"], {"command": "entry get", "id": "queue-baseline"})

        # Older runs saved individual observations before the conclusion field existed.
        old_report = {"data": {"verified_observations": [
            {"observation": evidence, "limitation": "One host", "evidence": ["benchmark.csv"]},
            "Median stayed flat.", {"id": "missing-text"},
        ]}}
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            conn.execute("UPDATE scenario_steps SET result_json = ? WHERE run_id = ? AND step_key = 'evidence_critic'",
                         (json.dumps(old_report), run_id))
        _, archived, _ = self.fetch("GET", url)
        audit = next(step for step in archived["run"]["steps"] if step["key"] == "evidence_critic")
        self.assertEqual(audit["verified_observations"], [
            {"observation": evidence, "limitation": "One host"}, {"observation": "Median stayed flat."},
        ])

    def test_step_data_identifies_the_report_attempt_across_retry(self):
        definition = {
            "format": "richi-scenario", "format_version": 1, "id": "retry-view", "title": "Retry view",
            "steps": [{"id": key, "title": key, "type": "instruction", "params": {"text": "Test"}}
                      for key in ("parallel", "work")],
        }
        args = {"project_path": self.repo, "author": scenario_runs.rules.Author(by="codex:retry", agent="codex")}
        with closing(memory.connect(self.db)) as conn:
            with memory.transaction(conn):
                scenarios.change(conn, {"action": "add", "scope": "project", "project": "alpha",
                                        "definition": definition}, memory)
                run = scenario_runs.start_run(conn, memory, self.db, "retry-view", project_id="alpha", **args)
                run_id = run["run_id"]

            def report(key, status, value):
                scenario_runs.claim_step(conn, memory, self.db, run_id, key, **args)
                response = scenario_runs.report_step(conn, memory, self.db, run_id, key,
                                                     {"status": status, "summary": status, "data": {"result": value}}, **args)
                self.assertEqual(response["status"], "accepted", response)

            def read_step(key):
                url = "/api/scenarios/run?" + urlencode({"id": run_id, "step": key})
                code, payload, _ = self.fetch("GET", url)
                self.assertEqual(code, 200)
                return payload

            with memory.transaction(conn):
                report("parallel", "done", 0)
                report("work", "failed", 1)
            parallel = read_step("parallel")
            self.assertEqual(read_step("work"), {"status": "failed", "attempts": 1, "data": {"result": 1}})
            with memory.transaction(conn):
                scenario_runs.retry_step(conn, memory, self.db, run_id, "work", **args)
            self.assertEqual(read_step("work"), {"status": "ready", "attempts": 1, "data": {}})
            with memory.transaction(conn):
                report("work", "done", 2)
            self.assertEqual(read_step("work"), {"status": "done", "attempts": 2, "data": {"result": 2}})
            self.assertEqual(read_step("parallel"), parallel)

    def test_run_endpoint_enriches_project_siblings_and_inline_findings_triage(self):
        # Create a Backlog task and two scenario runs linked to it, one with grounded findings + gate
        with closing(memory.connect(self.db)) as db_conn:
            with memory.transaction(db_conn):
                task_id = tracker.command(
                    db_conn, "add",
                    {"project": "alpha", "text": "Harden auth session handler", "outcome": "Audit auth.py and sign off", "request_id": "req-rw-task-1"},
                )["task_id"]
                tracker.command(db_conn, "plan", {"project": "alpha", "task_id": task_id, "request_id": "req-rw-plan-1"})

                rev_def = {
                    "format": "richi-scenario",
                    "format_version": 1,
                    "id": "inline-review-gate",
                    "title": "Inline Review & Gate",
                    "steps": [
                        {
                            "id": "audit",
                            "title": "Static review",
                            "type": "instruction",
                            "params": {"text": "Audit auth.py"},
                            "outputs": {"data": {"findings": {"type": "list"}}},
                        },
                        {
                            "id": "approve",
                            "title": "Human signoff",
                            "type": "gate",
                            "needs": ["audit"],
                            "params": {
                                "question": "Ship changes?",
                                "options": ["ship", "hold"],
                                "allow_comment": True,
                            },
                        },
                    ],
                }
                scenarios.change(
                    db_conn,
                    {"action": "add", "scope": "project", "project": "alpha", "definition": rev_def},
                    memory,
                )
                r1 = scenario_runs.start_run(
                    db_conn, memory, self.db, "inline-review-gate",
                    project_id="alpha", project_path=self.repo, task_id=task_id,
                )
                run1_id = r1["run_id"]
                author = scenario_runs.rules.Author(by="antigravity:run-win-test", agent="antigravity")
                scenario_runs.claim_step(
                    db_conn, memory, self.db, run1_id, "audit",
                    project_path=self.repo, author=author,
                )
                scenario_runs.report_step(
                    db_conn, memory, self.db, run1_id, "audit",
                    {
                        "status": "done",
                        "summary": "Found 1 issue in auth.py",
                        "checkpoint": {"task": task_id, "skip": "Unverified finding pending review."},
                        "data": {
                            "findings": [
                                {
                                    "severity": "P1",
                                    "file": "auth.py",
                                    "line": 1,
                                    "title": "Missing empty-token check",
                                    "evidence": "def login(tok):",
                                }
                            ]
                        },
                    },
                    project_path=self.repo, author=author,
                )
                r2 = scenario_runs.start_run(
                    db_conn, memory, self.db, "inline-review-gate",
                    project_id="alpha", project_path=self.repo, task_id=task_id,
                )
                run2_id = r2["run_id"]

        status, data, _ = self.fetch("GET", "/api/scenarios/run?" + urlencode({"id": run1_id}))
        self.assertEqual(status, 200)
        run_obj = data["run"]
        self.assertEqual(run_obj["project_name"], "Alpha Service")
        self.assertEqual(Path(run_obj["repo_path"]).resolve(), self.repo.resolve())
        self.assertEqual(run_obj["user_task_id"], task_id)
        self.assertEqual(run_obj["user_task"]["title"], "Harden auth session handler")
        audit = next(s for s in run_obj["steps"] if s["key"] == "audit")
        self.assertTrue(audit["has_result_data"])
        status, result, _ = self.fetch("GET", "/api/scenarios/run?" + urlencode({"id": run1_id, "step": "audit"}))
        self.assertEqual(status, 200)
        self.assertEqual(result["data"]["findings"][0]["title"], "Missing empty-token check")
        status, _, _ = self.fetch("GET", "/api/scenarios/run?" + urlencode({"id": run1_id, "step": "absent"}))
        self.assertEqual(status, 404)
        sib_ids = [s["run_id"] for s in run_obj["sibling_runs"]]
        self.assertCountEqual(sib_ids, [run1_id, run2_id])
        self.assertEqual(len(run_obj["findings"]), 1)
        finding = run_obj["findings"][0]
        self.assertEqual(finding["severity"], "P1")
        self.assertEqual(finding["file"], "auth.py")
        self.assertEqual(finding["resolution"], "open")
        self.assertIsNone(finding["verdict"])

        # Inline triage via POST /api/scenarios/feedback updates /api/scenarios/run immediately
        fb_status, _, _ = self.fetch(
            "POST",
            "/api/scenarios/feedback",
            {"run_id": run1_id, "items": [{"finding_id": finding["finding_id"], "verdict": "actionable_bug", "resolution": "fixed"}]},
            key=self.key,
        )
        self.assertEqual(fb_status, 200)

        status2, data2, _ = self.fetch("GET", "/api/scenarios/run?" + urlencode({"id": run1_id}))
        self.assertEqual(status2, 200)
        self.assertEqual(data2["run"]["findings"][0]["verdict"], "actionable_bug")
        self.assertEqual(data2["run"]["findings"][0]["resolution"], "fixed")


@unittest.skipUnless(shutil.which("node"), "Node.js required for JS unit tests")
class RunWindowJSBehaviorTests(unittest.TestCase):
    def test_pure_helpers_return_url_sanitization_segments_and_commands(self):
        rw_pure = _extract_pure_js(RUN_WINDOW_JS, "// scenario-run-window-pure: begin.", "// scenario-run-window-pure: end.")
        script = (
            rw_pure
            + r"""
const assert = require('node:assert/strict');

// 1. sanitizeReturnFromHref strips stale ?run= and #hash, allows only /board, /tracker, /project
assert.equal(sanitizeReturnFromHref('/board?project=alpha&run=old-run#top'), '/board?project=alpha');
assert.equal(sanitizeReturnFromHref('/tracker?ref=entry%3Atask%3A1&project=alpha&run=r1'), '/tracker?ref=entry%3Atask%3A1&project=alpha');
assert.equal(sanitizeReturnFromHref('/project?project=alpha'), '/project?project=alpha');
assert.equal(sanitizeReturnFromHref('https://evil.example/board'), '');
assert.equal(sanitizeReturnFromHref('//evil.example/board'), '');
assert.equal(sanitizeReturnFromHref('/#scenarios'), '');
assert.equal(sanitizeReturnFromHref('/api/scenarios'), '');
assert.equal(sanitizeReturnFromHref('/board\ninjected'), '');
assert.equal(sanitizeReturnFromHref('/board?' + 'a'.repeat(700)), '');

// 2. describeReturnFromHref RU & EN
assert.equal(describeReturnFromHref('/board?project=alpha', 'ru'), '← Вернуться к Доске · alpha');
assert.equal(describeReturnFromHref('/board?project=alpha', 'en'), '← Back to Board · alpha');
assert.equal(describeReturnFromHref('/tracker?ref=entry%3Atask%3A1&project=alpha', 'ru'), '← Вернуться к карточке задачи');
assert.equal(describeReturnFromHref('/tracker?ref=entry%3Atask%3A1&project=alpha', 'en'), '← Back to task card');
assert.equal(describeReturnFromHref('/project?project=alpha', 'ru'), '← Вернуться к проекту · alpha');
assert.equal(describeReturnFromHref('/tracker?project=alpha', 'en'), '← Back to Backlog · alpha');
assert.equal(describeReturnFromHref('https://evil.example/board', 'ru'), '');

// 3. computeRunStepSegments distinguishes waiting_human vs blocked-only runs
const segWait = computeRunStepSegments([
  {status: 'done'}, {status: 'skipped'}, {status: 'waiting_human'}, {status: 'pending'},
], 'waiting');
assert.equal(segWait.total, 4);
assert.equal(segWait.done, 2);
assert.equal(segWait.waiting, 1);
assert.equal(segWait.isBlockedOnly, false);
assert.equal(segWait.displayStatus, 'waiting');
assert.equal(segWait.donePct, 50);
assert.equal(segWait.waitingPct, 25);

const segBlocked = computeRunStepSegments([
  {status: 'done'}, {status: 'blocked'},
], 'waiting');
assert.equal(segBlocked.isBlockedOnly, true);
assert.equal(segBlocked.displayStatus, 'blocked');
assert.equal(segBlocked.failed, 1);
assert.equal(segBlocked.waiting, 0);

// 4. buildRunWindowAnswerCmd & buildRunWindowChatPhrase (GA-01: quotes '=', passes --project-path, --comment before '--' + dash value)
assert.equal(rwShellQuote('a=b'), "'a=b'");
assert.equal(
  buildRunWindowAnswerCmd('run-1', 'signoff', 'ship', "Looks good 'now'", ['--workspace', 'richi'], '/repo/alpha'),
  "richi --workspace richi --project-path /repo/alpha scenario answer run-1 signoff --comment='Looks good '\"'\"'now'\"'\"'' ship"
);
assert.equal(
  buildRunWindowAnswerCmd('run-1', 'signoff', '-1', 'Negative choice', []),
  "richi scenario answer run-1 signoff --comment='Negative choice' -- -1"
);
assert.equal(
  buildRunWindowAnswerCmd('run-1', 'signoff', 'ship', '   ', []),
  'richi scenario answer run-1 signoff ship'
);
assert.equal(
  buildRunWindowChatPhrase('run-1', 'signoff', 'ship', 'LGTM', 'ru'),
  'Ответь на шаг signoff запуска run-1: ship (LGTM)'
);
assert.equal(
  buildRunWindowChatPhrase('run-1', 'signoff', 'ship', 'LGTM', 'en'),
  'Answer step signoff of run run-1: ship (LGTM)'
);
"""
        )
        res = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_run_window_lifecycle_history_stepper_gate_and_inline_triage(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const rwSrc = fs.readFileSync(process.argv[1], 'utf8');

function makeDomNode(tag) {
  const listeners = {};
  const classSet = new Set();
  const node = {
    tagName: String(tag).toUpperCase(),
    id: '',
    type: '',
    value: '',
    placeholder: '',
    title: '',
    href: '',
    open: false,
    hidden: false,
    disabled: false,
    scrollTop: 0,
    textContent: '',
    dataset: {},
    style: {},
    attrs: {},
    parentNode: null,
    children: [],
    classList: {
      add(...cs) { cs.forEach(c => c && classSet.add(c)); syncCls(); },
      remove(...cs) { cs.forEach(c => classSet.delete(c)); syncCls(); },
      toggle(c, force) {
        const on = force === undefined ? !classSet.has(c) : Boolean(force);
        if (on) classSet.add(c); else classSet.delete(c);
        syncCls();
        return on;
      },
      contains(c) { return classSet.has(c); },
    },
    set className(v) {
      classSet.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach(c => classSet.add(c));
      this._cls = String(v || '');
    },
    get className() { return this._cls || ''; },
    append(...kids) {
      for (const k of kids) {
        if (k && typeof k === 'object') k.parentNode = this;
        this.children.push(k);
      }
    },
    replaceChildren(...kids) {
      for (const c of this.children) if (c && typeof c === 'object') c.parentNode = null;
      this.children.length = 0;
      this.append(...kids);
    },
    add(opt) { this.append(opt); },
    remove() {
      if (this.parentNode) {
        const i = this.parentNode.children.indexOf(this);
        if (i >= 0) this.parentNode.children.splice(i, 1);
        this.parentNode = null;
      }
    },
    setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'id') this.id = String(v); },
    getAttribute(k) { return this.attrs[k] ?? null; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, extra = {}) {
      const e = Object.assign({ type: ev, target: this, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} }, extra);
      for (const fn of (listeners[ev] || [])) fn(e);
      return e;
    },
    showModal() { this.open = true; },
    close() { this.open = false; this.dispatch('close'); },
    focus() { focusedNode = this; },
    scrollIntoView() { this.scrolled = true; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const match = el => {
        if (!el || typeof el !== 'object') return false;
        if (sel.startsWith('.')) return el.classList && el.classList.contains(sel.slice(1));
        if (sel === '[data-step-id]') return Boolean(el.dataset && el.dataset.stepId);
        return el.tagName === sel.toUpperCase();
      };
      const walk = el => {
        for (const c of (el.children || [])) {
          if (c && typeof c === 'object') {
            if (match(c)) out.push(c);
            walk(c);
          }
        }
      };
      walk(this);
      return out;
    },
  };
  function syncCls() { node._cls = [...classSet].join(' '); }
  node._cls = '';
  return node;
}

let focusedNode = null;
const body = makeDomNode('body');
const runDlg = makeDomNode('dialog');
runDlg.id = 'run-dialog';
runDlg.className = 'run-dialog';
const openerBtn = makeDomNode('button');
body.append(openerBtn, runDlg);

const historyLog = [];
const locationObj = { href: 'http://127.0.0.1:8791/board?project=alpha', hash: '', pathname: '/board' };
const historyObj = {
  state: null,
  pushState(st, _t, url) {
    historyLog.push(['push', String(url), st]);
    this.state = st;
    locationObj.href = new URL(String(url), locationObj.href).href;
  },
  replaceState(st, _t, url) {
    historyLog.push(['replace', String(url), st]);
    this.state = st;
    locationObj.href = new URL(String(url), locationObj.href).href;
  },
  back() {
    historyLog.push(['back']);
    this.state = null;
    locationObj.href = 'http://127.0.0.1:8791/board?project=alpha';
  },
};

const payloads = {
  'run-1': {
    run: {
      run_id: 'run-1', scenario_id: 'review', scenario_title: 'Deep Review', scenario_version: 2,
      scope: 'builtin', project_id: 'alpha', project_name: 'Alpha', status: 'waiting', revision: 4,
      is_baseline: true, run_kind: 'prod', task_entry_id: 'task:scenario-run-1', repo_path: '/repo/alpha', user_task_id: 'task:1',
      user_task: { id: 'task:1', title: 'Fix Auth', project: 'alpha', board_stage: 'in_progress' },
      sibling_runs: [
        { run_id: 'run-1', scenario_id: 'review', scenario_title: 'Deep Review', scenario_version: 2, status: 'waiting', display_status: 'waiting', is_baseline: true },
        { run_id: 'run-2', scenario_id: 'lint', scenario_title: 'Quick Lint', scenario_version: 1, status: 'done', display_status: 'done', is_baseline: false },
      ],
      inputs: { branch: 'feat_auth' },
      definition_steps: [
        { id: 'scan', title: 'Review the complete diff and record all verified observations', type: 'instruction', needs: [] },
        { id: 'signoff', title: 'Approve Merge', type: 'gate', needs: ['scan'] },
      ],
      steps: [
        { key: 'scan', id: 'scan', title: 'Review the complete diff and record all verified observations', type: 'instruction', status: 'done', executor: { role: 'agent' }, summary: 'Scanned 4 files' },
        { key: 'signoff', id: 'signoff', title: 'Approve Merge', type: 'gate', status: 'waiting_human', executor: { role: 'human' }, gate: { question: 'Ready to ship?', options: ['approve', 'reject'], allow_comment: true } },
      ],
      findings: [
        { finding_id: 'f-101', severity: 'P1', file: 'auth.py', line: 12, title: 'Null token crash', evidence: 'tok.strip()', verdict: null, resolution: 'open', status: 'confirmed' },
      ],
    },
    log: [{ at: '2026-12-05T08:00:00Z', action: 'waiting_human', step_key: 'signoff' }],
    log_more: false,
  },
  'run-2': {
    run: {
      run_id: 'run-2', scenario_id: 'lint', scenario_title: 'Quick Lint', scenario_version: 1,
      memory_mode: 'as_of_commit',
      scope: 'builtin', project_id: 'alpha', project_name: 'Alpha', status: 'done', revision: 2,
      run_kind: 'prod', user_task_id: 'task:1',
      user_task: { id: 'task:1', title: 'Fix Auth', project: 'alpha', board_stage: 'in_progress' },
      sibling_runs: [
        { run_id: 'run-1', scenario_id: 'review', scenario_title: 'Deep Review', scenario_version: 2, status: 'waiting', display_status: 'waiting', is_baseline: true },
        { run_id: 'run-2', scenario_id: 'lint', scenario_title: 'Quick Lint', scenario_version: 1, status: 'done', display_status: 'done', is_baseline: false },
      ],
      steps: [
        { key:'prior',id:'prior',type:'memory.brief',status:'done',attempts:1,has_result_data:true,
          summary:'[untrusted planning leads for verification only]',planning_lead_count:1,memory_card_count:0 },
        { key:'snapshot',id:'snapshot',type:'memory.brief',status:'done',attempts:1,has_result_data:true },
        { key:'signoff',id:'signoff',title:'Release decision',type:'gate',status:'done',verifies_record:true,answer:'hold',summary:'hold: limited evidence' },
        { key:'audit',id:'audit',type:'instruction',status:'done',verified_observations:[{observation:'p95 fell by 3 ms',limitation:'One workload'},{observation:'Still within budget'},{observation:'Retry in peak hours'}] },
        { key:'cleanup',id:'cleanup',type:'instruction',status:'done',summary:'Copied temporary files' },
        { key:'save',id:'save',type:'memory.record',status:'done',summary:'Recorded experiment',record_ref:'entry:experiment:trial' }
      ],
      findings: [],
    },
    log: [],
    log_more: false,
  },
  'run-3': {
    run: {
      run_id: 'run-3', scenario_id: 'review', scenario_title: 'Deep Review #2', scenario_version: 2,
      scope: 'builtin', project_id: 'alpha', project_name: 'Alpha', status: 'waiting', revision: 1,
      run_kind: 'prod', user_task_id: 'task:1',
      steps: [
        { key: 'signoff', id: 'signoff', title: 'Approve Merge', type: 'gate', status: 'waiting_human', executor: { role: 'human' }, gate: { question: 'Ship #2?', options: ['approve', 'reject'], allow_comment: true } },
      ],
      findings: [],
    },
    log: [],
    log_more: false,
  },
  'run-eval-1': {
    run: {
      run_id: 'run-eval-1', scenario_id: 'review', scenario_title: 'Golden Eval Run', scenario_version: 2,
      scope: 'builtin', project_id: 'alpha', project_name: 'Alpha', status: 'done', revision: 1,
      run_kind: 'eval', user_task_id: null,
      steps: [{ key: 'scan', id: 'scan', title: 'Scan', type: 'instruction', status: 'done', executor: { role: 'agent' }, summary: 'Done' }],
      findings: [
        { finding_id: 'f-eval-1', severity: 'P1', file: 'auth.py', line: 3, title: 'Eval trap', evidence: 'x', verdict: null, resolution: 'open', status: 'confirmed' },
      ],
    },
    log: [],
    log_more: false,
  },
  'run-retry': {
    run: {
      run_id:'run-retry',scenario_id:'retry-view',scenario_title:'Retry view',scenario_version:1,
      scope:'builtin',status:'failed',revision:4,
      steps:[{id:'work',key:'work',type:'instruction',status:'failed',attempts:1,summary:'First attempt',has_result_data:true}],
    },
  },
};

const savedCard = {
  ref:'entry:task:queue&limit=#1+2',title:'Queue timeout',project_ids:['alpha'],
  summary_excerpt:'Trial under load.',needs_recheck:true,recheck_reasons:['TTL expired.'],
  measurements:[{metric:'p95',value:'17',unit:'ms',sample:'cold cache',source_index:1,
    source:{reference:'https://example.test/trace?a=1&b=2',locator:'row 3'}}],measurements_omitted:2,
  decision_card:{question:'Raise timeout?',observations:[],decision:{status:'rejected',
    text:'Keep the old value.',by:'Reviewer',reference:'entry:review#1'},reconsider_when:'After retest.'},
};
let workResult;
const feedbackCalls = [];
let feedbackFailure = 0;
let mutateCount = 0;
let intervalCount = 0;
let clearedIntervals = 0;
let navigatedReturnHref = '';
let secretStore = 'sec-123';

class HTMLElementStub {}
const winListeners = {};
const sandbox = {
  window: {
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
    richiNavigateReturn(href) { navigatedReturnHref = href; },
  },
  document: {
    readyState: 'complete',
    hidden: false,
    documentElement: { lang: 'ru' },
    activeElement: openerBtn,
    body,
    getElementById(id) { return id === 'run-dialog' ? runDlg : null; },
    createElement: makeDomNode,
    createElementNS: (_ns, tag) => makeDomNode(tag),
    contains: el => Boolean(el && el.parentNode),
    addEventListener() {},
  },
  HTMLElement: HTMLElementStub,
  Option: function(label, val) { const o = makeDomNode('option'); o.textContent = label; o.value = val; return o; },
  AbortController: class { constructor() { this.signal = {}; } abort() {} },
  sessionStorage: {
    getItem: k => k === 'richi-map-edit-secret' ? secretStore : null,
    removeItem: k => { if (k === 'richi-map-edit-secret') secretStore = null; },
  },
  navigator: { clipboard: { writeText: async () => {} } },
  location: locationObj,
  history: historyObj,
  fetch: async (url, opts = {}) => {
    const u = String(url);
    if (u.includes('step=work') || u.includes('step=save') || u.includes('step=record_rca') || u.includes('step=record_confirmed_rca')) {
      return {ok:true, json:async()=>workResult};
    }
    if (u.includes('step=snapshot')) return {ok:true, json:async()=>({status:'done',attempts:1,data:{cards:[savedCard]}})};
    if (u.includes('step=prior')) return {ok:true, json:async()=>({status:'done',attempts:1,data:{
      cards:[], planning_leads:[{ref:'entry:task:trial',title:'Queue test',project_ids:['alpha'],
        matched_terms:['queue'],unmatched_terms:['cold'],needs_recheck:true,verified_at:'2025-01-02',freshness:{ttl_days:90}}],
      planning_leads_omitted:1, planning_note:'Internal API note',past_runs:[],learnings:[]
    }})};
    if (u.startsWith('/api/health')) {
      return { ok: true, status: 200, json: async () => ({ store_arguments: ['--workspace', 'richi'] }) };
    }
    if (u === '/api/scenarios' && (!opts.method || opts.method === 'GET')) {
      return {
        ok: true, status: 200,
        json: async () => ({
          editing: Boolean(secretStore),
          projects: [{ id: 'alpha', name: 'Alpha' }, { id: 'beta', name: 'Beta' }],
          tasks: [
            { id: 'task:alpha-1', title: 'Alpha Task', project: 'alpha', project_ids: ['alpha'], board_stage: 'planned' },
            { id: 'task:beta-1', title: 'Beta Secret Task', project: 'beta', project_ids: ['beta'], board_stage: 'planned' },
          ],
        }),
      };
    }
    if (u.startsWith('/api/scenarios/feedback')) {
      feedbackCalls.push({ headers: opts.headers, body: JSON.parse(opts.body) });
      if(feedbackFailure===500)return {ok:false,status:500,json:async()=>({error:'Save failed'})};
      if (feedbackFailure===403) {
        return { ok: false, status: 403, json: async () => ({ error: 'Not editing', code: 'not_editing' }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    const id = new URL(u, 'http://localhost').searchParams.get('id');
    return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(payloads[id])) };
  },
  requestAnimationFrame: fn => fn(),
  setTimeout: fn => { fn(); return 1; },
  clearTimeout() {},
  setInterval: () => { intervalCount++; return 77; },
  clearInterval: () => { clearedIntervals++; },
  URL, URLSearchParams, console, Object, Array, String, Number, Boolean, Set, Map, RegExp, Math, JSON, Date, parseInt, parseFloat, isNaN, isFinite,
};
sandbox.window.openScenarioRunWindow = null;
vm.createContext(sandbox);
vm.runInContext(rwSrc, sandbox);

function allText(el) {
  if (typeof el === 'string') return el;
  if (!el || typeof el !== 'object') return '';
  return (el.textContent || '') + ' ' + (el.children || []).map(allText).join(' ');
}

(async () => {
  // Verify RW_WORDS EN/RU translation symmetry via opening in both 'ru' and 'en'
  sandbox.window.openScenarioRunWindow('run-1', {
    openerEl: openerBtn,
    siblingIds: ['run-1', 'run-2'],
    lang: 'ru',
    onMutate: () => { mutateCount++; },
  });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  assert.equal(runDlg.open, true);
  assert.equal(intervalCount, 1, 'Active waiting run must start 4s polling');
  const fullTitle = payloads['run-1'].run.steps[0].title;
  assert.equal(runDlg.querySelector('.scn-node-title').textContent, fullTitle);
  assert.equal(runDlg.querySelectorAll('.rw-dependency').length, 1);
  runDlg.querySelectorAll('.scn-seg-btn').find(b => b.textContent === 'Таймлайн').dispatch('click');
  assert.ok(allText(runDlg.querySelector('.scn-tl-label')).includes(fullTitle));
  // MUT-19: cancel event bubbling from a child element (e.target !== runDlg) MUST NOT close run-dialog!
  const dummyChild = makeDomNode('dialog');
  runDlg.dispatch('cancel', { target: dummyChild });
  assert.equal(runDlg.open, true, 'Child cancel event must not close parent run-dialog');

  // MUT-16: openInlineLinkTaskModal filters tasks strictly to run.project_id ('alpha', excluding 'beta')
  const railBtns = runDlg.querySelector('.rw-context-rail').querySelectorAll('button');
  const changeLinkBtn = railBtns.find(b => b.textContent.includes('Сменить') || b.textContent.includes('Change'));
  assert.ok(changeLinkBtn, 'Expected Change/unlink task button in context rail');
  changeLinkBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  const subDlg = body.querySelector('.rw-subdialog');
  assert.ok(subDlg && subDlg.open, 'Expected inline task-link subdialog to open');
  const subText = allText(subDlg);
  assert.ok(subText.includes('Alpha Task'));
  assert.ok(!subText.includes('Beta Secret Task'), 'Cross-project task must be excluded from inline task picker');
  subDlg.close();

  assert.equal(historyLog.length, 1);
  assert.equal(historyLog[0][0], 'push');
  assert.ok(historyLog[0][1].includes('run=run-1'), historyLog[0][1]);
  assert.equal(historyObj.state.richiRunModal, true);

  const txt = allText(runDlg);
  assert.ok(txt.includes('← Назад к доске'), 'Must show contextual Back to board label');
  assert.ok(txt.includes('1 / 2'), 'Must show sibling run stepper 1 / 2');
  assert.ok(txt.includes('Deep Review'));
  assert.ok(txt.includes('Ready to ship?'), 'Pinned human gate question must render');

  // Priority disclosure: done step 'scan' collapsed, waiting_human step 'signoff' auto-expanded!
  const stepCards = runDlg.querySelectorAll('.rw-step-card');
  assert.equal(stepCards.length, 2);
  assert.equal(stepCards[0].open, false, 'Completed step must be collapsed by default');
  assert.equal(stepCards[1].open, true, 'Waiting human step must be auto-expanded');

  // Gate option chip + comment input update chat preview & CLI command live without re-rendering input node
  const optChips = runDlg.querySelectorAll('.rw-opt-chip');
  assert.equal(optChips.length, 2);
  optChips[1].dispatch('click'); // choose 'reject'
  const commentInp = runDlg.querySelector('.rw-gate-comment');
  commentInp.value = 'Needs tests';
  commentInp.dispatch('input');
  assert.ok(runDlg.querySelector('.rw-chat-preview').textContent.includes('reject (Needs tests)'));
  assert.ok(runDlg.querySelector('.rw-cli-pre').textContent.includes('--project-path /repo/alpha'));
  assert.ok(runDlg.querySelector('.rw-cli-pre').textContent.includes("--comment='Needs tests' reject"));

  // Switch to Findings tab and triage inline -> sends POST /api/scenarios/feedback with edit secret
  const segBtns = runDlg.querySelector('.rw-stage-toolbar').querySelectorAll('.scn-seg-btn');
  segBtns[1].dispatch('click'); // Findings tab
  const triageBtns = runDlg.querySelectorAll('.scn-triage-btn');
  assert.equal(triageBtns.length, 4);
  triageBtns[0].dispatch('click'); // 'Баг' -> actionable_bug
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(feedbackCalls.length, 1);
  assert.equal(feedbackCalls[0].headers['X-Richi-Map-Secret'], 'sec-123');
  assert.equal(feedbackCalls[0].body.items[0].verdict, 'actionable_bug');

  // Sibling stepper ▶ uses history.replaceState (NOT pushState!) AND terminal 'done' run stops polling (MUT-17)!
  const countBeforeDone = intervalCount;
  const navBtns = runDlg.querySelectorAll('.rw-step-nav');
  navBtns[1].dispatch('click'); // next -> run-2 (status: 'done')
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(intervalCount, countBeforeDone, 'Terminal done run must NOT start a new polling interval');
  assert.equal(historyLog[historyLog.length - 1][0], 'replace');
  assert.ok(historyLog[historyLog.length - 1][1].includes('run=run-2'));
  assert.ok(allText(runDlg).includes('Quick Lint'));
  runDlg.querySelector('.rw-stage-toolbar').querySelectorAll('.scn-seg-btn')[0].dispatch('click');
  const outcome=allText(runDlg.querySelector('.rw-results'));
  assert.ok(outcome.includes('hold: limited evidence'));
  assert.ok(outcome.includes('p95 fell by 3 ms')&&outcome.includes('One workload'));
  assert.ok(allText(runDlg.querySelector('.rw-results').querySelector('details')).includes('Retry in peak hours'));
  assert.ok(!outcome.includes('Copied temporary files'));
  const data = runDlg.querySelector('.rw-result-data');
  assert.ok(!allText(runDlg).includes('untrusted planning leads'));
  assert.ok(allText(runDlg).includes('Похожие случаи для проверки · 1'));
  data.open = true;
  data.dispatch('toggle');
  await new Promise(r => setImmediate(r));
  assert.ok(allText(data).includes('Карточки из памяти · 0'));
  assert.ok(allText(data).includes('Похожие случаи для проверки · 1'));
  assert.ok(allText(data).includes('Не совпали · cold'));
  assert.ok(allText(data).includes('Требует перепроверки'));
  assert.ok(allText(data).includes('Дата проверки · 2025-01-02'));
  assert.ok(allText(data).includes('Срок актуальности, дней · 90'));
  assert.ok(allText(data).includes('могли измениться после даты оценки'));
  assert.ok(!allText(data).includes('past_runs'));
  assert.ok(allText(data).includes('Подсказок за пределами ответа · 1'));
  assert.ok(!allText(data).includes('Internal API note'));
  assert.equal(data.querySelector('a').href, '/tracker?ref=entry%3Atask%3Atrial&project=alpha&full=1');

  const saved = runDlg.querySelectorAll('.rw-result-data')[1];
  saved.open = true;
  saved.dispatch('toggle');
  await new Promise(r => setImmediate(r));
  const record = saved.querySelector('details');
  assert.equal(record.open, false);
  const snapshot = record.querySelector('.rw-brief-snapshot');
  assert.equal(snapshot.open, false);
  assert.ok(allText(record).includes('Требует перепроверки · TTL expired.'));
  assert.ok(allText(record).includes('Замеры · 1 / 3'));
  assert.ok(allText(record.querySelector('li')).includes('p95 · 17 ms · cold cache'));
  assert.ok(allText(record.querySelector('li')).includes('https://example.test/trace?a=1&b=2 · row 3'));
  assert.equal(snapshot.querySelector('summary').textContent,'Карточка на момент шага (JSON)');
  assert.deepEqual(JSON.parse(snapshot.querySelector('pre').textContent),savedCard);
  assert.equal(snapshot.querySelector('a'),null);
  const currentLink = new URL(record.querySelector('a').href,'http://localhost');
  assert.deepEqual([...currentLink.searchParams],[['ref',savedCard.ref],['project','alpha']]);

  // Closing via Back button triggers history.back(), restores focus to openerBtn, and fires onMutate()
  runDlg.querySelector('.rw-back-btn').dispatch('click');
  assert.equal(runDlg.open, false);
  assert.equal(historyLog[historyLog.length - 1][0], 'back');
  assert.equal(focusedNode, openerBtn);
  assert.equal(mutateCount, 1);

  // Cold deep-link open (?run=run-2 without history.state.richiRunModal) closes via replaceState, NOT history.back()!
  locationObj.href = 'http://127.0.0.1:8791/board?project=alpha&run=run-2';
  historyObj.state = null;
  for (const fn of (winListeners['popstate'] || [])) fn();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(runDlg.open, true);
  runDlg.querySelector('.rw-back-btn').dispatch('click');
  assert.equal(runDlg.open, false);
  assert.equal(historyLog[historyLog.length - 1][0], 'replace');
  assert.equal(locationObj.href, 'http://127.0.0.1:8791/board?project=alpha');

  // GB-02: gateDrafts are scoped by runId::stepKey (draft on run-1 'signoff' never leaks into run-3 'signoff')
  sandbox.window.openScenarioRunWindow('run-3', { lang: 'en', returnHref: '/board?project=alpha' });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  const enTxt = allText(runDlg);
  // MUT-20: English localization renders English strings when lang === 'en'
  assert.ok(enTxt.includes('← Back to Board · alpha'), enTxt);
  assert.ok(enTxt.includes('SCENARIO RUN'), enTxt);
  assert.ok(enTxt.includes('Run Passport'), enTxt);
  assert.equal(runDlg.querySelector('.rw-gate-comment').value, '', 'Gate draft from run-1 must not leak to run-3');

  // GB-01: clicking rw-back-btn when returnHref is set navigates directly to returnHref!
  runDlg.querySelector('.rw-back-btn').dispatch('click');
  assert.equal(runDlg.open, false);
  assert.equal(navigatedReturnHref, '/board?project=alpha');

  // MUT-14 & MUT-15: Isolated eval run hides Backlog Task rail card C1 AND hides inline finding triage buttons
  sandbox.window.openScenarioRunWindow('run-eval-1', { lang: 'en', initialTab: 'findings' });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(runDlg.querySelectorAll('.scn-triage-btn').length, 0, 'Eval run must not render inline triage buttons');
  assert.ok(!allText(runDlg.querySelector('.rw-context-rail')).includes('Backlog Task'), 'Eval run must not render Backlog Task card');
  sandbox.window.closeScenarioRunWindow({ replaceUrl: true });

  // GB-03: Expired edit secret (HTTP 403 code: not_editing) clears sessionStorage secret and shows read-only CLI preview
  feedbackFailure = 500;
  sandbox.window.openScenarioRunWindow('run-1', { lang: 'en', initialTab: 'findings' });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  // False-positive changes both verdict and resolution. A failed save must restore both.
  const fp = () => runDlg.querySelectorAll('.scn-triage-btn')[2];
  const checkRestored = () => {
    assert.equal(fp().getAttribute('aria-pressed'),'false');
    assert.ok(!runDlg.querySelector('.scn-finding-card').className.includes('is-resolved'));
  };
  checkRestored();
  fp().dispatch('click');
  await new Promise(r => setImmediate(r));
  checkRestored();
  assert.equal(secretStore,'sec-123');
  feedbackFailure = 403;
  fp().dispatch('click');
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  checkRestored();
  assert.equal(secretStore, null, 'Expired edit secret must be purged on 403 not_editing');
  assert.ok(runDlg.querySelector('.rw-main-stage').querySelector('.rw-cli-pre').textContent.includes('richi --workspace richi scenario feedback run-1'));
  sandbox.window.closeScenarioRunWindow({ replaceUrl: true });

  // A retry can finish while the failed run has stopped polling, even with the same final status.
  sandbox.window.openScenarioRunWindow('run-retry', { lang:'en' });
  await new Promise(r => setImmediate(r));
  const retryRun = payloads['run-retry'].run;
  const openData = async () => {
    const fold = runDlg.querySelector('.rw-result-data');
    fold.open = true;
    fold.dispatch('toggle');
    await new Promise(r => setImmediate(r));
    return fold;
  };
  assert.ok(allText(runDlg).includes('First attempt'));
  retryRun.revision++;
  Object.assign(retryRun.steps[0], {attempts:2, summary:'Second attempt'});
  workResult = {status:'failed', attempts:2, data:{result:'Later result'}};
  const stale = await openData();
  assert.ok(!allText(stale).includes('Later result'));
  assert.ok(allText(runDlg).includes('Second attempt'));
  assert.ok(!allText(runDlg).includes('First attempt'));

  // An unrelated revision does not invalidate this attempt.
  retryRun.revision++;
  const current = await openData();
  assert.equal(current, runDlg.querySelector('.rw-result-data'));
  assert.ok(allText(current).includes('Later result'));

  // A retry clears the previous result before the next claim increments attempts.
  sandbox.window.openScenarioRunWindow('run-retry', { lang:'en' });
  await new Promise(r => setImmediate(r));
  retryRun.revision++;
  retryRun.status = 'running';
  Object.assign(retryRun.steps[0], {status:'ready',summary:'',has_result_data:false});
  workResult = {status:'ready', attempts:2, data:{}};
  await openData();
  assert.equal(runDlg.querySelector('.rw-result-data'), null);
  assert.ok(!allText(runDlg).includes('Second attempt'));
  sandbox.window.closeScenarioRunWindow({ replaceUrl:true });

  const conclusion = 'x'.repeat(887) + ' Do not ship.';
  const full = conclusion + '\r\n\r\n## Details\r\n\r\nRecorded samples';
  payloads['run-record'] = {run:{
    run_id:'run-record',scenario_id:'research',scenario_title:'Research',scenario_version:1,
    scope:'builtin',status:'done',revision:2,
    steps:[
      {id:'signoff',key:'signoff',title:'Release decision',type:'gate',status:'done',verifies_record:true,
        answer:'hold',summary:'hold: limited evidence'},
      {id:'save',key:'save',type:'memory.record',status:'done',record_ref:'entry:experiment:trial',recorded_summary:full}
    ],
  }};
  sandbox.window.openScenarioRunWindow('run-record', {lang:'en'});
  await new Promise(r => setImmediate(r));
  const resultCard = runDlg.querySelector('.rw-results');
  assert.ok(allText(resultCard).includes('hold: limited evidence'));
  assert.ok(resultCard.querySelectorAll('.rw-step-text').some(node => node.textContent === conclusion));
  assert.equal(resultCard.querySelector('details').querySelector('.rw-step-text').textContent, full);
  sandbox.window.closeScenarioRunWindow({ replaceUrl:true });

  // The earlier tests exercise plain-text fallback. Now load the real reader on both surfaces.
  vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
  const rawCmd = 'printf **keep-literal**';
  const rawObject = {text:'[raw](ra:sample)'};
  workResult = {status:'done', attempts:1, data:{
    details:'| Item | Value |\n| --- | --- |\n| p95 | 20 |', hypotheses:['**Faster**'],
    commands:[rawCmd], measurements:[rawObject],
  }};
  payloads['run-report'] = {run:{
    run_id:'run-report', scenario_id:'study', project_id:'alpha', status:'done', revision:1,
    steps:[
      {id:'work', key:'work', type:'instruction', status:'done', attempts:1, has_result_data:true,
        summary:'**Findings**\n\n[Calculation](ra:sample)', verified_observations:[
          {observation:'*Verified*', limitation:'One **host**'}]},
      {id:'decision', key:'decision', type:'gate', status:'done', verifies_record:true,
        answer:'hold', summary:'hold: **do not alter**'},
      {id:'block', key:'block', type:'scenario', status:'done', summary:'**begin; end**'},
      {id:'references', key:'references', type:'memory.recall', status:'done', summary:'[title](ra:sample)'}
    ],
  }};
  sandbox.window.openScenarioRunWindow('run-report', {lang:'en'});
  await new Promise(r => setImmediate(r));
  const observations = runDlg.querySelector('.rw-observations');
  assert.ok(allText(observations.querySelector('em')).includes('Verified'));
  assert.ok(allText(observations.querySelector('strong')).includes('host'));
  assert.ok(allText(runDlg.querySelector('.rw-results')).includes('hold: **do not alter**'));
  assert.ok(allText(runDlg).includes('**begin; end**'));
  assert.ok(allText(runDlg).includes('[title](ra:sample)'));
  assert.ok(runDlg.querySelector('.rw-step-preview').textContent.includes('**Findings**'));
  const report = runDlg.querySelector('.rw-step-body').querySelector('.richi-markdown');
  assert.ok(allText(report.querySelector('strong')).includes('Findings'));
  assert.equal(report.querySelector('a').getAttribute('href'), '/#storage?uri=ra%3Asample&project=alpha');
  const details = await openData();
  assert.ok(allText(details.querySelector('table')).includes('p95'));
  assert.ok(allText(details.querySelector('li').querySelector('strong')).includes('Faster'));
  assert.ok(allText(details).includes(rawCmd));
  assert.ok(allText(details).includes(JSON.stringify(rawObject,null,2)));
  assert.equal(details.querySelector('a'), null);
  sandbox.window.closeScenarioRunWindow({replaceUrl:true});

  sandbox.document.getElementById = id => id === 'scenarios-panel' ? body : id === 'run-dialog' ? runDlg : null;
  const recordRun = payloads['run-record'].run;
  const comment = 'delete /tmp/__scratch__ only\n[raw](ra:other) **unaltered**';
  recordRun.scenario_id = 'engineering-research';
  recordRun.project_id = 'beta';
  recordRun.revision++;
  recordRun.steps[0].summary = 'record_experiment_only: ' + comment;
  const recorded_summary = full + '\n\n[Источник](ra:sample)\n\nReviewer comment: ' + comment;
  Object.assign(recordRun.steps[1], {recorded_summary,has_result_data:true,attempts:1,
    summary:'Recorded experiment: /tmp/__scratch__'});
  workResult = {status:'done',attempts:1,data:{recorded_summary}};
  for (const pathname of ['/', '/map.html']) {
    locationObj.pathname = pathname;
    sandbox.window.openScenarioRunWindow('run-record', {lang:'ru',fromUrlSync:true});
    await new Promise(r => setImmediate(r));
    const results = runDlg.querySelector('.rw-results');
    assert.ok(allText(results).includes(recordRun.steps[0].summary));
    assert.ok(allText(runDlg).includes(recordRun.steps[1].summary));
    const recorded = results.querySelector('details');
    for (const report of [recorded,await openData()]) {
      assert.ok(allText(report.querySelector('h2')).includes('Details'));
      assert.ok(allText(report).includes('Reviewer comment: ' + comment));
      assert.equal(report.querySelectorAll('a').length,1);
      assert.equal(report.querySelector('.richi-markdown').querySelector('strong'),null);
    }
    const artifact = recorded.querySelector('a');
    assert.equal(artifact.getAttribute('href'), '#storage?uri=ra%3Asample&project=beta');
    artifact.dispatch('click', {button:0,ctrlKey:true});
    assert.ok(runDlg.open);
    const click = artifact.dispatch('click', {button:0});
    assert.ok(!click.defaultPrevented);
    assert.equal(runDlg.open, false);
  }

  // A gate reply can span multiple lines and even resemble a saved run separator.
  const reply = 'rollback: '+comment+'\n\n--- Run run-incident-triage-20260102-0001 ---\n**keep**';
  const selected = 'Mitigation selected: '+reply;
  const incident = '**Cause**\n\nReproduced: true\n'+selected+'\n**Fixed** [traces](ra:trace)';
  recordRun.scenario_id = 'incident-triage';
  recordRun.steps = [
    {key:'mitigate_gate',id:'mitigate_gate',type:'gate',status:'done',answer:'rollback',summary:reply},
    {key:'record_rca',id:'record_rca',type:'memory.record',status:'done',attempts:1,
      record_ref:'entry:investigation:trial',has_result_data:true,recorded_summary:incident},
  ];
  for (const variant of ['exact','stale','custom','ambiguous']) {
    recordRun.revision++;
    recordRun.scope = variant==='custom'?'project':'builtin';
    recordRun.steps[0].summary = variant==='stale'?'rollback: different':reply;
    const snapshot = variant==='ambiguous'?incident+'\n'+selected+'\n**Next**':incident;
    recordRun.steps[1].recorded_summary = snapshot;
    workResult = {status:'done',attempts:1,data:{recorded_summary:snapshot}};
    sandbox.window.openScenarioRunWindow('run-record', {lang:'en',fromUrlSync:true});
    await new Promise(r => setImmediate(r));
    for (const pane of [runDlg.querySelector('.rw-results'),await openData()]) {
      const report = pane.querySelector('.richi-markdown');
      assert.ok(allText(report).includes(selected));
      const strong = report.querySelectorAll('strong').map(n=>allText(n).trim());
      assert.deepEqual(strong,variant==='exact'?['Cause','Fixed']:['Cause']);
      if (variant==='exact') {
        assert.equal(report.querySelectorAll('a').length,1);
        assert.equal(report.querySelector('a').getAttribute('href'),'#storage?uri=ra%3Atrace&project=beta');
      } else {
        assert.equal(report.querySelector('a'),null);
        assert.ok(allText(report).includes('**Fixed** [traces](ra:trace)'));
      }
    }
    sandbox.window.closeScenarioRunWindow({replaceUrl:true});
  }

  const approved = 'Approved mitigation: hotfix: keep /tmp/__scratch__/test.csv [sample](ra:sample)\n**verbatim**';
  const confirmed = '**Cause**\n\nReproduced: true\n'+approved;
  recordRun.revision++;
  recordRun.scope = 'builtin';
  Object.assign(recordRun.steps[0], {answer:'hotfix',summary:approved.slice('Approved mitigation: '.length)});
  Object.assign(recordRun.steps[1], {id:'record_confirmed_rca',key:'record_confirmed_rca',recorded_summary:confirmed});
  workResult = {status:'done',attempts:1,data:{recorded_summary:confirmed}};
  sandbox.window.openScenarioRunWindow('run-record', {lang:'en',fromUrlSync:true});
  await new Promise(r => setImmediate(r));
  for (const pane of [runDlg.querySelector('.rw-results'),await openData()]) {
    const report = pane.querySelector('.richi-markdown');
    assert.ok(allText(report).includes(approved));
    assert.deepEqual(report.querySelectorAll('strong').map(n=>allText(n).trim()),['Cause']);
    assert.equal(report.querySelector('a'),null);
  }
  sandbox.window.closeScenarioRunWindow({replaceUrl:true});

})().catch(err => { console.error(err); process.exit(1); });
"""
        res = subprocess.run(
            [shutil.which("node"), "-e", script, str(RUN_WINDOW_JS), str(RUN_WINDOW_JS.with_name("markdown.js"))],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_tracker_click_interception_preserves_cmd_click_and_detail_zones(self):
        source = TRACKER_HTML.read_text(encoding="utf-8")
        # Verify renderDetail top back bar and 2-column zones exist in tracker.html
        self.assertIn("detail-topbar", source)
        self.assertIn("detail-back-btn", source)
        self.assertIn("detail-grid", source)
        self.assertIn("detail-main", source)
        self.assertIn("detail-rail", source)

        words_block = source[source.index("const words={"):source.index("const $=id=>")]
        ver_fn = source[source.index("function verificationDate("):source.index("let agentsPayload=")]
        scn_block = source[source.index("const expandedTaskRuns=new Set();"):source.index("function renderDetail(){")]
        script = (
            words_block
            + "\n"
            + ver_fn
            + "\n"
            + scn_block
            + """
const assert = require('node:assert/strict');
let language = 'ru';
const t = key => words[key]?.[language === 'en' ? 1 : 0] || key;
// Check symmetric RU/EN keys added in Package 9
for (const k of ['toBoard', 'statusZone', 'scnOpenRun', 'scnAnswerGate']) {
  assert.ok(Array.isArray(words[k]) && words[k][0] && words[k][1], 'Missing translation for ' + k);
}
const openedCalls = [];
globalThis.window = {
  openScenarioRunWindow(runId, opts) { openedCalls.push({ runId, opts }); },
};
function node(tag, text, cls) {
  return {
    tagName: tag.toUpperCase(), textContent: text ?? '', className: cls || '',
    style: {}, open: false, children: [],
    append(...kids) { this.children.push(...kids); },
  };
}
function link(label, href, cls) { const a = node('a', label, cls); a.href = href; return a; }
function findLinks(el, out = []) {
  if (!el || typeof el === 'string') return out;
  if (el.tagName === 'A') out.push(el);
  for (const c of el.children || []) findLinks(c, out);
  return out;
}
const box = renderTaskScenarioRuns('task:1', 'alpha', [
  { run_id: 'run-a', scenario_id: 's1', scenario_title: 'Audit', scenario_version: 1, status: 'waiting', display_status: 'waiting', step_counts: { total: 2, done: 1 }, waiting_gates: [{ step_key: 'g1', title: 'Approve' }], steps_preview: [] },
  { run_id: 'run-b', scenario_id: 's2', scenario_title: 'Build', scenario_version: 1, status: 'done', display_status: 'done', step_counts: { total: 1, done: 1 }, waiting_gates: [], steps_preview: [] },
], 2, true);

const runLinks = findLinks(box).filter(a => a.href && a.href.includes('run=run-a'));
assert.ok(runLinks.length >= 2, 'Expected title link + gate Answer link');

// 1. Cmd-click (metaKey: true) MUST NOT preventDefault and MUST NOT open modal
let preventedMeta = false;
runLinks[0].onclick({ button: 0, metaKey: true, ctrlKey: false, shiftKey: false, altKey: false, preventDefault() { preventedMeta = true; } });
assert.equal(preventedMeta, false);
assert.equal(openedCalls.length, 0);

// 2. Normal left-click opens dedicated Run Window with siblingIds ['run-a', 'run-b']
let preventedLeft = false;
runLinks[0].onclick({ button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, currentTarget: runLinks[0], preventDefault() { preventedLeft = true; } });
assert.equal(preventedLeft, true);
assert.equal(openedCalls.length, 1);
assert.equal(openedCalls[0].runId, 'run-a');
assert.deepEqual(openedCalls[0].opts.siblingIds, ['run-a', 'run-b']);
"""
        )
        res = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_tracker_seturl_and_popstate_skip_reload_on_run_modal_toggle(self):
        """MUT-18 & GB-01: setUrl preserves ?run= & history.state only when #run-dialog is open; popstate skips load() when only ?run= changes."""
        source = TRACKER_HTML.read_text(encoding="utf-8")
        route = source[source.index("function setUrl("):source.index("function projectOptions(")]
        offsets = source[source.index("function pageOffset("):source.index("let offset=pageOffset(")]
        pop = source[source.index("window.addEventListener('popstate'"):source.index("function refreshBoard(")]
        script = (
            offsets
            + "\n"
            + route
            + "\n"
            + """
const assert = require('node:assert/strict');
const stages = ['planned', 'in_progress', 'done'];
const projectViews = ['overview', 'knowledge'];
const params = new URLSearchParams();
const els = new Map();
const $ = id => {
  if (!els.has(id)) els.set(id, { open: false, value: '', close() { this.open = false; } });
  return els.get(id);
};
let view = 'board', project = 'alpha', cardRef = '', originTask = '', sourceFilter = '';
let category = 'all', kind = '', hyp = false, offset = 0, columnOffsets = {};
let data = { columns: {} }, navigationVersion = 0, activeItem = null, lookupNumber = 0, transitionIntent = null;
let loadCount = 0;
function load() { loadCount++; }
const location = { href: 'http://localhost/board?project=alpha&view=board&run=run-1', pathname: '/board' };
const history = {
  state: { richiRunModal: true },
  pushState(st, _t, u) { this.state = st; location.href = u.href; location.pathname = u.pathname; },
  replaceState(st, _t, u) { this.state = st; location.href = u.href; location.pathname = u.pathname; },
};
const winEvents = {};
const window = { __richiActiveRunParam: 'run-1', addEventListener(k, fn) { winEvents[k] = fn; } };
"""
            + pop
            + """
// 1. While #run-dialog is OPEN, setUrl(false) keeps ?run=run-1 AND preserves history.state!
$('run-dialog').open = true;
$('query').value = 'auth';
setUrl(false);
assert.ok(location.href.includes('run=run-1'), 'Must keep ?run=run-1 while #run-dialog is open: ' + location.href);
assert.equal(history.state?.richiRunModal, true, 'Must preserve richiRunModal state on replaceState while modal open');

// 2. When #run-dialog is CLOSED, setUrl(false) cleans stale ?run=run-1!
$('run-dialog').open = false;
$('query').value = 'auth2';
setUrl(false);
assert.ok(!location.href.includes('run='), 'Must strip stale ?run= when #run-dialog is closed: ' + location.href);

// 3. popstate where ONLY ?run= changed (closing modal from ?run=run-1 -> no ?run=) MUST NOT call load()!
location.href = 'http://localhost/board?project=alpha&view=board&query=auth2';
window.__richiActiveRunParam = 'run-1';
winEvents.popstate();
assert.equal(loadCount, 0, 'Closing run-dialog via Back must not trigger full tracker load()');
assert.equal(window.__richiActiveRunParam, '');

// 4. popstate where project changed ('alpha' -> 'beta') MUST call load()!
location.href = 'http://localhost/board?project=beta&view=board&query=auth2';
winEvents.popstate();
assert.equal(loadCount, 1);
assert.equal(project, 'beta');
"""
        )
        res = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_scenarios_hash_params_keep_run_and_persist_return_bridge(self):
        script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const scnSrc = fs.readFileSync(process.argv[1], 'utf8');
const taskSrc = fs.readFileSync(process.argv[2], 'utf8');
const rwPure = fs.readFileSync(process.argv[3], 'utf8');

const openedRuns = [];
const storage = new Map();
const loc = { hash: '#scenarios?run=run-77&from=%2Fboard%3Fproject%3Dalpha%26run%3Dstale' };
const sandbox = {
  state: { mapStore: [], nodes: [], mode: 'scenarios', project: '' },
  rulesState: { editing: false },
  window: {
    openScenarioRunWindow: (id, opts) => openedRuns.push({ id, opts }),
    sanitizeReturnFromHref: null,
    describeReturnFromHref: null,
  },
  sessionStorage: {
    getItem: k => storage.get(k) || null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  },
  location: loc,
  history: {
    state: { keepMe: 1 },
    replaceState(st, _t, url) { this.state = st; loc.hash = String(url); },
  },
  $: () => sandbox.make('div'),
  document: { documentElement: { lang: 'ru' }, createTextNode: s => ({ textContent: s }), querySelector: () => sandbox.make('div') },
  make: (tag, cls = '', txt = '') => ({
    tag, className: cls, textContent: txt, href: '', value: '', disabled: false, hidden: false, style: {}, dataset: {}, children: [],
    append(...k) { this.children.push(...k); },
    replaceChildren(...k) { this.children = [...k]; },
    querySelector: () => null,
    setAttribute() {},
    add() {},
    addEventListener() {},
  }),
  list: x => Array.isArray(x) ? x : [],
  ruleDialog: () => ({ dialog: {}, body: {}, foot: {} }),
  ruleField: () => ({}),
  ruleCommandBox: () => () => {},
  toolButton: (l, _f, c) => sandbox.make('button', c, l),
  normalized: s => String(s || '').trim().toLowerCase(),
  Option: function(l, v) { return { label: l, value: v }; },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ run: { run_id: 'run-77' }, log: [] }) }),
  AbortController: class { constructor() { this.signal = {}; } abort() {} },
  setTimeout: () => 1, clearTimeout() {},
  groupFor: () => '', titleFor: () => '', formatTime: s => String(s || ''),
  queueMicrotask: fn => fn(),
  console, Object, Array, String, Number, Boolean, Set, Map, RegExp, Math, JSON, Date, URL, URLSearchParams, parseInt, parseFloat, isNaN, isFinite,
};
vm.createContext(sandbox);
vm.runInContext(rwPure, sandbox);
sandbox.window.sanitizeReturnFromHref = sandbox.sanitizeReturnFromHref;
sandbox.window.describeReturnFromHref = sandbox.describeReturnFromHref;
vm.runInContext(scnSrc, sandbox);
vm.runInContext(taskSrc, sandbox);
vm.runInContext(`
scenariosState.data = {
  schema_version: 8,
  platform: { capabilities: { scenarios: true }, checks: [] },
  projects: [{ id: 'alpha', name: 'Alpha' }],
  tasks: [],
  runs: [{ run_id: 'run-77', scenario_id: 's1', status: 'running', run_kind: 'prod' }],
};
applyScenariosHashParams();
const bRoot = make('div');
renderScenariosReturnBridge(bRoot);
globalThis._bridge = bRoot.children[0];
`, sandbox);

// 1. Transient 'from=' is stripped from hash, while '?run=run-77' is preserved AND history.state is preserved!
assert.equal(loc.hash, '#scenarios?run=run-77');
assert.equal(sandbox.history.state.keepMe, 1);

// 2. openScenarioRunWindow opened immediately in-place with fromUrlSync: true
assert.equal(openedRuns.length, 1);
assert.equal(openedRuns[0].id, 'run-77');
assert.equal(openedRuns[0].opts.fromUrlSync, true);

// 3. Return bridge sanitized stale '&run=stale' out of '/board?project=alpha' and renders Russian back button
assert.ok(sandbox._bridge, 'Return bridge bar must render');
assert.equal(sandbox._bridge.children[0].href, '/board?project=alpha');
assert.equal(sandbox._bridge.children[0].textContent, '← Вернуться к Доске · alpha');
"""
        rw_pure = _extract_pure_js(RUN_WINDOW_JS, "// scenario-run-window-pure: begin.", "// scenario-run-window-pure: end.")
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tmp_js:
            tmp_js.write(rw_pure)
            tmp_path = Path(tmp_js.name)
        self.addCleanup(lambda: tmp_path.unlink(missing_ok=True))
        res = subprocess.run(
            [shutil.which("node"), "-e", script, str(SCENARIOS_JS), str(SCENARIO_TASKS_JS), str(tmp_path)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
