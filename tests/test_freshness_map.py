"""Map HTTP API, sidecar cache and quiet notification tests for conditional TTL."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.message import Message
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

try:
    from cli_environment import isolate_cli
except ModuleNotFoundError:
    from tests.cli_environment import isolate_cli
from richi import freshness, freshness_ops, git_evidence, graph, map_access, memory, notifications, punisher, serve, tracker
from richi_launcher.config import resolve_settings


def _git(repo, *args):
    run = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=False,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    if run.returncode != 0:
        raise AssertionError("git failed: " + run.stderr)
    return run.stdout.strip()


class FreshnessMapTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        isolate_cli(self, self.root)
        self.settings = resolve_settings(db=self.root / "freshness_map.sqlite3")
        self.db = self.settings.database
        parser = memory.parser()
        memory.run(parser.parse_args(["--db", str(self.db), "init"]), parser)
        self.repo = self.root / "demo_repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "obsolete.py").write_text("OLD = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "initial")

        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            memory.project_put(conn, {
                "id": "demo", "name": "Demo Service", "description": "Synthetic repo",
                "repo_path": str(self.repo),
            })
        self.handler = serve.handler_for(
            self.db, config_file=self.settings.config_file, workspace=self.settings.workspace,
            settings=self.settings, store=["--workspace", self.settings.workspace, "--db", str(self.db)],
        )
        self.origin = "http://127.0.0.1:19877"
        self.secret = map_access.redeem(self.db, map_access.issue_ticket(self.db))
        self.store = self.request("GET", "/api/health")[1]["maintenance_store_key"]

    def request(self, method, path, body=None, key="", origin=None, store=None):
        page = object.__new__(self.handler)
        page.path = path
        page.command = method
        page.server = SimpleNamespace(server_address=("127.0.0.1", 19877))
        page.headers = Message()
        page.headers["Host"] = "127.0.0.1:19877"
        page.headers["Origin"] = self.origin if origin is None else origin
        page.headers[map_access.HEADER] = key
        if store is not None:
            page.headers["X-Richi-Freshness-Store"] = store
        raw = json.dumps(body).encode() if body is not None else b""
        page.headers["Content-Type"] = "application/json"
        page.headers["Content-Length"] = str(len(raw))
        page.rfile = io.BytesIO(raw)
        answer = []
        location = {}
        page.send_response = lambda code: answer.append((code, location))
        page.send_header = lambda name, value: location.update({name: value})
        page.end_headers = lambda: None
        page.send_data = lambda code, data, *args: answer.append((code, data))
        (page.get if method == "GET" else page.post)()
        return answer[0]

    def _capture_source(self, rel_path):
        from richi import git_evidence
        return git_evidence.capture(self.repo, "demo", rel_path, revision="HEAD")

    def _put_entry(self, entry_id, *, kind="fact", state="confirmed", verified_at=None,
                   observed_at=None, sources=None, project_ids=("demo",)):
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            rec = {
                "id": entry_id, "kind": kind, "title": "Title " + entry_id,
                "summary": "Summary for " + entry_id, "knowledge_state": state,
                "project_ids": list(project_ids),
                "sources": sources if sources is not None else [{"reference": "docs/a.md"}],
                "expected_updated_at": None,
            }
            if verified_at is not None:
                rec["verified_at"] = verified_at
            if observed_at is not None:
                rec["observed_at"] = observed_at
            memory.entry_put(conn, rec)
            row = conn.execute("SELECT updated_at FROM entries WHERE id = ?", (entry_id,)).fetchone()
            return {"id": entry_id, "updated_at": row[0]}

    def test_health_capability_and_view_query_params(self):
        status, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertIn("freshness", health["capabilities"])

        for q in ("k_tab=queue&k_group=git_drift&k_page=2", "k_tab=policies&k_project=demo", "k_tab=structure"):
            st, html = self.request("GET", "/?" + q)
            self.assertEqual(st, 200, q)
            self.assertIn(b"punisher-section", html)
        for bad in ("k_tab=bogus", "k_group=bogus", "k_page=0", "k_project=bad/slash"):
            self.assertEqual(self.request("GET", "/?" + bad)[0], 404, bad)

    def test_read_only_boundary_and_store_mismatch(self):
        old_date = (datetime.now(timezone.utc).date() - timedelta(days=250)).isoformat()
        self._put_entry("fact:old", verified_at=old_date)

        # GET status works without edit key and reports editing=False
        st, data = self.request("GET", "/api/freshness/status")
        self.assertEqual(st, 200, data)
        self.assertFalse(data["editing"])
        self.assertEqual(data["summary"]["ttl_expired"], 1)

        # GET progress requires store header
        self.assertEqual(self.request("GET", "/api/freshness/progress", store="wrong")[0], 409)
        st, prog = self.request("GET", "/api/freshness/progress", store=self.store)
        self.assertEqual((st, prog["state"]), (200, "idle"))

        # POST handoff is read-only and works without edit key
        st, packet = self.request("POST", "/api/freshness/handoff", {"project": "demo"}, store=self.store)
        self.assertEqual(st, 200, packet)
        self.assertIn("prompt", packet)
        self.assertEqual(packet["count"], 1)

        # Mutating POST endpoints require edit key -> 403 not_editing
        for path, body in (
            ("/api/freshness/check", {}),
            ("/api/freshness/action", {"action": "pin", "ref": "entry:fact:old"}),
            ("/api/freshness/policy", {"op": "set", "scope": "workspace", "living_days": 90}),
        ):
            st, err = self.request("POST", path, body, key="", store=self.store)
            self.assertEqual((st, err["code"]), (403, "not_editing"), path)

        # Wrong store header with valid edit key -> 409 store_changed
        st, err = self.request("POST", "/api/freshness/check", {}, key=self.secret, store="wrong")
        self.assertEqual((st, err["code"]), (409, "store_changed"))

    def test_git_check_actions_and_policy_roundtrip(self):
        utc_today = datetime.now(timezone.utc).date()
        today = utc_today.isoformat()
        old_date = (utc_today - timedelta(days=250)).isoformat()
        hyp_date = (utc_today - timedelta(days=30)).isoformat()

        src_service = self._capture_source("service.py")
        src_obsolete = self._capture_source("obsolete.py")
        e_code = self._put_entry("decision:svc", kind="decision", verified_at=today, sources=[src_service])
        e_del = self._put_entry("fact:deleted", kind="fact", verified_at=today, sources=[src_obsolete])
        e_stale = self._put_entry("fact:stale", kind="fact", verified_at=old_date)
        e_hyp = self._put_entry("note:draft", kind="note", state="hypothesis")
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            conn.execute(
                "UPDATE entries SET created_at = ?, updated_at = ? WHERE id = ?",
                (hyp_date + "T00:00:00Z", hyp_date + "T00:00:00Z", "note:draft"),
            )
            e_hyp["updated_at"] = hyp_date + "T00:00:00Z"

        # Also create an open tracker todo (must not be archivable)
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            todo = tracker.command(conn, "capture", {
                "project": "demo", "text": "Track something", "request_id": "req-todo-1",
            })
            todo_id = todo["id"]
            todo_ref = "entry:" + todo_id
            todo_row = conn.execute("SELECT updated_at FROM entries WHERE id = ?", (todo_id,)).fetchone()
            todo_updated = todo_row[0]

        # Modify service.py and delete obsolete.py in a new commit
        (self.repo / "service.py").write_text("VALUE = 2\nEXTRA = 3\n", encoding="utf-8")
        (self.repo / "obsolete.py").unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "drift and delete")

        # Trigger check scoped to project demo -> persists to .freshness.json
        st, checked = self.request(
            "POST", "/api/freshness/check", {"project": "demo"}, key=self.secret, store=self.store
        )
        self.assertEqual(st, 200, checked)
        self.assertEqual(checked["summary"]["git_drift"], 2)
        self.assertEqual(checked["summary"]["ttl_expired"], 1)
        self.assertEqual(checked["summary"]["hypothesis_quarantine"], 1)
        self.assertTrue(freshness.cache_path(self.db).is_file())

        # Progress shows complete
        st, prog = self.request("GET", "/api/freshness/progress", store=self.store)
        self.assertEqual((st, prog["state"]), (200, "complete"))

        # Confirm with stale expected_updated_at -> 409 conflict
        st, err = self.request("POST", "/api/freshness/action", {
            "action": "confirm", "ref": "entry:fact:stale", "expected_updated_at": "2000-01-01T00:00:00Z",
        }, key=self.secret, store=self.store)
        self.assertEqual((st, err["code"]), (409, "conflict"))

        # Confirm valid stale entry
        st, res = self.request("POST", "/api/freshness/action", {
            "action": "confirm", "ref": "entry:fact:stale", "expected_updated_at": e_stale["updated_at"],
        }, key=self.secret, store=self.store)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["summary"]["ttl_expired"], 0)

        # Re-anchor without reason -> 400 reason_required
        st, err = self.request("POST", "/api/freshness/action", {
            "action": "confirm_reanchor", "ref": "entry:decision:svc",
            "expected_updated_at": e_code["updated_at"],
        }, key=self.secret, store=self.store)
        self.assertEqual((st, err["code"]), (400, "reason_required"))

        # Re-anchor deleted file -> 409 file_deleted_in_head
        st, err = self.request("POST", "/api/freshness/action", {
            "action": "confirm_reanchor", "ref": "entry:fact:deleted",
            "expected_updated_at": e_del["updated_at"], "reason": "checked",
        }, key=self.secret, store=self.store)
        self.assertEqual((st, err["code"]), (409, "file_deleted_in_head"))

        # Re-anchor changed file with reason -> succeeds and clears its drift
        st, res = self.request("POST", "/api/freshness/action", {
            "action": "confirm_reanchor", "ref": "entry:decision:svc",
            "expected_updated_at": e_code["updated_at"], "reason": "Reviewed VALUE=2 change",
        }, key=self.secret, store=self.store)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["summary"]["git_drift"], 1)  # only fact:deleted remains

        # Pin + unpin + snooze
        st, res = self.request("POST", "/api/freshness/action", {
            "action": "pin", "ref": "entry:fact:stale", "reason": "Invariant",
        }, key=self.secret, store=self.store)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["summary"]["pinned"], 1)

        st, res = self.request("POST", "/api/freshness/action", {
            "action": "unpin", "ref": "entry:fact:stale",
        }, key=self.secret, store=self.store)
        self.assertEqual((st, res["summary"]["pinned"]), (200, 0))

        st, res = self.request("POST", "/api/freshness/action", {
            "action": "snooze", "ref": "entry:fact:stale", "snooze_days": 30,
        }, key=self.secret, store=self.store)
        self.assertEqual((st, res["summary"]["snoozed"]), (200, 1))

        # Archive draft hypothesis succeeds; tracker todo and confirmed record fail
        st, err = self.request("POST", "/api/freshness/action", {
            "action": "archive_hypothesis", "ref": todo_ref, "expected_updated_at": todo_updated,
        }, key=self.secret, store=self.store)
        self.assertEqual((st, err["code"]), (409, "tracker_todo"))

        st, res = self.request("POST", "/api/freshness/action", {
            "action": "archive_hypothesis", "ref": "entry:note:draft",
            "expected_updated_at": e_hyp["updated_at"], "reason": "Superseded experiment",
        }, key=self.secret, store=self.store)
        self.assertEqual((st, res["summary"]["hypothesis_quarantine"]), (200, 0))

        # Policy set + rule-add + rule-remove with conflict check
        st, res = self.request("POST", "/api/freshness/policy", {
            "op": "set", "scope": "workspace", "living_days": 120, "notify_threshold": 7,
        }, key=self.secret, store=self.store)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["policy"]["effective"]["defaults"]["living_confirmed"]["ttl_days"], 120)
        self.assertEqual(res["policy"]["effective"]["notify_threshold"], 7)

        st, res = self.request("POST", "/api/freshness/policy", {
            "op": "rule-add", "id": "demo-rule", "scope": "project", "project": "demo",
            "mode": "pinned", "path_globs": ["service.py"], "reason": "Core file",
        }, key=self.secret, store=self.store)
        self.assertEqual(st, 200, res)
        rule_updated = res["result"]["rule"]["updated_at"]

        st, err = self.request("POST", "/api/freshness/policy", {
            "op": "rule-remove", "id": "demo-rule", "expected_updated_at": "2000-01-01T00:00:00Z",
        }, key=self.secret, store=self.store)
        self.assertEqual((st, err["code"]), (409, "conflict"))

        st, res = self.request("POST", "/api/freshness/policy", {
            "op": "rule-remove", "id": "demo-rule", "expected_updated_at": rule_updated,
        }, key=self.secret, store=self.store)
        self.assertEqual(st, 200, res)

    def test_db_replacement_invalidates_sidecar_and_returns_store_changed(self):
        freshness.save_cache(self.db, {"checked_at": "2026-05-01T00:00:00Z", "records": {}})
        self.assertIsNotNone(freshness.load_cache(self.db))
        replacement = self.root / "replacement.sqlite3"
        with closing(memory.connect(replacement, create=True)) as conn:
            memory.initialize(conn, replacement)
        os.replace(replacement, self.db)
        # Inode changed -> cache ignored, and old handler detects store_changed
        self.assertIsNone(freshness.load_cache(self.db))
        st, err = self.request("GET", "/api/freshness/status")
        self.assertEqual((st, err["code"]), (409, "store_changed"))

    def test_quiet_notifications_threshold_decision_drift_and_receipt_stability(self):
        old_date = "2026-03-01"
        # 2 stale confirmed entries (< threshold 5), 0 structural defects -> silent
        for idx in range(2):
            self._put_entry(f"fact:age{idx}", verified_at=old_date, sources=[{"reference": f"doc{idx}.md"}])

        with closing(memory.connect(self.db)) as conn:
            rep = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-06")
        self.assertEqual(rep["freshness_summary"]["stale"], 2)
        self.assertEqual(rep["freshness_summary"]["structural_actionable"], 0)
        self.assertFalse(rep["freshness_summary"]["should_notify"])
        snap = notifications.record_punisher(self.settings, rep, api=memory)
        self.assertEqual([n for n in snap["active"] if n["source"] == "punisher"], [])

        # Add a decision with Git drift (total=3 < 5, but decision_git_drift=1) -> alerts immediately!
        src = self._capture_source("service.py")
        self._put_entry("decision:core", kind="decision", verified_at="2026-12-06", sources=[src])
        (self.repo / "service.py").write_text("VALUE = 99\n", encoding="utf-8")
        _git(self.repo, "add", "service.py")
        _git(self.repo, "commit", "-m", "decision drift")
        with closing(memory.connect(self.db)) as conn:
            freshness_ops.scan_git_drift(conn, memory, self.db, save=True)
            rep_drift = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-06")
        self.assertTrue(rep_drift["freshness_summary"]["should_notify"])
        snap_drift = notifications.record_punisher(self.settings, rep_drift, api=memory)
        pun_notices = [n for n in snap_drift["active"] if n["source"] == "punisher"]
        self.assertEqual(len(pun_notices), 1)
        notice_id = pun_notices[0]["id"]

        # Mark read and re-evaluate next day -> signature stable, stays read!
        notifications.mark_read(self.settings, notification_ids=[notice_id], api=memory)
        with closing(memory.connect(self.db)) as conn:
            rep_next_day = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-07")
        self.assertEqual(rep_drift["signature"], rep_next_day["signature"])
        snap_next = notifications.record_punisher(self.settings, rep_next_day, api=memory)
        pun_next = [n for n in snap_next["active"] if n["source"] == "punisher"]
        self.assertEqual(len(pun_next), 1)
        self.assertEqual(pun_next[0]["id"], notice_id)
        self.assertIsNotNone(pun_next[0]["read_at"])
        self.assertEqual(snap_next["unread_count"], 0)

        # Disable decision_git_drift alert -> notification resolves while total < 5
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            freshness_ops.policy_set(conn, memory, scope="workspace", notify_on_decision_git_drift=False)
        with closing(memory.connect(self.db)) as conn:
            rep_quiet = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-07")
        self.assertFalse(rep_quiet["freshness_summary"]["should_notify"])
        snap_quiet = notifications.record_punisher(self.settings, rep_quiet, api=memory)
        self.assertEqual([n for n in snap_quiet["active"] if n["source"] == "punisher"], [])

        # Push total aging >= 5 -> notification triggers again!
        for idx in range(2, 5):
            self._put_entry(f"fact:age{idx}", verified_at=old_date, sources=[{"reference": f"doc{idx}.md"}])
        with closing(memory.connect(self.db)) as conn:
            rep_five = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-07")
        self.assertTrue(rep_five["freshness_summary"]["should_notify"])
        snap_five = notifications.record_punisher(self.settings, rep_five, api=memory)
        self.assertEqual(len([n for n in snap_five["active"] if n["source"] == "punisher"]), 1)
        self.assertEqual(snap_five["unread_count"], 1)

    def test_map_html_memory_and_freshness_ui_structure_and_syntax(self):
        html = (serve.BASE / "map.html").read_text(encoding="utf-8")
        # Renamed link + existing owl icon + 3 sub-tabs + preserved Sanitizer separation
        for token in (
            'href="#settings/punisher">Память и свежесть</a>',
            'src="/notification-punisher.webp"',
            'id="fresh-nav-queue"',
            'id="fresh-nav-policies"',
            'id="fresh-nav-structure"',
            'id="fresh-check"',
            'id="fresh-progress-bar"',
            'id="fresh-policy-form"',
            'id="fresh-rule-form"',
            'id="fresh-overrides-list"',
            'id="punisher-auto"',
            'id="punisher-schedule"',
            'href="#settings/sanitizer">Санитайзер — место на диске</a>',
        ):
            self.assertIn(token, html, token)
        # Premature arch selectors must not appear in UI form inputs
        self.assertNotIn("fresh-rule-arch", html)

        # Asset served over loopback handler + JS syntax & behavioral check under Node.js
        st, js_bytes = self.request("GET", "/assets/freshness.js")
        self.assertEqual(st, 200)
        self.assertIn(b"function renderFreshQueue", js_bytes)
        self.assertIn('<script defer src="/assets/freshness.js"></script>', html)

        import shutil
        if shutil.which("node"):
            for asset in ("freshness.js", "rules.js", "core.js"):
                res = subprocess.run(
                    [shutil.which("node"), "--check", str(serve.BASE / "map_assets" / asset)],
                    capture_output=True, text=True,
                )
                self.assertEqual(res.returncode, 0, f"{asset}: {res.stderr}")

            # Real backend payload + behavioral DOM tests for freshness.js and rules.js
            with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
                freshness_ops.policy_set(conn, memory, scope="workspace", mixed_mode="git_and_calendar", notify_threshold=5)
                freshness_ops.rule_add(conn, memory, "r1", scope="workspace", mode="calendar", ttl_days=45, kinds=["decision"])
            st_real, real_status_payload = self.request("GET", "/api/freshness/status", key=self.secret, store=self.store)
            self.assertEqual(st_real, 200)

            js_src = (serve.BASE / "map_assets" / "freshness.js").read_text(encoding="utf-8")
            script = (
                "const REAL_STATUS = " + json.dumps(real_status_payload) + ";\n"
                + r"""
