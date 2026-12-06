"""Map HTTP API, sidecar cache and quiet notification tests for conditional TTL."""

from contextlib import closing
from datetime import date, timedelta
from email.message import Message
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from cli_environment import isolate_cli
from richi import freshness, freshness_ops, graph, map_access, memory, notifications, punisher, serve, tracker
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
        old_date = (date.today() - timedelta(days=250)).isoformat()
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
        today = date.today().isoformat()
        old_date = (date.today() - timedelta(days=250)).isoformat()
        hyp_date = (date.today() - timedelta(days=30)).isoformat()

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
        old_date = (date.today() - timedelta(days=250)).isoformat()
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
        self._put_entry("decision:core", kind="decision", verified_at=date.today().isoformat(), sources=[src])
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

            # Behavioral DOM test for freshness.js (tabs, read-only vs edit, deleted reanchor, large_diff CTA)
            js_src = (serve.BASE / "map_assets" / "freshness.js").read_text(encoding="utf-8")
            script = r"""
const assert = require('node:assert/strict');
const elems = new Map();
function makeEl(tag, cls = '', text = '') {
  const el = {
    tagName: tag.toUpperCase(), className: cls, textContent: text, value: '', checked: false,
    disabled: false, hidden: false, open: false, title: '', attrs: {}, children: [], listeners: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    append(...xs) { this.children.push(...xs); },
    replaceChildren(...xs) { this.children = [...xs]; },
    get childElementCount() { return this.children.length; },
    focus() {}, select() {}, reset() {},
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
let ruleSecret = '', ruleKeyVersion = 1, mapStoreChanged = false;
const inPunisher = () => location.hash === '#settings/punisher';
const setMode = () => {}, focusNode = () => {}, selectNode = () => {}, selectEdge = () => {}, openGit = () => {};
const reconnectPunisher = () => {}, editKeyProblem = () => '';
const sent = [];
const readMapData = async () => ({ state: 'idle' });
const sendMapChange = async (url, body) => { sent.push([url, body]); return { prompt: 'PROMPT', count: 1 }; };
const navigator = { clipboard: { writeText: async () => {} } };
""" + js_src + r"""
function findButtons(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (node.tagName === 'BUTTON') out.push(node);
  for (const ch of (node.children || [])) findButtons(ch, out);
  return out;
}
const sampleData = {
  as_of: '2026-12-06',
  editing: false,
  projects: [{ id: 'demo', name: 'Demo' }],
  summary: { git_drift: 1, ttl_expired: 1, hypothesis_quarantine: 0, unverified: 0, pinned: 0, actionable: 2 },
  total_items: 2,
  limit: 5,
  items: [
    {
      ref: 'entry:del', family: 'entry', kind: 'fact', title: 'Deleted file card',
      updated_at: '2026-10-01T00:00:00Z', expected_updated_at: '2026-10-01T00:00:00Z',
      bucket: 'git_drift', large_diff: true, project_ids: ['demo'],
      freshness: { class: 'code_git', policy_source: 'default', age_days: 5, ttl_days: null },
      git_details: [{ source_index: 1, path: 'old.py', status: 'deleted', repo_id: 'demo', captured_commit: 'abc' }],
      allowed_actions: ['confirm', 'pin', 'handoff'],
    },
    {
      ref: 'entry:hyp', family: 'entry', kind: 'note', title: 'Draft hyp',
      updated_at: '2026-10-01T00:00:00Z', expected_updated_at: '2026-10-01T00:00:00Z',
      bucket: 'hypothesis_quarantine', large_diff: false, project_ids: ['demo'],
      freshness: { class: 'hypothesis_quarantine', policy_source: 'default', age_days: 20, ttl_days: 14 },
      git_details: [],
      allowed_actions: ['confirm', 'archive_hypothesis', 'handoff'],
    },
  ],
  policy: { effective: { defaults: {}, mixed_mode: 'git_only', notify_threshold: 5, notify_on_decision_git_drift: true }, rules: [], overrides: [] },
  invalid_policies: [], unsupported_policies: [],
};
freshStore = 'store123';
// Read-only mode: check & policy forms disabled, handoff still enabled
renderFreshness(sampleData);
assert.equal($('fresh-access').hidden, false);
assert.equal($('fresh-check').disabled, true);
assert.equal($('fresh-policy-fields').disabled, true);
const cardsRo = $('fresh-items').children;
assert.equal(cardsRo.length, 2);
const btns0 = findButtons(cardsRo[0]);
const reanchorDisabled = btns0.find(b => b.textContent.includes('файл удалён'));
assert.ok(reanchorDisabled && reanchorDisabled.disabled);
const chatBtn0 = btns0.find(b => b.textContent === 'В сервисный чат');
assert.ok(chatBtn0 && chatBtn0.className.includes('primary') && !chatBtn0.disabled);
const confirmRo = btns0.find(b => b.textContent === 'Актуально');
assert.equal(confirmRo.disabled, true);
const btns1 = findButtons(cardsRo[1]);
assert.ok(btns1.some(b => b.textContent.includes('Архивировать')));
assert.ok(!btns0.some(b => b.textContent.includes('Архивировать')));

// Editing mode enables buttons and tabs update URL
ruleSecret = 'secret123';
renderFreshness({ ...sampleData, editing: true });
assert.equal($('fresh-access').hidden, true);
assert.equal($('fresh-check').disabled, false);
assert.equal($('fresh-policy-fields').disabled, false);
showFreshTab('policies');
assert.equal($('fresh-view-policies').hidden, false);
assert.equal($('fresh-view-queue').hidden, true);
assert.match(location.search, /k_tab=policies/);
"""
            res = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
