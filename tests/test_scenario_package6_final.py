"""Package 6 full-branch regression & mutation-killing tests (P6-CRIT-01..06, M02, M11, M20, M21)."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from cli_environment import cli_environment
from richi import graph, memory


class ScenarioPackage6FinalTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="richi-pkg6-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.env = cli_environment(self.root)
        self._env_patch = mock.patch.dict(os.environ, self.env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.db = self.root / "store.sqlite3"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.repo, check=True)
        (self.repo / "src").mkdir()
        (self.repo / "src" / "auth.py").write_text(
            "def check(token, dev_bypass=False):\n"
            "    if dev_bypass:\n"
            "        return True\n"
            "    if len(token) < 4:\n"
            "        return False\n"
            "    return True\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
        self.head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

    def cli(self, *args, stdin_text=None, chat=None, ok=True, db=None):
        argv = ["--compact-json", "--db", str(db or self.db)]
        if chat:
            argv.extend(["--chat", chat])
        argv.extend(map(str, args))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin_text or "")), redirect_stdout(out), redirect_stderr(err):
            rc = memory.main(argv)
        raw = out.getvalue() if rc == 0 else err.getvalue()
        if ok:
            self.assertEqual(rc, 0, f"CLI failed ({rc}): {raw}")
        else:
            self.assertNotEqual(rc, 0, f"CLI unexpectedly succeeded: {raw}")
        return json.loads(raw)

    def test_p6_crit_01_memory_record_isolates_unverified_or_skipped_gate_writes_from_confirmed_entry(self):
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc")
        human_vdate = "2026-06-01T10:00:00Z"
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "decision:human-canon", "kind": "decision", "title": "Human Verified Canon",
            "summary": "Keep HMAC check enabled.", "project_ids": ["svc"],
            "knowledge_state": "confirmed", "verified_at": human_vdate,
            "sources": [{"reference": "docs/security.md"}],
        }))

        gated_def = {
            "format": "richi-scenario", "format_version": 1, "id": "gated-canon", "title": "Gated Canon",
            "steps": [
                {"id": "draft", "type": "instruction", "params": {"text": "Draft proposal"}},
                {"id": "approve", "type": "gate", "needs": ["draft"], "params": {"question": "Approve?"}},
                {
                    "id": "rec", "type": "memory.record", "needs": ["approve"],
                    "params": {
                        "kind": "decision", "entry_id": "decision:human-canon",
                        "title": "Updated Canon", "summary": "{{steps.draft.summary}}",
                        "knowledge_state": "confirmed", "verified_by": "approve",
                    },
                },
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "project", "project": "svc", "definition": gated_def,
        }))

        # 1. Skipped gate -> downgrades to hypothesis AND isolates away from decision:human-canon!
        r_skip = self.cli("--project-path", str(self.repo), "scenario", "run", "gated-canon", chat="claude:c1")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r_skip, "--claim", chat="claude:c1")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_skip, "draft", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "DISABLE_HMAC_UNAPPROVED_PAYLOAD"}),
            chat="claude:c1",
        )
        self.cli("--project-path", str(self.repo), "scenario", "skip", r_skip, "approve", "--reason", "not reviewed", chat="claude:c1")

        canon_after_skip = self.cli("entry", "get", "decision:human-canon")
        self.assertEqual(canon_after_skip["summary"], "Keep HMAC check enabled.")
        self.assertEqual(canon_after_skip["knowledge_state"], "confirmed")
        self.assertEqual(canon_after_skip["verified_at"], human_vdate)

        isolated_skip = self.cli("entry", "get", f"decision:scenario-{r_skip}-rec")
        self.assertEqual(isolated_skip["knowledge_state"], "hypothesis")
        self.assertIn("DISABLE_HMAC_UNAPPROVED_PAYLOAD", isolated_skip["summary"])

        # 2. Explicit hypothesis step targeting decision:human-canon -> ALSO isolated!
        hyp_def = {
            "format": "richi-scenario", "format_version": 1, "id": "hyp-canon", "title": "Hyp Canon",
            "steps": [{
                "id": "rec", "type": "memory.record",
                "params": {
                    "kind": "decision", "entry_id": "decision:human-canon",
                    "title": "Unverified", "summary": "UNVERIFIED_HYPOTHESIS_APPEND",
                    "knowledge_state": "hypothesis",
                },
            }],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "project", "project": "svc", "definition": hyp_def,
        }))
        r_hyp = self.cli("--project-path", str(self.repo), "scenario", "run", "hyp-canon", chat="claude:c1")["run_id"]
        self.assertEqual(self.cli("entry", "get", "decision:human-canon")["summary"], "Keep HMAC check enabled.")
        self.assertEqual(self.cli("entry", "get", f"decision:scenario-{r_hyp}-rec")["knowledge_state"], "hypothesis")

        # 3. Completed gate -> legitimately appends to decision:human-canon while preserving verified_at!
        r_ok = self.cli("--project-path", str(self.repo), "scenario", "run", "gated-canon", chat="claude:c1")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r_ok, "--claim", chat="claude:c1")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_ok, "draft", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Rotate HMAC keys every 90 days."}),
            chat="claude:c1",
        )
        self.cli("--project-path", str(self.repo), "scenario", "answer", r_ok, "approve", "yes", chat="claude:c1")
        canon_after_ok = self.cli("entry", "get", "decision:human-canon")
        self.assertIn("Rotate HMAC keys every 90 days.", canon_after_ok["summary"])
        self.assertEqual(canon_after_ok["verified_at"], human_vdate)

        # A completed gate supplies the verification time when promoting an existing hypothesis.
        original = self.cli("entry", "get", "decision:human-canon")
        draft = {key: value for key, value in original.items() if key not in ("created_at", "updated_at", "history")}
        draft.update(knowledge_state="hypothesis", verified_at=None, expected_updated_at=original["updated_at"])
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(draft))
        promoted_run = self.cli("--project-path", str(self.repo), "scenario", "run", "gated-canon", chat="claude:c1")["run_id"]
        self.cli("scenario", "next", promoted_run, "--claim", chat="claude:c1")
        self.cli("scenario", "report", promoted_run, "draft", "--json", "-", chat="claude:c1",
                 stdin_text=json.dumps({"status": "done", "summary": "Reviewed again"}))
        self.cli("scenario", "answer", promoted_run, "approve", "yes", chat="claude:c1")
        approved = next(step for step in self.cli("scenario", "status", promoted_run)["steps"] if step["id"] == "approve")
        promoted = self.cli("entry", "get", "decision:human-canon")
        self.assertEqual((promoted["knowledge_state"], promoted["verified_at"]), ("confirmed", approved["finished_at"]))

    def test_p6_crit_02_launcher_scenario_hook_unbound_chat_and_uninitialized_workspace_subprocess(self):
        richi_bin = Path(sys.executable).parent / "richi"
        repo_root = Path(__file__).resolve().parents[1]
        if richi_bin.exists():
            cmd_prefix = [str(richi_bin)]
        else:
            fixed_pkg = self.root / "fixed_pkg"
            ignored = shutil.ignore_patterns("__pycache__", "*.pyc")
            shutil.copytree(repo_root / "launcher" / "richi_launcher", fixed_pkg / "richi_launcher", ignore=ignored)
            shutil.copytree(repo_root / "src" / "richi", fixed_pkg / "richi", ignore=ignored)
            cmd_prefix = [
                sys.executable,
                "-I",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); from richi_launcher.cli import main; raise SystemExit(main(sys.argv[2:]))",
                str(fixed_pkg),
            ]

        sub_root = self.root / "launcher_sub"
        sub_root.mkdir()
        sub_env = cli_environment(sub_root)

        def run_sub(*args, extra_env=None):
            env = dict(sub_env)
            if extra_env:
                env.update(extra_env)
            return subprocess.run(cmd_prefix + list(args), env=env, capture_output=True, text=True, check=False)

        # 1. Uninitialized default workspace (no DB created yet) -> exit 0, clean JSON, zero files created
        for ev, fmt, expected in (
            ("stop", "claude", {}),
            ("stop", "cursor-v1", {}),
            ("session-start", "claude", {}),
            ("pre-compact", "claude", {}),
        ):
            res = run_sub("scenario", "hook", ev, "--agent", "claude", "--format", fmt)
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
            self.assertEqual(json.loads(res.stdout), expected)
            self.assertEqual(res.stderr, "")

        res_richi = run_sub("scenario", "hook", "stop", "--format", "richi")
        self.assertEqual(res_richi.returncode, 0, res_richi.stderr)
        self.assertEqual(json.loads(res_richi.stdout)["decision"], "allow")
        self.assertFalse(json.loads(res_richi.stdout)["enforced"])

        # 2. Unbound chat (even AFTER default workspace is initialized with an unclaimed run!) -> exit 0, ZERO leakage!
        self.assertEqual(run_sub("init").returncode, 0)
        self.assertEqual(run_sub("project", "add", str(self.repo), "--id", "svc").returncode, 0)
        self.assertEqual(run_sub("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast").returncode, 0)

        for extra_args in ((), ("--project-path", str(self.repo))):
            for ev in ("session-start", "stop", "pre-compact"):
                res_unb = run_sub(
                    *extra_args, "scenario", "hook", ev, "--agent", "claude", "--format", "claude",
                    extra_env={"RICHI_CHAT_ID": "claude:unbound-chat-99"},
                )
                self.assertEqual(res_unb.returncode, 0, res_unb.stderr or res_unb.stdout)
                self.assertEqual(json.loads(res_unb.stdout), {})
                self.assertEqual(res_unb.stderr, "")

            res_unb_richi = run_sub(
                *extra_args, "scenario", "hook", "session-start", "--format", "richi",
                extra_env={"RICHI_CHAT_ID": "claude:unbound-chat-99"},
            )
            self.assertEqual(res_unb_richi.returncode, 0, res_unb_richi.stderr)
            self.assertEqual(json.loads(res_unb_richi.stdout)["unclaimed_runs"], [])

        # Explicit workspace override on unbound chat STILL fails closed with chat_workspace_required!
        res_override = run_sub(
            "-w", "default", "scenario", "hook", "stop",
            extra_env={"RICHI_CHAT_ID": "claude:unbound-chat-99"},
        )
        self.assertEqual(res_override.returncode, 1)
        self.assertEqual(json.loads(res_override.stderr)["code"], "chat_workspace_required")

        # Invalid --max-continuations on unbound chat STILL fails with usage_error!
        res_bad_arg = run_sub(
            "scenario", "hook", "stop", "--max-continuations", "999",
            extra_env={"RICHI_CHAT_ID": "claude:unbound-chat-99"},
        )
        self.assertNotEqual(res_bad_arg.returncode, 0)
        self.assertEqual(json.loads(res_bad_arg.stderr)["code"], "usage_error")

    def test_p6_crit_03_eval_score_joint_matching_prevents_expected_bug_from_stealing_nearby_trap(self):
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc")
        case = {
            "id": "nearby-trap", "title": "Nearby Trap", "project_id": "svc",
            "base_rev": self.head_sha, "head_rev": self.head_sha,
            "expected_bugs": [{
                "id": "bug-bypass", "file": "src/auth.py", "line_range": [2, 3],
                "symbols": ["dev_bypass"], "description": "Dev bypass enabled",
            }],
            "known_traps": [{
                "id": "trap-null-len", "file": "src/auth.py", "line_range": [4, 5],
                "symbols": ["len"], "description": "Token length trap",
            }],
        }
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case))

        # Run 1: Agent misses line 2 completely and reports ONLY the trap on line 4
        ev1 = self.cli(
            "--project-path", str(self.repo), "scenario", "eval", "review", "--input", "depth=fast", "--case", "nearby-trap",
            chat="claude:c1",
        )["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", ev1, "--claim", chat="claude:c1")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", ev1, "fast_check", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Trap only",
                "data": {"findings": [{
                    "file": "src/auth.py", "line": 4, "severity": "P2",
                    "title": "Null token len", "evidence": "if len(token) < 4 fails on None",
                }]},
            }),
            chat="claude:c1",
        )
        self.cli("--project-path", str(self.repo), "scenario", "answer", ev1, "decision", "approve_as_is", chat="claude:c1")
        sc1 = self.cli("scenario", "eval", "review", "--case", "nearby-trap", "--score", ev1)["result"]
        self.assertEqual(sc1["recall"], 0.0)
        self.assertEqual(sc1["traps_triggered_count"], 1)
        self.assertEqual(sc1["detected"], [])
        self.assertEqual(sc1["traps_triggered"][0]["trap_id"], "trap-null-len")

        # Run 2: Agent reports BOTH the real bug on line 2 AND the trap on line 4
        ev2 = self.cli(
            "--project-path", str(self.repo), "scenario", "eval", "review", "--input", "depth=fast", "--case", "nearby-trap",
            chat="claude:c1",
        )["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", ev2, "--claim", chat="claude:c1")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", ev2, "fast_check", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "Both",
                "data": {"findings": [
                    {
                        "file": "src/auth.py", "line": 2, "severity": "P0",
                        "title": "dev_bypass backdoor", "evidence": "if dev_bypass returns True unconditionally",
                    },
                    {
                        "file": "src/auth.py", "line": 4, "severity": "P2",
                        "title": "Null token len", "evidence": "if len(token) < 4 fails on None",
                    },
                ]},
            }),
            chat="claude:c1",
        )
        self.cli("--project-path", str(self.repo), "scenario", "answer", ev2, "decision", "fix_blockers", chat="claude:c1")
        sc2 = self.cli("scenario", "eval", "review", "--case", "nearby-trap", "--score", ev2)["result"]
        self.assertEqual(sc2["recall"], 1.0)
        self.assertEqual(sc2["traps_triggered_count"], 1)

    def test_p6_crit_05_m02_partial_schema7_m11_signal_mix_and_p6_crit_06_unicode_digits(self):
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc")

        # 1. M02 killer: dropping ONLY scenario_steps or ONLY scenario_events on user_version=8 is detected!
        for missing_tbl in ("scenario_steps", "scenario_events"):
            partial_db = self.root / f"partial-{missing_tbl}.sqlite3"
            shutil.copy2(self.db, partial_db)
            with closing(sqlite3.connect(partial_db)) as conn:
                conn.execute(f"DROP TABLE {missing_tbl}")
                conn.commit()
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
                self.assertFalse(graph.has_artifact_layout(conn, 8), f"Missed missing {missing_tbl}")

        # 2. M11 killer: Review Hub signal_mix denominators use `labeled` (3), NOT `total_active` (4)!
        for fn in ("a.py", "b.py", "c.py", "d.py"):
            (self.repo / "src" / fn).write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "add 4 files"], cwd=self.repo, check=True)
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--input", "depth=fast", chat="claude:c1")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim", chat="claude:c1")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "fast_check", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "4 findings",
                "data": {"findings": [
                    {"file": "src/a.py", "line": 1, "severity": "P0", "title": "Bug one", "evidence": "Line 1 bug evidence"},
                    {"file": "src/b.py", "line": 1, "severity": "nit", "title": "Nit two", "evidence": "Line 1 nit evidence"},
                    {"file": "src/c.py", "line": 1, "severity": "P2", "title": "FP three", "evidence": "Line 1 fp evidence"},
                    {"file": "src/d.py", "line": 1, "severity": "P1", "title": "Unlabeled four", "evidence": "Line 1 unlabeled evidence"},
                ]},
            }),
            chat="claude:c1",
        )
        self.cli("--project-path", str(self.repo), "scenario", "answer", rid, "decision", "fix_blockers", chat="claude:c1")
        fids = [f["finding_id"] for f in self.cli("scenario", "status", rid, "--findings")["findings"]]
        self.cli("scenario", "feedback", rid, "--batch", "-", stdin_text=json.dumps([
            {"finding_id": fids[0], "verdict": "actionable_bug", "resolution": "fixed"},
            {"finding_id": fids[1], "verdict": "valid_nit", "resolution": "wont_fix"},
            {"finding_id": fids[2], "verdict": "false_positive", "resolution": "wont_fix"},
        ]))
        hub = self.cli("scenario", "review-hub", "--project", "svc")
        sm = hub["kpis"]["signal_mix"]
        self.assertEqual(sm["total_findings"], 4)
        self.assertEqual(sm["labeled_total"], 3)
        self.assertEqual(sm["unlabeled"], 1)
        self.assertEqual(sm["label_coverage"], 0.75)
        self.assertEqual(sm["actionable_share"], round(2 / 3, 4))
        self.assertEqual(sm["actionable_bug_share"], round(1 / 3, 4))
        self.assertFalse(sm["sufficient_sample"])

        # 3. P6-CRIT-06 killer: Unicode superscript digit '²' returns invalid_answer / usage_error, never uncaught ValueError!
        chk_def = {
            "format": "richi-scenario", "format_version": 1, "id": "chk-sup", "title": "Checklist Sup",
            "steps": [{"id": "c1", "type": "checklist", "params": {"items": [{"text": "One", "required": True}]}}],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "global", "definition": chk_def,
        }))
        rc_id = self.cli("scenario", "run", "chk-sup", chat="claude:c1")["run_id"]
        ans_err = self.cli("scenario", "answer", rc_id, "c1", "²", chat="claude:c1", ok=False)
        self.assertEqual(ans_err["code"], "invalid_answer")

        for bad_num_argv in (
            ("scenario", "hook", "stop", "--max-continuations", "²"),
            ("scenario", "stats", "--version", "²"),
            ("scenario", "log", "--entries", "²"),
            ("scenario", "pause", rc_id, "--expected-revision", "²"),
        ):
            err_u = self.cli(*bad_num_argv, ok=False)
            self.assertEqual(err_u["code"], "usage_error")

    def test_p6_crit_04_and_m20_m21_js_verified_by_interpolations_triage_rollback_and_kpi_sample(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        js_path = Path(memory.__file__).resolve().parent / "map_assets" / "scenarios.js"
        script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');

function mkEl(tag, cls='', txt='') {
  const listeners = {};
  const classSet = new Set(String(cls || '').split(/\s+/).filter(Boolean));
  const node = {
    nodeType: 1, tag, tagName: String(tag).toUpperCase(), className: cls, textContent: txt,
    value: '', checked: false, hidden: false, disabled: false,
    open: false, spellcheck: true, title: '', placeholder: '', type: '', draggable: false,
    style: {}, dataset: {}, children: [],
    get childNodes() { return this.children; },
    get options() { return this.children; },
    classList: {
      add(...c) { c.forEach(x => classSet.add(x)); },
      remove(...c) { c.forEach(x => classSet.delete(x)); },
      contains(x) { return classSet.has(x); },
      toggle(x, force) {
        const on = force === undefined ? !classSet.has(x) : Boolean(force);
        if (on) classSet.add(x); else classSet.delete(x);
        return on;
      },
    },
    append(...kids) {
      for (const k of kids) {
        if (k && k.nodeType === 11) this.children.push(...k.children);
        else this.children.push(k);
      }
    },
    appendChild(k) { this.append(k); return k; },
    replaceChildren(...kids) { this.children = []; this.append(...kids); },
    add(opt) { this.children.push(opt); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev, evObj={}) {
      const out = [];
      for (const fn of (listeners[ev] || [])) {
        out.push(fn(Object.assign({ preventDefault(){}, stopPropagation(){}, dataTransfer: { effectAllowed: '', setData(){} } }, evObj)));
      }
      return out;
    },
    setAttribute(k, v) { this['attr_' + k] = v; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    contains() { return false; },
    remove() {},
    showModal() {},
    close() {},
    focus() {},
  };
  return node;
}

const createdEls = [];
let failNextSend = false;
const domById = {
  'scenarios-content': mkEl('div'),
  'scenarios-panel': mkEl('section'),
  'data-note': mkEl('span'),
  'project-filter': null,
  'rule-scenarios-list': null,
};

const sandbox = {
  state: { mapStore: ['--workspace', 'w'], nodes: [], mode: 'scenarios' },
  rulesState: { editing: true },
  skillState: { skills: [], agents: [], loaded: true, loading: false },
  loadSkillsIfNeeded: () => {},
  knownAgentIds: () => ['claude', 'codex'],
  agentName: id => id,
  kindLabel: k => String(k || ''),
  editKeyProblem: () => '',
  changeFailure: err => err && err.message ? err.message : '',
  ruleFieldCount: 0,
  ruleSecret: 'sec-1',
  RULE_HEADER: 'X-Richi-Edit',
  window: { addEventListener() {}, getSelection() { return null; } },
  document: {
    createTextNode: s => ({ nodeType: 3, textContent: String(s), nodeValue: String(s) }),
    createDocumentFragment: () => { const f = mkEl('frag'); f.nodeType = 11; return f; },
    querySelector: () => mkEl('div'),
  },
  $: id => domById[id] || null,
  Option: function(label, val) { return { label, value: val }; },
  AbortController: function() { return { signal: {}, abort() {} }; },
  fetch: async () => ({ ok: true, status: 200, async json() { return { view: 'scenario-review-hub', runs_analyzed: 0, projects: [], kpis: {}, findings: [], fp_patterns: [], editing: true }; } }),
  sendMapChange: async () => {
    if (failNextSend) throw new Error('Simulated HTTP 500 failure');
    return { ok: true };
  },
  setMapEditing: () => {},
  renderRuleMode: () => {},
  renderProjectOptions: () => {},
  ruleMark: () => mkEl('span'),
  toolSection: (parent) => { const s = mkEl('section'); parent.append(s); return s; },
  toolWarning: () => {},
  announce: () => {},
  plural: (n, forms) => n + ' ' + forms[0],
  normalized: s => String(s || '').toLowerCase(),
  cut: (s, n) => String(s || '').slice(0, n),
  dateText: s => String(s || ''),
  ruleSlug: s => String(s || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, ''),
  ruleDialog: () => ({ dialog: mkEl('dialog'), body: mkEl('div'), foot: mkEl('div') }),
  ruleField: (lbl, ctrl) => { ctrl._fieldLabel = lbl; const d = mkEl('div'); d.append(ctrl); return d; },
  ruleCommandBox: () => (() => {}),
  make: (tag, cls, txt) => { const e = mkEl(tag, cls, txt); createdEls.push(e); return e; },
  makeSvg: (tag) => { const e = mkEl(tag); createdEls.push(e); return e; },
  list: x => Array.isArray(x) ? x : [],
  toolButton: (lbl, fn, cls) => {
    const b = mkEl('button', cls, lbl);
    if (fn) b.addEventListener('click', fn);
    createdEls.push(b);
    return b;
  },
  groupFor: () => '',
  titleFor: () => '',
  queueMicrotask, setTimeout: () => 1, clearTimeout: () => {},
  assert, console, Object, Array, String, Number, Boolean, Set, Map, RegExp, Math, JSON, Date, parseInt, parseFloat, isNaN, isFinite,
};

vm.runInNewContext(src, sandbox);

(async () => {
  // 1. P6-CRIT-04 + P6-ARCH-01: unverified step interpolation in memory.record with verified_by fails validate + lint + marks pill bad + hides Incoming insert button!
  const baseSpec = {
    format: 'richi-scenario', format_version: 1, id: 'spec-vb', title: 'Spec VB',
    inputs: { tok: { type: 'secret', title: 'Token', required: false } },
    steps: [
      { id: 'spec', type: 'instruction', title: 'Spec', needs: [], params: { text: 'Write spec' } },
      { id: 'approve_spec', type: 'gate', title: 'Approve', needs: ['spec'], params: { question: 'Ok?' } },
      { id: 'implement', type: 'instruction', title: 'Implement', needs: ['approve_spec'], params: { text: 'Implement' } },
      {
        id: 'record_decision', type: 'memory.record', title: 'Record', needs: ['implement'],
        params: {
          kind: 'decision', title: 'Spec {{steps.spec.summary}}',
          summary: '{{steps.approve_spec.comment}}', knowledge_state: 'confirmed', verified_by: 'approve_spec',
        },
      },
    ],
  };
  assert.strictEqual(vm.runInNewContext(`scenarioValidateDraft(${JSON.stringify(baseSpec)})`, sandbox), '');
  assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(baseSpec)}).ok`, sandbox), true);

  for (const [mutField, mutVal] of [
    ['summary', '{{steps.implement.summary}}'],
    ['title', 'Title {{steps.implement.summary}}'],
    ['entry_id', 'decision:{{steps.implement.summary}}'],
    ['tags', ['{{steps.implement.summary}}']],
  ]) {
    const bad = JSON.parse(JSON.stringify(baseSpec));
    bad.steps[3].params[mutField] = mutVal;
    assert.notStrictEqual(vm.runInNewContext(`scenarioValidateDraft(${JSON.stringify(bad)})`, sandbox), '', 'Expected validate fail on ' + mutField);
    assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(bad)}).ok`, sandbox), false, 'Expected lint fail on ' + mutField);
  }

  // Also check entry_id template validation without verified_by (secret / nonexistent step rejected in lint)
  const badEntryTpl = JSON.parse(JSON.stringify(baseSpec));
  delete badEntryTpl.steps[3].params.verified_by;
  badEntryTpl.steps[3].params.entry_id = 'decision:{{steps.nonexistent.summary}}';
  assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(badEntryTpl)}).ok`, sandbox), false);
  badEntryTpl.steps[3].params.entry_id = 'decision:{{inputs.tok}}';
  assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(badEntryTpl)}).ok`, sandbox), false);

  // Inspector UI: selecting `record_decision` (`needs: ['implement']`, `verified_by: 'approve_spec'`) MUST NOT render `+ Вставить` for `implement`, and marks unverified pill `.bad`!
  createdEls.length = 0;
  const specWithBadPill = JSON.parse(JSON.stringify(baseSpec));
  specWithBadPill.steps[3].params.summary = '{{steps.implement.summary}}';
  vm.runInNewContext(`
    scenariosState.data = {
      schema_version: 7,
      platform: { capabilities: { scenarios: true, review_hub: true }, domain_views: [{ id: 'review', title: 'Review', endpoint: '/api/scenarios/review', available: true }] },
      projects: [{ id: 'svc', name: 'Svc', repo_path: '/repo' }],
      scenarios: [], builtin_templates: [], runs: [], log: [],
    };
    scenariosState.subtab = 'definitions';
    scenariosState.viewMode = 'list';
    scenariosState.selectedStepId = 'record_decision';
    scenariosState.editing = {
      mode: 'update', scope: 'project', project_id: 'svc', baselineScope: 'project', baselineProject: 'svc',
      expected_updated_at: '2026-01-01T00:00:00Z', dirty: false, undoStack: [],
      baseline: ${JSON.stringify(specWithBadPill)},
      draft: ${JSON.stringify(specWithBadPill)},
    };
    renderScenarios();
  `, sandbox);
  const incomingBtns = createdEls.filter(e => String(e.className || '').includes('scn-incoming-btn'));
  assert.strictEqual(incomingBtns.length, 0, 'Unverified direct dependency implement must not offer + Вставить button');
  const badPills = createdEls.filter(e => String(e.className || '').includes('scn-inline-pill') && e.classList.contains('bad'));
  assert.ok(badPills.length >= 1, 'Expected inline pill for unverified step implement to carry .bad class');

  // Changing the reviewer updates eligible reports while preserving an incompatible selection.
  const field = label => createdEls.filter(e => e._fieldLabel === label).pop();
  const evidence = () => field('Отчёт с артефактами и замерами');
  const setReviewer = value => {
    const reviewer = field('Проверяющий шаг-предок (verified_by)');
    reviewer.value = value;
    reviewer.trigger('change');
  };
  assert.deepStrictEqual(evidence().options.map(o => o.value), ['', 'spec']);
  setReviewer('');
  assert.deepStrictEqual(evidence().options.map(o => o.value), ['', 'spec', 'implement']);
  setReviewer('approve_spec');
  assert.deepStrictEqual(evidence().options.map(o => o.value), ['', 'spec']);
  setReviewer('');
  evidence().value = 'implement';
  evidence().trigger('change');
  setReviewer('approve_spec');
  assert.strictEqual(evidence().value, 'implement');
  assert.ok(evidence().options.find(o => o.value === 'implement').label.includes('вне зависимостей'));
  setReviewer('');
  assert.strictEqual(evidence().value, 'implement');
  assert.strictEqual(evidence().options.find(o => o.value === 'implement').label, 'Implement');

  // 2. M21 killer: KPI tone class (`tone-good`) is suppressed when `sufficient_sample === false` (< 15 labeled) and applied when `sufficient_sample === true`!
  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.editing = null;
    scenariosState.subtab = 'review';
    scenariosState.reviewProject = 'svc';
    scenariosState.scope = 'project:svc';
    scenariosState.reviewData = {
      runs_analyzed: 2,
      projects: [{ id: 'svc', name: 'Svc' }],
      kpis: {
        signal_mix: { actionable_bugs: 4, valid_nits: 0, false_positives: 0, unlabeled: 1, labeled_total: 4, total_findings: 5, actionable_share: 1.0, sufficient_sample: false },
        open_blockers: { p0: 1, p1: 0, total: 1, likely_fixed: 0 },
        disprove_yield: { candidates: 0, disproved: 0, survived: 0, disprove_rate: null },
        fp_health: { total: 0, fresh: 0, stale: 0 },
        step_signal_table: [],
      },
      findings: [{ run_id: 'r1', finding_id: 'f:111111111111', severity: 'P0', status: 'confirmed', verdict: null, resolution: 'open', file: 'a.py', line: 1, title: 'Bug', evidence: 'Ev' }],
      fp_patterns: [],
    };
    renderScenarios();
  `, sandbox);
  const statCardsSmall = createdEls.filter(e => String(e.className || '').includes('scn-stat-card'));
  assert.strictEqual(statCardsSmall[0].classList.contains('tone-good'), false, 'Small sample (<15) must not get tone-good');

  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.reviewData.kpis.signal_mix.labeled_total = 15;
    scenariosState.reviewData.kpis.signal_mix.sufficient_sample = true;
    renderScenarios();
  `, sandbox);
  const statCardsLarge = createdEls.filter(e => String(e.className || '').includes('scn-stat-card'));
  assert.strictEqual(statCardsLarge[0].classList.contains('tone-good'), true, 'Sufficient sample (>=15) must get tone-good');

  // 3. M20 killer: failed HTTP POST in applyTriage rolls back optimistic verdict & resolution!
  failNextSend = true;
  const bugBtn = createdEls.find(e => e.tag === 'button' && e.textContent === 'Баг');
  assert.ok(bugBtn, 'Expected Баг triage button');
  await Promise.all(bugBtn.trigger('click'));
  assert.strictEqual(vm.runInNewContext(`scenariosState.reviewData.findings[0].verdict`, sandbox), null);
  assert.strictEqual(vm.runInNewContext(`scenariosState.reviewData.findings[0].resolution`, sandbox), 'open');
  assert.ok(vm.runInNewContext(`scenariosState.reviewError.includes('Simulated HTTP 500 failure')`, sandbox));

  console.log('PKG6_JS_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("PKG6_JS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