const assert = require('node:assert/strict');
const elems = new Map();
let ruleFormResets = 0;
function makeEl(tag, cls = '', text = '') {
  const el = {
    tagName: tag.toUpperCase(), className: cls, textContent: text, value: '', checked: false,
    disabled: false, hidden: false, open: false, title: '', attrs: {}, children: [], listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    trigger(ev, arg = { preventDefault() {}, target: this }) {
      const fns = this.listeners[ev] || [];
      return fns.map(fn => fn(arg));
    },
    append(...xs) { this.children.push(...xs); },
    replaceChildren(...xs) { this.children = [...xs]; },
    get childElementCount() { return this.children.length; },
    focus() {}, select() {},
    reset() { if (this === $('fresh-rule-form')) ruleFormResets++; },
  };
  return el;
}
const $ = id => { if (!elems.has(id)) elems.set(id, makeEl('div')); return elems.get(id); };
const make = (t, c = '', txt = '') => makeEl(t, c, txt);
const list = v => Array.isArray(v) ? v : [];
const document = { createElement: t => makeEl(t) };
function Option(text, value) { return { text, value }; }
const location = { hash: '#settings/punisher', href: 'http://127.0.0.1:8765/#settings/punisher', search: '' };
const history = { state: null, replaceState(_s, _t, u) { location.href = u.href; location.search = u.search; } };
const state = { mapStore: ['-w', 'demo'], nodeMap: new Map(), edgeMap: new Map() };
const editMapCommand = () => 'richi map';
const RULE_HEADER = 'X-Richi-Map-Secret';
let ruleSecret = '', ruleKeyVersion = 1, mapStoreChanged = false, failNextChange = false;
let delayedReadDeferred = null;
const inPunisher = () => location.hash === '#settings/punisher';
const setMode = () => {}, focusNode = () => {}, selectNode = () => {}, selectEdge = () => {}, openGit = () => {};
const reconnectPunisher = () => {}, editKeyProblem = () => '';
const sent = [];
const readMapData = async url => {
  if (typeof url === 'string' && url.includes('project=deleted-proj')) {
    const err = new Error('Unknown project: deleted-proj');
    err.status = 400;
    err.code = 'invalid_request';
    throw err;
  }
  if (delayedReadDeferred) {
    return await delayedReadDeferred.promise;
  }
  return { ...REAL_STATUS, editing: true, page: 1 };
};
const sendMapChange = async (url, body) => {
  sent.push([url, body]);
  if (failNextChange) {
    failNextChange = false;
    const err = new Error('ttl_days cannot be set when mode is git_only');
    err.code = 'invalid_request';
    throw err;
  }
  return { ...REAL_STATUS, editing: true, page: 1 };
};
const navigator = { clipboard: { writeText: async () => {} } };
""" + js_src + r"""
function findNodes(node, pred, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (pred(node)) out.push(node);
  for (const ch of (node.children || [])) findNodes(ch, pred, out);
  return out;
}
const findButtons = node => findNodes(node, n => n.tagName === 'BUTTON');

(async () => {
  freshStore = 'store123';
  // 1. Real backend payload renders mixed_git_and_external='git_and_calendar' and rule.policy.mode='calendar (45 дн.)'
  renderFreshness({ ...REAL_STATUS, editing: false });
  assert.equal($('fresh-access').hidden, false);
  assert.equal($('fresh-pol-mixed').value, 'git_and_calendar');
  const ruleCells = findNodes($('fresh-rules-list'), n => n.tagName === 'TD').map(n => n.textContent);
  assert.ok(ruleCells.includes('calendar (45 дн.)'), JSON.stringify(ruleCells));
  assert.ok(!ruleCells.includes('undefined'), JSON.stringify(ruleCells));

  // 2. Editing mode: submitting workspace policy form preserves git_and_calendar (no clobber to git_only)
  ruleSecret = 'secret123';
  renderFreshness({ ...REAL_STATUS, editing: true });
  $('fresh-pol-threshold').value = '3';
  $('fresh-policy-form').trigger('submit');
  await new Promise(r => setTimeout(r, 10));
  const polCall = sent.find(([u]) => u === '/api/freshness/policy');
  assert.ok(polCall);
  assert.equal(polCall[1].mixed_mode, 'git_and_calendar');
  assert.equal(polCall[1].notify_threshold, 3);

  // 3. Rule form error (400) does NOT reset typed user inputs; 200 OK DOES reset
  $('fresh-rule-id').value = 'bad-rule';
  $('fresh-rule-mode').value = 'git_only';
  $('fresh-rule-ttl').value = '30';
  $('fresh-rule-paths').value = 'src/*.py';
  failNextChange = true;
  await Promise.all($('fresh-rule-form').trigger('submit'));
  assert.equal(ruleFormResets, 0);
  assert.equal($('fresh-rule-id').value, 'bad-rule');
  $('fresh-rule-ttl').value = '';
  await Promise.all($('fresh-rule-form').trigger('submit'));
  assert.equal(ruleFormResets, 1);

  // 4. Inline confirm_reanchor blocks empty reason (kills M-11) and sends when reason provided
  const reanchorSample = {
    ...REAL_STATUS,
    editing: true,
    page: 2,
    total_items: 5,
    limit: 5,
    items: [{
      ref: 'entry:reanc', family: 'entry', kind: 'decision', title: 'Drifted card',
      updated_at: '2026-10-01T00:00:00Z', expected_updated_at: '2026-10-01T00:00:00Z',
      bucket: 'git_drift', large_diff: false, project_ids: ['demo'],
      freshness: { class: 'code_git', policy_source: 'builtin', age_days: 5, ttl_days: null },
      git_details: [{ source_index: 1, path: 'a.py', status: 'changed', repo_id: 'demo', captured_commit: 'abc' }],
      allowed_actions: ['show_diff', 'confirm_reanchor', 'handoff'],
    }],
  };
  freshPage = 2;
  renderFreshness(reanchorSample);
  // Page 2 with total_items=5 clamps freshPage back to 1!
  assert.equal(freshPage, 1);
  const card = $('fresh-items').children[0];
  const openReanc = findButtons(card).find(b => b.textContent.includes('перепривязать Git'));
  openReanc.trigger('click');
  const confirmReanc = findButtons(card).find(b => b.textContent === 'Подтвердить перепривязку');
  const beforeLen = sent.length;
  confirmReanc.trigger('click');
  assert.equal(sent.length, beforeLen);
  const inp = findNodes(card, n => n.tagName === 'INPUT' && n.placeholder)[0];
  inp.value = 'Verified comment change';
  confirmReanc.trigger('click');
  await new Promise(r => setTimeout(r, 10));
  assert.equal(sent[sent.length - 1][0], '/api/freshness/action');
  assert.equal(sent[sent.length - 1][1].action, 'confirm_reanchor');
  assert.equal(sent[sent.length - 1][1].reason, 'Verified comment change');

  // 5. syncCodeDaysInputState preserves empty code_git.ttl_days (placeholder=120, clear_code_git_days=true, never 180)
  const inheritedSample = {
    ...REAL_STATUS,
    editing: true,
    policy: {
      ...REAL_STATUS.policy,
      workspace_policy: {
        scope: 'workspace',
        defaults: {
          code_git: { mode: 'git_and_calendar', ttl_days: null },
          external: { mode: 'calendar', ttl_days: 90 },
          hypothesis_quarantine: { mode: 'calendar', ttl_days: 14 },
          living_confirmed: { mode: 'calendar', ttl_days: 120 },
        },
        mixed_git_and_external: 'git_and_calendar',
        notify_threshold: 5,
        notify_on_decision_git_drift: true,
      },
    },
  };
  freshPolicyScope = '';
  renderFreshness(inheritedSample);
  assert.equal($('fresh-pol-code-days').value, '');
  assert.equal($('fresh-pol-code-days').placeholder, '120');
  $('fresh-policy-form').trigger('submit');
  await new Promise(r => setTimeout(r, 10));
  const lastPol = sent[sent.length - 1][1];
  assert.equal(lastPol.code_git_days, null);
  assert.equal(lastPol.clear_code_git_days, true);

  // 6. syncFreshUrl omits non-ASCII k_project from URL query; loadFreshness recovers from deleted k_project=deleted-proj
  freshProject = 'проект-кириллица';
  syncFreshUrl();
  assert.ok(!location.search.includes('k_project'), location.search);
  freshProject = 'deleted-proj';
  syncFreshUrl();
  assert.ok(location.search.includes('k_project=deleted-proj'), location.search);
  await loadFreshness(true);
  assert.equal(freshProject, '');
  assert.ok(!location.search.includes('k_project'), location.search);

  // 7. connectFreshness on unchanged maintenance_store_key does NOT clobber freshPolicyScope
  freshPolicyScope = 'demo';
  connectFreshness({ maintenance_store_key: 'store123' });
  assert.equal(freshPolicyScope, 'demo');

  // 8. Stale in-flight loadFreshness does NOT overwrite a newer runFreshAction response, and arch-zone rules show selector
  let resolveSlow;
  delayedReadDeferred = { promise: new Promise(r => { resolveSlow = r; }) };
  const slowLoad = loadFreshness(true);
  delayedReadDeferred = null;
  await runFreshAction({ action: 'snooze', ref: 'entry:test', days: 7 }, 'Отложено.');
  const freshAfterAct = {
    ...REAL_STATUS,
    editing: true,
    summary: { ...REAL_STATUS.summary, snoozed: 77 },
    policy: {
      ...REAL_STATUS.policy,
      rules: [{
        id: 'arch-only', scope: 'workspace', project_id: null, priority: 0,
        match: { path_globs: [], kinds: [], source_types: [], arch_node_ids: [], arch_zones: ['core'] },
        policy: { mode: 'pinned', ttl_days: null, git_trigger: null },
        waiting_for_arch_index: true,
        updated_at: '2026-12-05T00:00:00Z',
      }],
    },
  };
  freshData = freshAfterAct;
  renderFreshness(freshAfterAct);
  resolveSlow({ ...REAL_STATUS, editing: true, summary: { ...REAL_STATUS.summary, snoozed: 0 } });
  await slowLoad;
  assert.equal(freshData.summary.snoozed, 77);
  const archCells = findNodes($('fresh-rules-list'), n => n.tagName === 'TD').map(n => n.textContent);
  assert.ok(archCells.some(t => t.includes('arch-зоны (резерв): core')), JSON.stringify(archCells));
})().catch(err => { console.error(err); process.exit(1); });
"""
            )
            res = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_threshold_zero_signature_stability_hybrid_dedup_busy_and_symlink_error(self):
        import threading

        # 0. Real CLI artifact put creates entity:artifact:* that is exempt (not unverified) in status & map_report
        parser = memory.parser()
        art_path = self.root / "spec.md"
        art_path.write_text("# Spec\n", encoding="utf-8")
        memory.run(parser.parse_args([
            "--db", str(self.db), "artifact", "put", str(art_path),
            "--id", "spec-doc", "--type", "report", "--project", "demo",
            "--base", "0", "--title", "Spec Doc", "--request-id", "req-art-map",
        ]), parser)
        st_art, status_art = self.request("GET", "/api/freshness/status", key=self.secret, store=self.store)
        self.assertEqual(st_art, 200)
        self.assertEqual(status_art["summary"]["unverified"], 0)

        # 1. notify_threshold=0 disables threshold alerts completely (kills M-10)
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            freshness_ops.policy_set(conn, memory, scope="workspace", notify_threshold=0, notify_on_decision_git_drift=False)
        with closing(memory.connect(self.db)) as conn:
            rep0 = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-05")
        self.assertFalse(rep0["freshness_summary"]["should_notify"])

        # 2. Read structural finding is NOT re-opened when 1 card ages below threshold=5
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            freshness_ops.policy_set(conn, memory, scope="workspace", notify_threshold=5, notify_on_decision_git_drift=True)
            conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('struct-no-src', 'fact', 'No Src', 'Body', 'confirmed', '[]', '[]', '[]', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', '2026-12-01')"
            )
        with closing(memory.connect(self.db)) as conn:
            rep1 = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-05")
        snap1 = notifications.record_punisher(self.settings, rep1, api=memory)
        nid = [n for n in snap1["active"] if n["source"] == "punisher"][0]["id"]
        notifications.mark_read(self.settings, notification_ids=[nid], expected_store_key=snap1["store_key"], api=memory)
        snap_read = notifications.list_notifications(self.settings, api=memory)
        self.assertIsNotNone([n for n in snap_read["active"] if n["id"] == nid][0]["read_at"])

        # Add 1 aging external card (< threshold 5): notification_signature stays identical, read_at preserved!
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {
                "id": "below-thresh-1", "kind": "fact", "title": "Old web", "summary": "Distinct external web summary",
                "knowledge_state": "confirmed", "verified_at": "2026-01-01",
                "sources": [{"reference": "https://example.invalid/w1", "type": "web_page"}],
                "project_ids": ["demo"],
            })
        with closing(memory.connect(self.db)) as conn:
            rep2 = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-06")
        self.assertEqual(rep2["notification_signature"], rep1["notification_signature"])
        snap2 = notifications.record_punisher(self.settings, rep2, api=memory)
        self.assertIsNotNone([n for n in snap2["active"] if n["id"] == nid][0]["read_at"])

        # 3. Hybrid stale + git_drift card is counted ONCE in punisher.map_report freshness_summary
        src_svc = self._capture_source("service.py")
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            freshness_ops.policy_set(conn, memory, scope="workspace", mixed_mode="git_and_calendar")
            memory.entry_put(conn, {
                "id": "hyb-one", "kind": "fact", "title": "Hybrid", "summary": "Distinct hybrid card summary",
                "knowledge_state": "confirmed", "verified_at": "2025-01-01",
                "sources": [src_svc, {"reference": "https://example.invalid/hyb", "type": "web_page"}],
                "project_ids": ["demo"],
            })
        (self.repo / "service.py").write_text("VALUE = 999\n", encoding="utf-8")
        _git(self.repo, "add", "service.py")
        _git(self.repo, "commit", "-q", "-m", "drift service")
        with closing(memory.connect(self.db)) as conn:
            freshness_ops.scan_git_drift(conn, memory, self.db, save=True)
            rep_hyb = punisher.map_report(conn, memory, database=self.db, as_of="2026-12-06")
        # 2 aging/drift cards total: below-thresh-1 (stale=1) + hyb-one (git_drift=1, NOT double-counted in stale!)
        self.assertEqual(rep_hyb["freshness_summary"]["git_drift"], 1)
        self.assertEqual(rep_hyb["freshness_summary"]["stale"], 1)
        self.assertEqual(rep_hyb["freshness_summary"]["total"], 2)

        # 4. Held lock returns 503 busy, and symlink target on confirm_reanchor returns 503 git_unavailable (not 500!)
        held_lock = threading.Lock()
        held_lock.acquire()
        try:
            st_busy, body_busy = freshness_ops.map_freshness_request(
                "check", api=memory, settings=self.settings, database=self.db,
                workspace=self.settings.workspace, store_key=self.store, expected_store=self.store,
                body={}, editing=True, lock=held_lock,
            )
            self.assertEqual(st_busy, 503)
            self.assertEqual(body_busy["code"], "busy")
        finally:
            held_lock.release()

        (self.repo / "service.py").unlink()
        (self.repo / "service.py").symlink_to("obsolete.py")
        _git(self.repo, "add", "service.py")
        _git(self.repo, "commit", "-q", "-m", "replace service.py with symlink")
        with closing(memory.connect(self.db)) as conn:
            hyb_rec = memory.entry_get(conn, "hyb-one")
        st_sym, body_sym = self.request(
            "POST", "/api/freshness/action",
            {"action": "confirm_reanchor", "ref": "entry:hyb-one", "expected_updated_at": hyb_rec["updated_at"], "reason": "test"},
            key=self.secret, store=self.store,
        )
        self.assertEqual(st_sym, 503)
        self.assertEqual(body_sym["code"], "git_unavailable")

        # 5. POST /api/freshness/check refreshes serve.py cached GET /api/punisher?cached=1 immediately
        st_chk, _ = self.request("POST", "/api/freshness/check", {}, key=self.secret, store=self.store)
        self.assertEqual(st_chk, 200)
        st_pun, pun_payload = self.request("GET", "/api/punisher?cached=1")
        self.assertEqual(st_pun, 200)
        self.assertIsNotNone(pun_payload["report"])
        self.assertIn("notification_signature", pun_payload["report"])

        # 6. Malformed rule-remove id=None and OverflowError view_page=1e400 return 400 (never 500!),
        #    cross-project status preserves all project rules, and clear_code_git_days clears custom TTL
        st_bad_rm, err_bad_rm = self.request(
            "POST", "/api/freshness/policy", {"op": "rule-remove"}, key=self.secret, store=self.store,
        )
        self.assertEqual((st_bad_rm, err_bad_rm["code"]), (400, "invalid_request"))
        st_inf, _ = self.request(
            "POST", "/api/freshness/policy",
            {"op": "set", "scope": "workspace", "code_git_mode": "git_and_calendar", "code_git_days": 55, "view_page": float("inf")},
            key=self.secret, store=self.store,
        )
        self.assertEqual(st_inf, 200)
        st_clr, clr_res = self.request(
            "POST", "/api/freshness/policy",
            {"op": "set", "scope": "workspace", "code_git_mode": "git_and_calendar", "clear_code_git_days": True},
            key=self.secret, store=self.store,
        )
        self.assertEqual(st_clr, 200)
        self.assertIsNone(clr_res["policy"]["workspace_policy"]["defaults"]["code_git"]["ttl_days"])

        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            memory.project_put(conn, {"id": "other-proj", "name": "Other", "description": "Second"})
            freshness_ops.rule_add(conn, memory, "other-rule", scope="project", project="other-proj",
                                   mode="pinned", kinds=["decision"])
        st_filtered, view_filtered = self.request("GET", "/api/freshness/status?project=demo", key=self.secret, store=self.store)
        self.assertEqual(st_filtered, 200)
        self.assertIn("other-rule", [r["id"] for r in view_filtered["policy"]["rules"]])

        # 7. Unverified card that also gets git_drift preserves structural_actionable when should_notify=False,
        #    and deduplicates overlap to actionable_count == 1 when should_notify=True
        unv_db = self.root / "unv_overlap.sqlite3"
        unv_repo = self.root / "unv_repo"
        unv_repo.mkdir()
        _git(unv_repo, "init", "-b", "main")
        (unv_repo / "service.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(unv_repo, "add", "service.py")
        _git(unv_repo, "commit", "-m", "init unv")
        memory.run(parser.parse_args(["--db", str(unv_db), "init"]), parser)
        with closing(memory.connect(unv_db)) as uconn:
            with memory.transaction(uconn, write=True):
                memory.project_put(uconn, {"id": "up", "name": "UP", "repo_path": str(unv_repo), "description": "UP"})
                freshness_ops.policy_set(uconn, memory, scope="workspace", notify_threshold=5, notify_on_decision_git_drift=True)
            s_unv = git_evidence.capture(unv_repo, "up", "service.py", revision="HEAD", worktree=False)
            with memory.transaction(uconn, write=True):
                uconn.execute(
                    "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                    "VALUES ('unv-fact', 'fact', 'Unv Fact', 'Unv body', 'confirmed', ?, '[]', '[]', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z', NULL)",
                    (json.dumps([s_unv]),),
                )
                uconn.execute("INSERT INTO entry_projects(entry_id, project_id) VALUES ('unv-fact', 'up')")
            (unv_repo / "service.py").write_text("VALUE = 42\n", encoding="utf-8")
            _git(unv_repo, "add", "service.py")
            _git(unv_repo, "commit", "-q", "-m", "drift unv")
            freshness_ops.scan_git_drift(uconn, memory, unv_db, save=True)
            rep_unv_fact = punisher.map_report(uconn, memory, database=unv_db, as_of="2026-12-05")
            self.assertFalse(rep_unv_fact["freshness_summary"]["should_notify"])
            self.assertEqual(rep_unv_fact["freshness_summary"]["structural_actionable"], 1)
            self.assertEqual(rep_unv_fact["freshness_summary"]["unverified_git_drift_overlap"], 1)

            unv_settings = resolve_settings(db=unv_db)
            snap_fact = notifications.record_punisher(unv_settings, rep_unv_fact, api=memory)
            active_fact = [n for n in snap_fact["active"] if n["source"] == "punisher"]
            self.assertEqual(len(active_fact), 1)
            self.assertEqual(active_fact[0]["details"]["actionable_count"], 1)

            # Promote kind to 'decision' so should_notify=True: still 1 unique card, never double-counted as 2!
            with memory.transaction(uconn, write=True):
                uconn.execute("UPDATE entries SET kind = 'decision' WHERE id = 'unv-fact'")
            rep_unv_dec = punisher.map_report(uconn, memory, database=unv_db, as_of="2026-12-05")
            self.assertTrue(rep_unv_dec["freshness_summary"]["should_notify"])
            snap_dec = notifications.record_punisher(unv_settings, rep_unv_dec, api=memory)
            active_dec = [n for n in snap_dec["active"] if n["source"] == "punisher"]
            self.assertEqual(active_dec[0]["details"]["actionable_count"], 1)
            self.assertNotIn("структура:", active_dec[0]["message"])


if __name__ == "__main__":
    unittest.main()
