"""Package 4 regression tests: B-09, A-13, OQ-2, OQ-3, OQ-5, A-07, F-12, F-13, F-24, and T-03."""
import ast
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from richi import (
    agents,
    map_access,
    memory,
    rules,
    scenario_commands,
    scenario_hooks,
    scenario_registry,
    scenario_runs,
    serve,
)


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


class ScenarioPackage4Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-pkg4-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "home").mkdir()
        (self.root / "xdg").mkdir()
        self.db = self.root / "store.sqlite3"
        self.repo = self.root / "repo"
        self.repo2 = self.root / "repo2"
        for rp in (self.repo, self.repo2):
            rp.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=rp, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=rp, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=rp, check=True)
            (rp / "src").mkdir()
            (rp / "src" / "auth.py").write_text(
                "def check_token(tok):\n    if tok is None:\n        return False\n    return tok == 'ok'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=rp, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=rp, check=True)
        agents.forget_settings()
        self.addCleanup(agents.forget_settings)
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Svc")
        self.cli("project", "add", str(self.repo2), "--id", "other", "--name", "Other")

    def cli(self, *args, chat="claude:chat-a", agent_env=None, stdin_text=None, ok=True):
        out, err = io.StringIO(), io.StringIO()
        env = _clean_env(self.root)
        if chat is not None:
            env["RICHI_CHAT_ID"] = chat
        if agent_env:
            env.update(agent_env)
        argv = ["--db", str(self.db), "--compact-json"] + list(args)
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            agents.forget_settings()
            if stdin_text is not None:
                with mock.patch("sys.stdin", io.StringIO(stdin_text)):
                    code = memory.main(argv)
            else:
                code = memory.main(argv)
        stdout_txt = out.getvalue()
        stderr_txt = err.getvalue()
        if ok:
            self.assertEqual(code, 0, stderr_txt or stdout_txt)
            self.assertEqual(stderr_txt, "")
            return json.loads(stdout_txt)
        self.assertNotEqual(code, 0, stdout_txt)
        self.assertEqual(stdout_txt, "")
        return json.loads(stderr_txt)

    def test_b09_chat_isolation_cross_agent_scope_and_terminal_adoption_lifecycle(self):
        # 1. waiting_human gate in Chat A must NOT leak to Chat B in the same project
        gate_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "gate-iso",
            "title": "Gate Isolation",
            "steps": [
                {
                    "id": "g1",
                    "type": "gate",
                    "title": "Confirm deploy",
                    "needs": [],
                    "params": {"question": "Deploy now?", "options": ["yes", "no"]},
                },
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": gate_def}),
        )
        r_gate = self.cli("--project-path", str(self.repo), "scenario", "run", "gate-iso", chat="claude:chat-a")["run_id"]

        ss_a = self.cli("--project-path", str(self.repo), "scenario", "hook", "session-start", chat="claude:chat-a")
        self.assertEqual([w["run_id"] for w in ss_a["waiting_human"]], [r_gate])

        ss_b = self.cli("--project-path", str(self.repo), "scenario", "hook", "session-start", chat="claude:chat-b")
        self.assertEqual(ss_b["waiting_human"], [])
        self.assertEqual(ss_b["unclaimed_runs"], [])
        stop_b = self.cli("--project-path", str(self.repo), "scenario", "hook", "stop", chat="claude:chat-b")
        self.assertEqual(stop_b["decision"], "allow")
        self.assertNotIn("waiting_human", stop_b)
        self.cli("scenario", "cancel", r_gate, chat="claude:chat-a")

        # 2. Cross-agent handoff: blocks claude:chat-a -> claude:chat-b and project_id=None, allows claude -> codex in svc
        handoff_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "handoff-iso",
            "title": "Handoff Isolation",
            "steps": [
                {
                    "id": "same_agent",
                    "type": "instruction",
                    "title": "Claude pinned",
                    "needs": [],
                    "executor": {"agent": "claude"},
                    "params": {"text": "Claude task"},
                },
                {
                    "id": "other_agent",
                    "type": "instruction",
                    "title": "Codex pinned",
                    "needs": [],
                    "executor": {"agent": "codex"},
                    "params": {"text": "Codex task"},
                },
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": handoff_def}),
        )
        r_hand = self.cli(
            "--project-path", str(self.repo), "scenario", "run", "handoff-iso",
            chat="claude:chat-a", agent_env={"CLAUDECODE": "1"},
        )["run_id"]

        # Second Claude chat MUST NOT steal `same_agent`
        ss_claude2 = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "session-start",
            "--agent", "claude", chat="claude:chat-b",
        )
        self.assertEqual(ss_claude2["agent_ready_steps"], [])

        # Codex chat in `svc` DOES receive `other_agent`, while Codex outside `svc` (project_id=None or `other`) does NOT
        ss_codex_svc = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "session-start",
            "--agent", "codex", chat="codex:chat-c",
        )
        self.assertEqual([s["step_key"] for s in ss_codex_svc["agent_ready_steps"]], ["other_agent"])

        ss_codex_none = self.cli("scenario", "hook", "session-start", "--agent", "codex", chat="codex:chat-c")
        self.assertEqual(ss_codex_none["agent_ready_steps"], [])
        ss_codex_other = self.cli(
            "--project-path", str(self.repo2), "scenario", "hook", "session-start",
            "--agent", "codex", chat="codex:chat-c",
        )
        self.assertEqual(ss_codex_other["agent_ready_steps"], [])
        self.cli("scenario", "cancel", r_hand, chat="claude:chat-a")

        # 3. Terminal-started prod run (`origin_unowned = 1`) with initial Richi step + matrix agent steps
        term_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "term-matrix",
            "title": "Terminal Matrix",
            "steps": [
                {
                    "id": "ctx",
                    "type": "memory.brief",
                    "title": "Brief",
                    "needs": [],
                    "params": {"question": "Auth context"},
                },
                {
                    "id": "angle",
                    "type": "instruction",
                    "title": "Angle {{matrix.a}}",
                    "needs": ["ctx"],
                    "matrix": {"a": ["sec", "perf"]},
                    "params": {"text": "Review {{matrix.a}}"},
                },
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": term_def}),
        )
        r_term = self.cli("--project-path", str(self.repo), "scenario", "run", "term-matrix", chat=None)["run_id"]

        with closing(memory.connect(self.db)) as conn:
            row = conn.execute(
                "SELECT origin_unowned, created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_term,)
            ).fetchone()
            self.assertEqual((row["origin_unowned"], row["created_by_chat"], row["created_by_agent"]), (1, None, None))

        # Visible in `svc` as non-imperative unclaimed_runs (NOT imperative agent_ready_steps, NOT in pre-compact, NOT in `other`)
        ss_term_a = self.cli("--project-path", str(self.repo), "scenario", "hook", "session-start", chat="claude:chat-a")
        self.assertEqual(ss_term_a["agent_ready_steps"], [])
        self.assertEqual([u["run_id"] for u in ss_term_a["unclaimed_runs"]], [r_term])
        self.assertEqual(ss_term_a["unclaimed_runs"][0]["actionable_steps"], ["angle.0", "angle.1"])
        self.assertIn("Unclaimed terminal scenario run(s)", ss_term_a["context_note"])
        self.assertNotIn("Continue with `richi scenario next", ss_term_a["context_note"])

        rules_shown = self.cli("--project-path", str(self.repo), "rules", "show", chat="claude:chat-a")
        self.assertEqual([u["run_id"] for u in rules_shown["active_scenarios"]["unclaimed_runs"]], [r_term])

        pc_term = self.cli("--project-path", str(self.repo), "scenario", "hook", "pre-compact", chat="claude:chat-a")
        self.assertEqual(pc_term["handoff_summary"], "")
        self.assertEqual(
            self.cli("--project-path", str(self.repo2), "scenario", "hook", "session-start", chat="claude:chat-a")["unclaimed_runs"],
            [],
        )

        # Chat A adopts on first claim -> hidden from Chat B
        t0 = datetime.now(timezone.utc)
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.claim_step(
                conn, memory, self.db, r_term, "angle.0",
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-a", "claude"), now_override=t0,
            )
            owner_after_claim = conn.execute("SELECT created_by_chat FROM scenario_runs WHERE id = ?", (r_term,)).fetchone()[0]
            self.assertEqual(owner_after_claim, "claude:chat-a")

        ss_b_after_claim = self.cli("--project-path", str(self.repo), "scenario", "hook", "session-start", chat="claude:chat-b")
        self.assertEqual(ss_b_after_claim["unclaimed_runs"], [])
        self.assertEqual(ss_b_after_claim["active_runs"], [])

        # Release before completing any interactive step -> created_by_chat resets to NULL!
        self.cli("--project-path", str(self.repo), "scenario", "release", r_term, "angle.0", chat="claude:chat-a")
        with closing(memory.connect(self.db)) as conn:
            self.assertIsNone(conn.execute("SELECT created_by_chat FROM scenario_runs WHERE id = ?", (r_term,)).fetchone()[0])
        self.assertEqual(
            [u["run_id"] for u in self.cli("--project-path", str(self.repo), "scenario", "hook", "session-start", chat="claude:chat-b")["unclaimed_runs"]],
            [r_term],
        )

        # Re-claim by Chat A, then let lease expire WITHOUT any write -> read-only session_start lazily reverts owner!
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.next_step(
                conn, memory, self.db, r_term, claim=True,
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-a", "claude"), now_override=t0,
            )
        t_expired = t0 + timedelta(minutes=31)
        with closing(memory.connect(self.db, readonly=True)) as conn, memory.transaction(conn, write=False):
            ss_lazy_a = scenario_hooks.session_start(
                conn, memory, chat="claude:chat-a", agent="claude", project_id="svc", now_override=t_expired,
            )
            self.assertEqual(ss_lazy_a["claimed_steps"], [])
            ss_lazy_b = scenario_hooks.session_start(
                conn, memory, chat="claude:chat-b", agent="claude", project_id="svc", now_override=t_expired,
            )
            self.assertEqual([u["run_id"] for u in ss_lazy_b["unclaimed_runs"]], [r_term])

        # First verify write-side `_expire_leases` via `next_step(..., claim=False)` resets BOTH `created_by_chat` and `created_by_agent` to NULL (kills M38)!
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.next_step(
                conn, memory, self.db, r_term, claim=False,
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-b", "claude"), now_override=t_expired,
            )
            exp_row = conn.execute(
                "SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_term,)
            ).fetchone()
            self.assertEqual((exp_row[0], exp_row[1]), (None, None))

        # Chat B claims at t_expired -> Chat B adopts; then Chat B finishes angle.0!
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.claim_step(
                conn, memory, self.db, r_term, "angle.0",
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-b", "claude"), now_override=t_expired,
            )
            self.assertEqual(
                conn.execute("SELECT created_by_chat FROM scenario_runs WHERE id = ?", (r_term,)).fetchone()[0],
                "claude:chat-b",
            )
            scenario_runs.report_step(
                conn, memory, self.db, r_term, "angle.0",
                {"status": "done", "summary": "sec ok"},
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-b", "claude"), now_override=t_expired,
            )
            scenario_runs.claim_step(
                conn, memory, self.db, r_term, "angle.1",
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-b", "claude"), now_override=t_expired,
            )

        # After angle.0 is done, expiring angle.1's lease MUST KEEP created_by_chat == 'claude:chat-b' (no split-brain!)
        t_expired2 = t_expired + timedelta(minutes=31)
        with closing(memory.connect(self.db, readonly=True)) as conn, memory.transaction(conn, write=False):
            ss_a_sticky = scenario_hooks.session_start(
                conn, memory, chat="claude:chat-a", agent="claude", project_id="svc", now_override=t_expired2,
            )
            self.assertEqual(ss_a_sticky["unclaimed_runs"], [])
            self.assertEqual(ss_a_sticky["agent_ready_steps"], [])
            ss_b_sticky = scenario_hooks.session_start(
                conn, memory, chat="claude:chat-b", agent="claude", project_id="svc", now_override=t_expired2,
            )
            self.assertEqual([s["step_key"] for s in ss_b_sticky["agent_ready_steps"]], ["angle.1"])

        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.next_step(
                conn, memory, self.db, r_term, claim=False,
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:chat-b", "claude"), now_override=t_expired2,
            )
            self.assertEqual(
                conn.execute("SELECT created_by_chat FROM scenario_runs WHERE id = ?", (r_term,)).fetchone()[0],
                "claude:chat-b",
            )

        # 4. M06, M07, M08, M12, P4-ARCH-01/02/05/07, P4-CRIT-01/03: full origin_unowned edge-case matrix!
        edge_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "term-edges",
            "title": "Terminal Edges",
            "inputs": {"tok": {"type": "string", "default": "v"}},
            "steps": [
                {
                    "id": "auto_skip",
                    "type": "instruction",
                    "title": "Auto skipped branch",
                    "needs": [],
                    "if": "inputs.tok == 'never'",
                    "params": {"text": "Never runs"},
                },
                {
                    "id": "g_up",
                    "type": "gate",
                    "title": "Upstream Gate",
                    "needs": [],
                    "params": {"question": "Proceed?", "options": ["yes", "no"]},
                },
                {
                    "id": "s_ skip_term".replace(" ", ""),
                    "type": "instruction",
                    "title": "Skippable step",
                    "needs": [],
                    "params": {"text": "Optional step"},
                },
                {
                    "id": "s_work",
                    "type": "instruction",
                    "title": "Main Work",
                    "needs": ["g_up"],
                    "executor": {"agent": "codex"},
                    "params": {"text": "Codex main work"},
                },
                {
                    "id": "s_claude_after",
                    "type": "instruction",
                    "title": "Claude Followup",
                    "needs": [],
                    "executor": {"agent": "claude"},
                    "params": {"text": "Claude followup"},
                },
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": edge_def}),
        )

        # 4a. M06: Adopting an unowned run via `scenario answer` from a chat
        r_ans = self.cli("--project-path", str(self.repo), "scenario", "run", "term-edges", chat=None)["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "answer", r_ans, "g_up", "yes", chat="claude:chat-ans", agent_env={"CLAUDECODE": "1"})
        with closing(memory.connect(self.db)) as conn:
            row_ans = conn.execute("SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_ans,)).fetchone()
            self.assertEqual((row_ans[0], row_ans[1]), ("claude:chat-ans", "claude"))
        self.cli("scenario", "cancel", r_ans, chat="claude:chat-ans")

        # 4b. M07: Adopting an unowned run via `scenario skip` from a chat
        r_skp = self.cli("--project-path", str(self.repo), "scenario", "run", "term-edges", chat=None)["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "skip", r_skp, "s_skip_term", "--reason", "not needed", chat="codex:chat-skp", agent_env={"CODEX_THREAD_ID": "t1"})
        with closing(memory.connect(self.db)) as conn:
            row_skp = conn.execute("SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_skp,)).fetchone()
            self.assertEqual((row_skp[0], row_skp[1]), ("codex:chat-skp", "codex"))
        self.cli("scenario", "cancel", r_skp, chat="codex:chat-skp")

        # 4c. P4-CRIT-03 + M12 + P4-ARCH-01 + P4-ARCH-02/P4-CRIT-01 + P4-ARCH-07:
        # Answer `g_up` AND skip `s_skip_term` IN TERMINAL (`chat=None`), while `auto_skip` auto-skipped (`if` false).
        r_re = self.cli("--project-path", str(self.repo), "scenario", "run", "term-edges", chat=None)["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "answer", r_re, "g_up", "yes", chat=None)
        self.cli("--project-path", str(self.repo), "scenario", "skip", r_re, "s_skip_term", "--reason", "cli skip", chat=None)

        # Claude chat claims `s_claude_after`, fails it, and retries it -> ownership MUST revert (both chat & agent = NULL)!
        self.cli("--project-path", str(self.repo), "scenario", "claim", r_re, "s_claude_after", "--agent", "claude", chat="claude:dead-1", agent_env={"CLAUDECODE": "1"})
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_re, "s_claude_after", "--json", "-",
            stdin_text=json.dumps({"status": "failed", "summary": "oops", "reason": "transient"}),
            chat="claude:dead-1", agent_env={"CLAUDECODE": "1"},
        )
        self.cli("--project-path", str(self.repo), "scenario", "retry", r_re, "s_claude_after", chat=None)
        with closing(memory.connect(self.db)) as conn:
            reverted = conn.execute("SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_re,)).fetchone()
            self.assertEqual((reverted[0], reverted[1]), (None, None))

        # Re-adopted by `codex:owner-1` -> `created_by_agent` becomes `'codex'` (NOT stale `'claude'`!)
        self.cli("--project-path", str(self.repo), "scenario", "claim", r_re, "s_work", "--agent", "codex", chat="codex:owner-1", agent_env={"CODEX_THREAD_ID": "t1"})
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_re, "s_work", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "codex done"}),
            chat="codex:owner-1", agent_env={"CODEX_THREAD_ID": "t1"},
        )
        with closing(memory.connect(self.db)) as conn:
            adopted_codex = conn.execute("SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_re,)).fetchone()
            self.assertEqual((adopted_codex[0], adopted_codex[1]), ("codex:owner-1", "codex"))

        # Genuine cross-agent handoff from `codex:owner-1` to `claude:helper` on `s_claude_after` succeeds!
        ss_claude_helper = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "session-start",
            "--agent", "claude", chat="claude:helper",
        )
        self.assertEqual([s["step_key"] for s in ss_claude_helper["agent_ready_steps"]], ["s_claude_after"])
        self.cli("scenario", "cancel", r_re, chat="codex:owner-1")

        # 4d. M08: `_block_step_and_commit` on dirty `release_step` reverts BOTH `created_by_chat` & `created_by_agent`
        nd_def = {
            "format": "richi-scenario", "format_version": 1, "id": "term-nd-blk", "title": "Dirty Release Block",
            "steps": [{
                "id": "s1", "type": "instruction", "title": "S1", "needs": [],
                "checks": [{"kind": "no_dirty_git", "mode": "unchanged"}],
                "params": {"text": "Read only"},
            }],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": nd_def}),
        )
        r_nd = self.cli("--project-path", str(self.repo), "scenario", "run", "term-nd-blk", chat=None)["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", r_nd, "s1", "--agent", "claude", chat="claude:dirty-chat", agent_env={"CLAUDECODE": "1"})
        (self.repo / "dirty.tmp").write_text("dirty", encoding="utf-8")
        try:
            rel_blk = self.cli("--project-path", str(self.repo), "scenario", "release", r_nd, "s1", chat="claude:dirty-chat")
            self.assertEqual(rel_blk["status"], "blocked")
        finally:
            (self.repo / "dirty.tmp").unlink(missing_ok=True)
        with closing(memory.connect(self.db)) as conn:
            nd_row = conn.execute("SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_nd,)).fetchone()
            self.assertEqual((nd_row[0], nd_row[1]), (None, None))
        self.cli("scenario", "cancel", r_nd, chat=None)

        # 4e. P4-ARCH-07 & P4-ARCH-05: `list_runs(chat=...)` respects lazy lease expiry, and `_load_active_context` prioritizes caller's claimed run past 55 newer unowned runs!
        r_mine = self.cli("--project-path", str(self.repo), "scenario", "run", "term-matrix", chat=None)["run_id"]
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.claim_step(
                conn, memory, self.db, r_mine, "angle.0",
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:mine-exp", "claude"), now_override=t0,
            )
        with closing(memory.connect(self.db, readonly=True)) as conn:
            self.assertEqual(
                [r["run_id"] for r in scenario_runs.list_runs(conn, memory, chat="claude:mine-exp", now_override=t0)["runs"]],
                [r_mine],
            )
            self.assertEqual(
                scenario_runs.list_runs(conn, memory, chat="claude:mine-exp", now_override=t0 + timedelta(minutes=31))["runs"],
                [],
            )
        self.cli("scenario", "cancel", r_mine, chat=None)

        # Starvation guard: create 1 claimed run for `claude:starve-guard`, then 52 newer unowned runs -> Stop hook MUST still block!
        r_guarded = self.cli("--project-path", str(self.repo), "scenario", "run", "handoff-iso", chat="claude:starve-guard", agent_env={"CLAUDECODE": "1"})["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", r_guarded, "same_agent", "--agent", "claude", chat="claude:starve-guard", agent_env={"CLAUDECODE": "1"})
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            for idx in range(52):
                scenario_runs.start_run(
                    conn, memory, self.db, "gate-iso", project_id="svc", project_path=self.repo,
                    author=rules.Author(None, None), now_override=t0 + timedelta(minutes=100 + idx),
                )
            stop_guard = scenario_hooks.stop_check(
                conn, memory, chat="claude:starve-guard", agent="claude", project_id="svc",
                now_override=t0 + timedelta(minutes=5),
            )
            self.assertEqual(stop_guard["decision"], "block")
            self.assertEqual(stop_guard["run_id"], r_guarded)

        # 4f. P4-ARCH-01 sub-case 2: `answer_step` after an expired parallel lease expires `s_claude_after` FIRST,
        # reverts dead `claude:dead-par`, and adopts `codex:live-ans`!
        r_par = self.cli("--project-path", str(self.repo), "scenario", "run", "term-edges", chat=None)["run_id"]
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            scenario_runs.claim_step(
                conn, memory, self.db, r_par, "s_claude_after",
                checked_project="svc", project_path=self.repo,
                author=rules.Author("claude:dead-par", "claude"), now_override=t0,
            )
            scenario_runs.answer_step(
                conn, memory, self.db, r_par, "g_up", "yes",
                checked_project="svc", project_path=self.repo,
                author=rules.Author("codex:live-ans", "codex"),
                now_override=t0 + timedelta(minutes=35),
            )
            par_row = conn.execute(
                "SELECT created_by_chat, created_by_agent FROM scenario_runs WHERE id = ?", (r_par,)
            ).fetchone()
            self.assertEqual((par_row[0], par_row[1]), ("codex:live-ans", "codex"))
        self.cli("scenario", "cancel", r_par, chat="codex:live-ans")

    def test_a13_hook_protocols_registry_custom_agent_and_cli_format(self):
        self.assertEqual(agents.HOOK_PROTOCOLS, ("richi", "hook-specific-output", "cursor-v1"))
        by_id = {a.id: a for a in agents.AGENTS}
        self.assertEqual(by_id["claude"].hook_protocol, "hook-specific-output")
        self.assertEqual(by_id["codex"].hook_protocol, "hook-specific-output")
        self.assertEqual(by_id["antigravity"].hook_protocol, "hook-specific-output")
        self.assertEqual(by_id["cursor"].hook_protocol, "cursor-v1")

        # Invalid hook_protocol in agents.json is rejected by check_entry
        with self.assertRaises(ValueError):
            agents.check_entry("custom-bad", {"name": "Bad", "updated_at": "2026-11-27T00:00:00Z", "hook_protocol": "bogus"})

        # Add a custom agent via CLI -> defaults to hook_protocol='richi' (never Claude envelope!)
        skills_dir = self.root / "home" / ".gemini-custom"
        skills_dir.mkdir()
        self.cli("skill-sources", "add", "gemini-cli", "--name", "Gemini CLI", "--skills", str(skills_dir))

        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "proto-check", "title": "Proto",
            "steps": [{"id": "s1", "type": "instruction", "title": "S1", "needs": [], "params": {"text": "Work"}}],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}),
        )
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "proto-check", chat="gemini-cli:c1")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid, "s1", "--agent", "gemini-cli", chat="gemini-cli:c1")

        out_custom = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "session-start",
            "--agent", "gemini-cli", "--format", "gemini-cli", chat="gemini-cli:c1",
        )
        self.assertEqual(out_custom["view"], "scenario-hook")
        self.assertNotIn("hookSpecificOutput", out_custom)

        # Direct protocol names work
        out_hso = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "session-start",
            "--agent", "gemini-cli", "--format", "hook-specific-output", chat="gemini-cli:c1",
        )
        self.assertEqual(out_hso["hookSpecificOutput"]["hookEventName"], "SessionStart")

        out_cur = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "stop",
            "--agent", "gemini-cli", "--format", "cursor-v1", chat="gemini-cli:c1",
        )
        self.assertIn("followup_message", out_cur)

        # Custom hook_protocol persisted in agents.json is honored
        env = _clean_env(self.root)
        spath = agents.settings_path(env, Path(env["HOME"]))
        sdata = json.loads(spath.read_text(encoding="utf-8"))
        sdata["agents"]["gemini-cli"]["hook_protocol"] = "cursor-v1"
        spath.write_text(json.dumps(sdata), encoding="utf-8")
        agents.forget_settings()
        out_custom_cur = self.cli(
            "--project-path", str(self.repo), "scenario", "hook", "session-start",
            "--agent", "gemini-cli", "--format", "gemini-cli", chat="gemini-cli:c1",
        )
        self.assertIn("additional_context", out_custom_cur)

        # Unknown agent ID on --format fails with invalid_input
        err_fmt = self.cli("scenario", "hook", "session-start", "--format", "nonexistent-agent", ok=False)
        self.assertEqual(err_fmt["code"], "invalid_input")

        # M15: Adjusting a built-in agent (e.g. cursor) via skill-sources update without hook_protocol preserves cursor-v1!
        cur_skills = self.root / "home" / ".cursor-extra"
        cur_skills.mkdir()
        self.cli("skill-sources", "update", "cursor", "--add-skills", str(cur_skills))
        env_cur = _clean_env(self.root)
        with mock.patch.dict(os.environ, env_cur, clear=True):
            agents.forget_settings()
            self.assertEqual(agents.hook_protocol_for("cursor"), "cursor-v1")

    def test_oq2_import_inspect_readonly_trust_required_exit1_and_report_fail_on_reject(self):
        parser = memory.parser()
        args_inspect = parser.parse_args(["scenario", "import", "f.json", "--project", "svc", "--inspect"])
        args_write = parser.parse_args(["scenario", "import", "f.json", "--project", "svc"])
        self.assertFalse(scenario_commands.writes(args_inspect))
        self.assertTrue(scenario_commands.writes(args_write))

        scn_file = self.root / "shared-review.json"
        self.cli("scenario", "export", "review", "--builtin", "--out", str(scn_file))

        # Conflicting flags with --inspect fail with usage_error
        self.assertEqual(
            self.cli("scenario", "import", str(scn_file), "--project", "svc", "--inspect", "--replace", ok=False)["code"],
            "usage_error",
        )
        self.assertEqual(
            self.cli("scenario", "import", str(scn_file), "--project", "svc", "--inspect", "--trust-sha256", "0" * 64, ok=False)["code"],
            "usage_error",
        )

        # Step 1: --inspect returns exit 0 on stdout without writing
        insp1 = self.cli("scenario", "import", str(scn_file), "--project", "svc", "--inspect")
        self.assertEqual(insp1["status"], "inspect")
        self.assertTrue(insp1["requires_trust"])
        self.assertFalse(insp1["already_trusted"])
        self.assertFalse(insp1["exists"])
        sha = insp1["sha256"]

        # Without --inspect and without --trust-sha256 -> exit 1 on stderr with code='trust_required'
        err_imp = self.cli("scenario", "import", str(scn_file), "--project", "svc", ok=False)
        self.assertEqual(err_imp["code"], "trust_required")
        self.assertEqual(err_imp["sha256"], sha)
        self.assertIn("security_summary", err_imp)
        self.assertEqual(self.cli("scenario", "list", "--project", "svc")["scenarios"], [])

        # Import with pinned sha -> created; then remove scenario while trust remains in metadata
        imp_ok = self.cli("scenario", "import", str(scn_file), "--project", "svc", "--trust-sha256", sha)
        self.assertEqual(imp_ok["status"], "created")
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({
                "action": "remove", "id": "review", "scope": "project", "project": "svc",
                "expected_updated_at": imp_ok["scenario"]["updated_at"],
            }),
        )

        # --inspect on an ALREADY-TRUSTED digest STILL opens read-only and NEVER writes the scenario back!
        insp2 = self.cli("scenario", "import", str(scn_file), "--project", "svc", "--inspect")
        self.assertEqual(insp2["status"], "inspect")
        self.assertTrue(insp2["already_trusted"])
        self.assertFalse(insp2["exists"])
        self.assertEqual(self.cli("scenario", "list", "--project", "svc")["scenarios"], [])

        # Regular import without --trust-sha256 on already-trusted digest imports cleanly
        reimp = self.cli("scenario", "import", str(scn_file), "--project", "svc")
        self.assertEqual(reimp["status"], "created")

        # P4-CRIT-10: Unsupported future format_version on `scenario import` and `scenario apply` fails with `unsupported_scenario`
        future_file = self.root / "future-v99.json"
        future_def = {"format": "richi-scenario", "format_version": 99, "id": "future-scn", "title": "Future", "steps": []}
        future_file.write_text(json.dumps(future_def), encoding="utf-8")
        err_fut_imp = self.cli("scenario", "import", str(future_file), "--project", "svc", "--inspect", ok=False)
        self.assertEqual(err_fut_imp["code"], "unsupported_scenario")
        err_fut_app = self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": future_def}),
            ok=False,
        )
        self.assertEqual(err_fut_app["code"], "unsupported_scenario")

        # report --fail-on-reject commits rejection telemetry and exits 1
        chk_def = {
            "format": "richi-scenario", "format_version": 1, "id": "rej-flow", "title": "Reject Flow",
            "steps": [{
                "id": "s1", "type": "instruction", "title": "S1", "needs": [],
                "checks": [{"kind": "data_required", "path": "must_have"}],
                "params": {"text": "Produce must_have"},
            }],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": chk_def}),
        )
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "rej-flow")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid, "s1")
        rev_before = self.cli("scenario", "status", rid)["revision"]

        # Default report: exit 0 on stdout
        rej_default = self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "s1", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "missing field", "data": {}}),
        )
        self.assertEqual(rej_default["status"], "rejected")
        self.assertTrue(rej_default["reasons"])
        self.assertIn("lease_until", rej_default)

        # --fail-on-reject: exit 1 on stderr AND commits rejections=2, revision+1, and report_rejected event!
        rej_fail = self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "s1", "--fail-on-reject", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "still missing", "data": {}}),
            ok=False,
        )
        self.assertEqual(rej_fail["code"], "report_rejected")
        self.assertEqual(rej_fail["status"], "rejected")
        self.assertTrue(rej_fail["reasons"])
        self.assertIn("lease_until", rej_fail)

        st_after = self.cli("scenario", "status", rid)
        self.assertEqual(st_after["revision"], rev_before + 2)
        self.assertEqual(st_after["steps"][0]["status"], "claimed")
        self.assertEqual(st_after["steps"][0]["rejections"], 2)
        events = self.cli("scenario", "log", "--run", rid)["entries"]
        self.assertEqual(sum(1 for e in events if e["action"] == "report_rejected"), 2)

        # Accepted report with --fail-on-reject exits 0
        acc = self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "s1", "--fail-on-reject", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "ok", "data": {"must_have": "yes"}}),
        )
        self.assertEqual(acc["status"], "accepted")

    def test_oq3_oq5_a07_clean_cli_contracts_review_hub_cli_and_scc_isolation(self):
        rev_def = {
            "format": "richi-scenario", "format_version": 1, "id": "hub-rev", "title": "Hub Review",
            "tags": ["review"],
            "steps": [
                {
                    "id": "scan", "type": "instruction", "title": "Scan", "needs": [],
                    "checks": [{"kind": "findings_grounded", "path": "findings"}],
                    "params": {"text": "Find bugs"},
                },
                {"id": "tail", "type": "instruction", "title": "Tail", "needs": ["scan"], "params": {"text": "Summarize"}},
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": rev_def}),
        )
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "hub-rev")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid, "scan")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "1 bug",
                "data": {"findings": [{
                    "file": "src/auth.py", "line": 2, "severity": "P0",
                    "title": "Token check issue", "evidence": "if tok is None: return False",
                }]},
            }),
        )

        # 1. `scenario runs` returns canonical `run_id` WITHOUT legacy duplicate `id`
        runs_cli = self.cli("scenario", "runs", "--project", "svc")["runs"]
        self.assertEqual(runs_cli[0]["run_id"], rid)
        self.assertNotIn("id", runs_cli[0])

        # `map_snapshot` includes both `run_id` and `id` for hot-reload safety
        with closing(memory.connect(self.db, readonly=True)) as conn:
            snap = scenario_commands.map_snapshot(conn, memory)
        self.assertEqual(snap["runs"][0]["run_id"], rid)
        self.assertEqual(snap["runs"][0]["id"], rid)

        # 2. `scenario fork --dry-run` and live `scenario fork` both use `parent_run_id` & `fork_from` (no `source_run_id` / `from_step`)
        dry = self.cli("--project-path", str(self.repo), "scenario", "fork", rid, "--from", "tail", "--dry-run")
        self.assertEqual(dry["parent_run_id"], rid)
        self.assertEqual(dry["fork_from"], "tail")
        self.assertNotIn("source_run_id", dry)
        self.assertNotIn("from_step", dry)

        live_fork = self.cli("--project-path", str(self.repo), "scenario", "fork", rid, "--from", "tail")
        self.assertEqual(live_fork["parent_run_id"], rid)
        self.assertEqual(live_fork["fork_from"], "tail")
        self.assertNotIn("source_run_id", live_fork)
        self.assertNotIn("from_step", live_fork)

        # 3. `scenario review-hub` read-only CLI + strict validations + M24 + M26 + P4-CRIT-04 + P4-CRIT-08
        parser = memory.parser()
        self.assertFalse(scenario_commands.writes(parser.parse_args(["scenario", "review-hub"])))
        # Add a review run in `other` project to kill M24 (`--project-path` without `--project` must scope to `svc`)
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "other", "definition": rev_def}),
        )
        rid_other = self.cli("--project-path", str(self.repo2), "scenario", "run", "hub-rev")["run_id"]
        self.cli("--project-path", str(self.repo2), "scenario", "claim", rid_other, "scan")
        self.cli(
            "--project-path", str(self.repo2), "scenario", "report", rid_other, "scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "other bug",
                "data": {"findings": [{
                    "file": "src/auth.py", "line": 3, "severity": "P0",
                    "title": "Other repo issue", "evidence": "return False",
                }]},
            }),
        )

        hub = self.cli("scenario", "review-hub", "--project", "svc", "--limit", "10")
        self.assertEqual(hub["view"], "scenario-review-hub")
        self.assertEqual(hub["runs_analyzed"], 1)
        self.assertEqual(hub["kpis"]["open_blockers"]["p0"], 1)
        self.assertEqual(len(hub["findings"]), 1)

        hub_by_path = self.cli("--project-path", str(self.repo), "scenario", "review-hub")
        self.assertEqual(hub_by_path["project_id"], "svc")
        self.assertEqual(hub_by_path["runs_analyzed"], 1)
        self.assertEqual([f["run_id"] for f in hub_by_path["findings"]], [rid])

        self.cli("scenario", "review-hub", "--project", "nonexistent", ok=False)
        err_cli_mismatch = self.cli("--project-path", str(self.repo), "scenario", "review-hub", "--project", "other", ok=False)
        self.assertIn("mismatch", err_cli_mismatch["error"])
        with closing(memory.connect(self.db, readonly=True)) as conn:
            with self.assertRaises(memory.MemoryError) as cm_pm:
                scenario_commands.scenario_review.review_hub_snapshot(
                    conn, memory, project_id="other", strict_cli=True, checked_project="svc"
                )
            self.assertEqual(cm_pm.exception.code, "project_mismatch")
            # M26: direct Python validation of `1 <= limit <= 200` on `strict_cli=True`
            for bad_int in (0, 201, True):
                with self.assertRaises(memory.MemoryError) as cm_lim:
                    scenario_commands.scenario_review.review_hub_snapshot(
                        conn, memory, limit=bad_int, strict_cli=True
                    )
                self.assertEqual(cm_lim.exception.code, "invalid_input")
        for bad_lim in ("0", "201"):
            self.cli("scenario", "review-hub", "--limit", bad_lim, ok=False)

        # P4-CRIT-04: 5 stale (>90d) + 52 fresh confirmed FP entries -> `fp_health` MUST report stale=5, total=57!
        now_utc = datetime.now(timezone.utc)
        stale_iso = (now_utc - timedelta(days=105)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        fresh_iso = (now_utc - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn, write=True):
            fp_src = [{"reference": "scenario-run:" + rid, "type": "scenario-run", "label": rid}]
            for idx in range(5):
                eid = f"fact:fp-stale-{idx:03d}"
                memory.entry_put(conn, {
                    "id": eid, "kind": "fact", "title": f"Stale FP {idx}",
                    "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: checked upstream stale ' + str(idx),
                    "project_ids": ["svc"], "knowledge_state": "confirmed",
                    "verified_at": stale_iso, "sources": fp_src, "tags": ["false-positive", "review-learning"],
                    "expected_updated_at": None,
                })
                conn.execute("UPDATE entries SET updated_at = ? WHERE id = ?", (stale_iso, eid))
            for idx in range(52):
                eid = f"fact:fp-fresh-{idx:03d}"
                memory.entry_put(conn, {
                    "id": eid, "kind": "fact", "title": f"Fresh FP {idx}",
                    "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: checked upstream fresh ' + str(idx),
                    "project_ids": ["svc"], "knowledge_state": "confirmed",
                    "verified_at": fresh_iso, "sources": fp_src, "tags": ["false-positive", "review-learning"],
                    "expected_updated_at": None,
                })
                conn.execute("UPDATE entries SET updated_at = ? WHERE id = ?", (fresh_iso, eid))

        # P4-CRIT-08: Finish first run (`rid`, P0) and create a newer done run (`rid2`, P1) with a different finding on line 4
        # so `rid`'s P0 becomes `likely_fixed=True` -> `inbox` MUST sort `rid2`'s live P1 ahead of `rid`'s likely_fixed P0 (kills M41)!
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid, "tail")
        self.cli("--project-path", str(self.repo), "scenario", "report", rid, "tail", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "done 1"}))
        rid2 = self.cli("--project-path", str(self.repo), "scenario", "run", "hub-rev")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid2, "scan")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid2, "scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "new bug on z-line",
                "data": {"findings": [{
                    "file": "src/auth.py", "line": 4, "severity": "P1",
                    "title": "Newer live P1", "evidence": "return tok == 'ok'",
                }]},
            }),
        )
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid2, "tail")
        self.cli("--project-path", str(self.repo), "scenario", "report", rid2, "tail", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "done 2"}))

        hub_fp = self.cli("scenario", "review-hub", "--project", "svc", "--limit", "10")
        self.assertEqual(hub_fp["kpis"]["fp_health"], {"total": 57, "fresh": 52, "stale": 5})
        self.assertEqual([f["run_id"] for f in hub_fp["findings"]], [rid2, rid])
        self.assertFalse(hub_fp["findings"][0]["likely_fixed"])
        self.assertTrue(hub_fp["findings"][1]["likely_fixed"])

        # Schema < 7 database (without scenario tables) fails `scenario review-hub` with `migration_required`
        v6_db = self.root / "v6.sqlite3"
        shutil.copy2(self.db, v6_db)
        with closing(sqlite3.connect(v6_db)) as c6:
            for tbl in ("scenario_events", "scenario_steps", "scenario_runs"):
                c6.execute(f"DROP TABLE IF EXISTS {tbl}")
            c6.execute("PRAGMA user_version = 6")
            c6.commit()
        out_s, err_s = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, _clean_env(self.root), clear=True), redirect_stdout(out_s), redirect_stderr(err_s):
            rc6 = memory.main(["--db", str(v6_db), "--compact-json", "scenario", "review-hub"])
        self.assertEqual(rc6, 1)
        self.assertEqual(json.loads(err_s.getvalue())["code"], "migration_required")

        # 4. A-07 / P4-ARCH-06 / P4-CRIT-06: full-package Tarjan SCC proof across ALL `src/richi/*.py`!
        src_dir = Path(memory.__file__).resolve().parent
        all_mods = {p.stem for p in src_dir.glob("*.py") if p.stem != "__init__"}
        scn_mods = {m for m in all_mods if m.startswith("scenario")}
        self.assertGreaterEqual(len(scn_mods), 10)
        full_edges = {m: set() for m in all_mods}
        top_edges = {m: set() for m in all_mods}

        def _extract_targets(node):
            found = set()
            if isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    if node.module:
                        found.add(node.module.split(".", 1)[0])
                    else:
                        for alias in node.names:
                            found.add(alias.name.split(".", 1)[0])
                elif node.level == 0 and node.module:
                    if node.module == "richi":
                        for alias in node.names:
                            found.add(alias.name.split(".", 1)[0])
                    elif node.module.startswith("richi."):
                        found.add(node.module.split(".", 2)[1])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("richi."):
                        found.add(alias.name.split(".", 2)[1])
            return {t for t in found if t in all_mods}

        for mod in all_mods:
            tree = ast.parse((src_dir / f"{mod}.py").read_text(encoding="utf-8"))
            for stmt in tree.body:
                if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    top_edges[mod].update(_extract_targets(stmt) - {mod})
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    full_edges[mod].update(_extract_targets(node) - {mod})

        def _tarjan_sccs(graph):
            index_counter = [0]
            stack = []
            lowlink = {}
            index = {}
            on_stack = set()
            result = []

            def strongconnect(v):
                index[v] = index_counter[0]
                lowlink[v] = index_counter[0]
                index_counter[0] += 1
                stack.append(v)
                on_stack.add(v)
                for w in sorted(graph[v]):
                    if w not in index:
                        strongconnect(w)
                        lowlink[v] = min(lowlink[v], lowlink[w])
                    elif w in on_stack:
                        lowlink[v] = min(lowlink[v], index[w])
                if lowlink[v] == index[v]:
                    comp = set()
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.add(w)
                        if w == v:
                            break
                    result.append(comp)

            for v in sorted(graph):
                if v not in index:
                    strongconnect(v)
            return result

        top_sccs = _tarjan_sccs(top_edges)
        self.assertEqual([c for c in top_sccs if len(c) > 1], [], "Top-level import cycle detected in src/richi")

        full_sccs = _tarjan_sccs(full_edges)
        max_scc_len = max(len(c) for c in full_sccs)
        self.assertLessEqual(max_scc_len, 31, f"Core module-cycle SCC grew above v1.4.0 baseline (31): {max_scc_len}")
        multi_scc_nodes = {m for c in full_sccs if len(c) > 1 for m in c}
        self.assertTrue(scn_mods.isdisjoint(multi_scc_nodes), f"scenario* modules joined multi-module SCC: {scn_mods & multi_scc_nodes}")
        leaking_to_core_scc = {
            (u, v) for u in sorted(scn_mods) for v in sorted(full_edges[u]) if v in multi_scc_nodes
        }
        self.assertEqual(leaking_to_core_scc, set(), f"scenario* modules must not import core SCC modules: {leaking_to_core_scc}")

    def test_t03_live_http_review_hub_feedback_and_run_routes_plus_aliases(self):
        rev_def = {
            "format": "richi-scenario", "format_version": 1, "id": "http-rev", "title": "HTTP Review",
            "tags": ["review"],
            "steps": [{
                "id": "scan", "type": "instruction", "title": "Scan", "needs": [],
                "checks": [{"kind": "findings_grounded", "path": "findings"}],
                "params": {"text": "Scan"},
            }],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": rev_def}),
        )
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "http-rev")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", rid, "scan")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "2 findings",
                "data": {"findings": [
                    {"file": "src/auth.py", "line": 2, "severity": "P0", "title": "Null check", "evidence": "if tok is None:"},
                    {"file": "src/auth.py", "line": 4, "severity": "P1", "title": "Timing", "evidence": "return tok == 'ok'"},
                ]},
            }),
        )
        rev_before_fb = self.cli("scenario", "status", rid)["revision"]

        with mock.patch.dict(os.environ, _clean_env(self.root), clear=True):
            server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.db))
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]

            def req(method, path, body=None, headers=None):
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
                hdrs = {"Host": f"127.0.0.1:{port}"}
                if headers:
                    hdrs.update(headers)
                payload = None
                if body is not None:
                    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    hdrs.setdefault("Content-Type", "application/json")
                if method == "POST":
                    hdrs.setdefault("Origin", f"http://127.0.0.1:{port}")
                try:
                    c.request(method, path, body=payload, headers=hdrs)
                    resp = c.getresponse()
                    raw = resp.read()
                    return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)
                finally:
                    c.close()

            try:
                # Canonical domain_views endpoint points to /api/scenarios/review
                with closing(memory.connect(self.db, readonly=True)) as conn:
                    self.assertEqual(scenario_registry.platform_catalog(conn)["domain_views"][0]["endpoint"], "/api/scenarios/review")

                # Both canonical and legacy GET routes return 200 OK
                for r_path in (f"/api/scenarios/run?id={rid}", f"/api/scenario-run?id={rid}"):
                    st_r, data_r = req("GET", r_path)
                    self.assertEqual(st_r, 200, data_r)
                    self.assertEqual(data_r["run"]["run_id"], rid)

                for rev_path in ("/api/scenarios/review?project=svc", "/api/scenario-review?project=svc"):
                    st_rv, data_rv = req("GET", rev_path)
                    self.assertEqual(st_rv, 200, data_rv)
                    self.assertEqual(data_rv["view"], "scenario-review-hub")
                    self.assertEqual(data_rv["runs_analyzed"], 1)
                    self.assertEqual(len(data_rv["findings"]), 2)
                fids = [f["finding_id"] for f in data_rv["findings"]]

                # Unauthenticated POST feedback is rejected 403
                st_unauth, _ = req("POST", "/api/scenarios/feedback", {"run_id": rid, "items": []})
                self.assertEqual(st_unauth, 403)

                # Redeem edit secret and verify 200 OK on BOTH /api/scenarios/feedback AND /api/scenario-feedback!
                ticket = map_access.issue_ticket(self.db)
                st_sess, sess = req("POST", "/api/session", {"ticket": ticket})
                self.assertEqual(st_sess, 200, sess)
                auth = {map_access.HEADER: sess["secret"]}

                st_fb1, fb1 = req("POST", "/api/scenarios/feedback", {
                    "run_id": rid,
                    "items": [{"finding_id": fids[0], "verdict": "actionable_bug", "resolution": "fixed"}],
                }, headers=auth)
                self.assertEqual(st_fb1, 200, fb1)
                self.assertEqual(fb1["count"], 1)

                st_fb2, fb2 = req("POST", "/api/scenario-feedback", {
                    "run_id": rid,
                    "items": [{"finding_id": fids[1], "verdict": "false_positive", "resolution": "wont_fix"}],
                }, headers=auth)
                self.assertEqual(st_fb2, 200, fb2)
                self.assertEqual(fb2["count"], 1)

                # T-03 / B-05: POST /api/scenarios/feedback with remember_pattern=true MUST fail 403 forbidden!
                st_forb, data_forb = req("POST", "/api/scenarios/feedback", {
                    "run_id": rid,
                    "items": [{
                        "finding_id": fids[1], "verdict": "false_positive",
                        "remember_pattern": True, "scope_paths": ["src/auth.py"],
                        "safety_condition": "Always checked upstream",
                    }],
                }, headers=auth)
                self.assertEqual(st_forb, 403, data_forb)
                self.assertEqual(data_forb["code"], "forbidden")

                # Cross-origin POST /api/scenarios/feedback MUST fail 403!
                st_cors, _ = req("POST", "/api/scenarios/feedback", {
                    "run_id": rid,
                    "items": [{"finding_id": fids[0], "verdict": "valid_nit"}],
                }, headers={**auth, "Origin": "https://evil.example"})
                self.assertEqual(st_cors, 403)

                # Verify persisted feedback via GET /api/scenarios/review AND isolated revision (no CAS bump!)
                st_after, after_rv = req("GET", "/api/scenarios/review?project=svc", headers=auth)
                self.assertEqual(st_after, 200)
                by_fid = {f["finding_id"]: f for f in after_rv["findings"]}
                self.assertEqual(by_fid[fids[0]]["verdict"], "actionable_bug")
                self.assertEqual(by_fid[fids[0]]["resolution"], "fixed")
                self.assertEqual(by_fid[fids[1]]["verdict"], "false_positive")
                self.assertEqual(after_rv["kpis"]["open_blockers"]["total"], 0)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

        self.assertEqual(self.cli("scenario", "status", rid)["revision"], rev_before_fb)

        # P4-ARCH-04: worker error sanitization never leaks DB paths on storage/busy MemoryError
        missing_db = self.root / "secret-dir-name" / "missing.sqlite3"
        for worker_fn in (
            lambda: scenario_commands.map_review_worker(missing_db, "svc", memory),
            lambda: scenario_commands.map_run_worker(missing_db, rid, memory),
        ):
            w_out, w_err = io.StringIO(), io.StringIO()
            with redirect_stdout(w_out), redirect_stderr(w_err):
                w_rc = worker_fn()
            self.assertEqual(w_rc, 1)
            err_payload = json.loads(w_err.getvalue())
            self.assertEqual(err_payload, {"code": "unavailable"})
            self.assertNotIn("secret-dir-name", w_err.getvalue())

    def test_js_f12_open_review_f13_editor_undo_f24_heredoc_and_oq3_urls(self):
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
      for (const fn of (listeners[ev] || [])) {
        fn(Object.assign({ preventDefault(){}, stopPropagation(){}, dataTransfer: { effectAllowed: '', setData(){} } }, evObj));
      }
    },
    setAttribute(k, v) { this['attr_' + k] = v; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    showModal() {},
    close() {},
    focus() {},
  };
  return node;
}

const fetchedUrls = [];
const sentChanges = [];
const createdEls = [];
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
  ruleFieldCount: 0,
  ruleSecret: 'sec-1',
  RULE_HEADER: 'X-Richi-Edit',
  window: { addEventListener() {} },
  document: {
    createTextNode: s => ({ nodeType: 3, textContent: String(s), nodeValue: String(s) }),
    createDocumentFragment: () => { const f = mkEl('frag'); f.nodeType = 11; return f; },
    querySelector: () => mkEl('div'),
  },
  $: id => domById[id] || null,
  Option: function(label, val) { return { label, value: val }; },
  AbortController: function() { return { signal: {}, abort() {} }; },
  fetch: async (url) => {
    fetchedUrls.push(url);
    return {
      ok: true, status: 200,
      async json() {
        if (url.startsWith('/api/scenarios/run')) return { run: { run_id: 'run-only-id', scenario_id: 'review', status: 'running', revision: 1, steps: [] }, log: [] };
        return { view: 'scenario-review-hub', runs_analyzed: 0, projects: [], kpis: {}, findings: [], fp_patterns: [], editing: true };
      },
    };
  },
  sendMapChange: async (url, body) => { sentChanges.push([url, body]); return { ok: true }; },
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
  list: x => Array.isArray(x) ? x : [],
  toolButton: (lbl, fn, cls) => {
    const b = mkEl('button', cls, lbl);
    if (fn) b.addEventListener('click', fn);
    createdEls.push(b);
    return b;
  },
  groupFor: () => '',
  titleFor: () => '',
  kindLabel: k => String(k || ''),
  queueMicrotask, setTimeout: () => 1, clearTimeout: () => {},
  assert, console, Object, Array, String, Number, Boolean, Set, Map, RegExp, Math, JSON, Date, parseInt, parseFloat, isNaN, isFinite,
};

vm.runInNewContext(src, sandbox);

(async () => {
  // 1. F-24: heredoc delimiter avoids collision when payload contains EOF
  const normalBatch = vm.runInNewContext(`buildBatchFeedbackCommands([{run_id: 'r1', finding_id: 'f:123', verdict: 'actionable_bug'}])`, sandbox);
  assert.ok(normalBatch.includes("<<'EOF'\n") && normalBatch.endsWith("\nEOF"));
  const eofBatch = vm.runInNewContext(`buildBatchFeedbackCommands([{run_id: 'r1', finding_id: 'f:EOF', verdict: 'false_positive'}])`, sandbox);
  assert.ok(eofBatch.includes("<<'RICHI_EOF_2'\n") && eofBatch.endsWith("\nRICHI_EOF_2"), eofBatch);

  // 2. F-12: switching scope from 'project:svc' back to '' ('Все проекты') and clicking Review reloads /api/scenarios/review!
  fetchedUrls.length = 0;
  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.data = {
      schema_version: 7,
      platform: { capabilities: { scenarios: true, review_hub: true }, domain_views: [{ id: 'review', title: 'Review', endpoint: '/api/scenarios/review', available: true }] },
      projects: [{ id: 'svc', name: 'Svc', repo_path: '/repo' }],
      scenarios: [], builtin_templates: [], runs: [], log: [],
    };
    scenariosState.subtab = 'runs';
    scenariosState.reviewData = { runs_analyzed: 1, kpis: {}, findings: [], projects: [] };
    scenariosState.reviewProject = 'svc';
    scenariosState.scope = '';
    renderScenarios();
  `, sandbox);
  const revSubtabBtn = createdEls.find(e => e.tag === 'button' && String(e.className).includes('scn-subtab') && e.textContent.startsWith('Ревью'));
  assert.ok(revSubtabBtn, 'Expected Review subtab button');
  revSubtabBtn.trigger('click');
  await new Promise(r => setImmediate(r));
  assert.deepStrictEqual(fetchedUrls, ['/api/scenarios/review']);

  // 3. OQ-3: runs subtab works with {run_id} (without .id) and sendScenarioFeedback uses /api/scenarios/feedback
  fetchedUrls.length = 0;
  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.subtab = 'runs';
    scenariosState.selectedRunId = '';
    scenariosState.data.runs = [{ run_id: 'run-only-id', scenario_id: 'review', scenario_version: 1, scope: 'project', project_id: 'svc', status: 'running', step_counts: { total: 2, done: 1 } }];
    renderScenarios();
  `, sandbox);
  await new Promise(r => setImmediate(r));
  assert.strictEqual(vm.runInNewContext(`scenariosState.selectedRunId`, sandbox), 'run-only-id');
  assert.ok(fetchedUrls.includes('/api/scenarios/run?id=run-only-id'), JSON.stringify(fetchedUrls));
  await vm.runInNewContext(`sendScenarioFeedback('run-only-id', [{ finding_id: 'f:1', verdict: 'valid_nit' }])`, sandbox);
  assert.strictEqual(sentChanges[0][0], '/api/scenarios/feedback');

  // 4. F-13: undo stack captures list view drop reorder AND metadata / inputs edits!
  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.subtab = 'definitions';
    scenariosState.viewMode = 'list';
    scenariosState.metaOpen = true;
    const initDef = {
      format: 'richi-scenario', format_version: 1, id: 'undo-test', title: 'Initial Title',
      description: 'Initial Desc', tags: ['a'],
      inputs: { branch: { type: 'string', title: 'Branch', required: false } },
      steps: [
        { id: 's1', type: 'instruction', title: 'Step 1', needs: [], params: { text: '1' } },
        { id: 's2', type: 'instruction', title: 'Step 2', needs: ['s1'], params: { text: '2' } },
      ],
    };
    scenariosState.selectedStepId = 's1';
    scenariosState.editing = {
      mode: 'update', scope: 'project', project_id: 'svc',
      baselineScope: 'project', baselineProject: 'svc',
      expected_updated_at: '2026-01-01T00:00:00Z',
      dirty: false, undoStack: [],
      baseline: JSON.parse(JSON.stringify(initDef)),
      draft: JSON.parse(JSON.stringify(initDef)),
    };
    renderScenarios();
  `, sandbox);

  // List drag-and-drop reorder -> undo restores ['s1', 's2']
  const listRows = createdEls.filter(e => String(e.className || '').includes('scn-list-row'));
  assert.strictEqual(listRows.length, 2);
  listRows[0].trigger('dragstart');
  listRows[1].trigger('drop');
  assert.deepStrictEqual(Array.from(vm.runInNewContext(`scenariosState.editing.draft.steps.map(s => s.id)`, sandbox)), ['s2', 's1']);
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.deepStrictEqual(Array.from(vm.runInNewContext(`scenariosState.editing.draft.steps.map(s => s.id)`, sandbox)), ['s1', 's2']);

  // Title edit -> undo restores 'Initial Title'
  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const titleInp = createdEls.find(e => e._fieldLabel === 'Название сценария');
  assert.ok(titleInp);
  titleInp.value = 'Changed Title';
  titleInp.trigger('input');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.title`, sandbox), 'Changed Title');
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.title`, sandbox), 'Initial Title');

  // Add input parameter -> undo removes 'param'
  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const addParamBtn = createdEls.find(e => e.tag === 'button' && e.textContent === '+ Добавить входной параметр');
  assert.ok(addParamBtn);
  addParamBtn.trigger('click');
  assert.ok(vm.runInNewContext(`Boolean(scenariosState.editing.draft.inputs.param)`, sandbox));
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`Boolean(scenariosState.editing.draft.inputs.param)`, sandbox), false);

  // Delete input parameter -> undo restores 'branch'
  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const delParamBtn = createdEls.find(e => e.tag === 'button' && e.title === 'Удалить параметр');
  assert.ok(delParamBtn);
  delParamBtn.trigger('click');
  assert.strictEqual(vm.runInNewContext(`Boolean(scenariosState.editing.draft.inputs.branch)`, sandbox), false);
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`Boolean(scenariosState.editing.draft.inputs.branch)`, sandbox), true);

  // 5. P4-CRIT-02: `memory.record` defaults to `hypothesis` AND preserves `verified_by` across normalize, rename, delete, and lint!
  const defParams = vm.runInNewContext(`scenarioDefaultParams('memory.record')`, sandbox);
  assert.strictEqual(defParams.knowledge_state, 'hypothesis');

  const normRec = vm.runInNewContext(`JSON.parse(JSON.stringify(scenarioNormalizeDraft({
    id: 'rel-notes', title: 'Release Notes',
    steps: [
      { id: 'approve', type: 'gate', title: 'Approve', needs: [], params: { question: 'Ship?' } },
      { id: 'rec', type: 'memory.record', title: 'Record', needs: ['approve'], params: { kind: 'decision', title: 'Rel', summary: 'Ok', knowledge_state: 'confirmed', verified_by: 'approve' } },
    ],
  })))`, sandbox);
  assert.strictEqual(normRec.steps[1].params.verified_by, 'approve');
  assert.strictEqual(vm.runInNewContext(`scenarioValidateDraft(${JSON.stringify(normRec)})`, sandbox), '');
  assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(normRec)}).ok`, sandbox), true);
  const logRecord = JSON.parse(JSON.stringify(normRec));
  logRecord.steps.unshift({ id: 'check', type: 'instruction', needs: [], params: { text: 'Measure latency' } });
  logRecord.steps[1].needs = ['check'];
  logRecord.steps[2].params.summary = "{{steps['check'].summary}}";
  const advisory = vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(logRecord)})`, sandbox);
  assert.ok(advisory.ok && advisory.issues.some(i => i.stepId === 'rec' && i.severity === 'warn' && i.message.includes('отчёт шага')));

  // Unconnected verified_by OR non-gate/checklist verified_by fails BOTH validate and lint!
  const badVb = JSON.parse(JSON.stringify(normRec));
  badVb.steps[1].needs = [];
  assert.notStrictEqual(vm.runInNewContext(`scenarioValidateDraft(${JSON.stringify(badVb)})`, sandbox), '');
  assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(badVb)}).ok`, sandbox), false);

  const badVbType = JSON.parse(JSON.stringify(normRec));
  badVbType.steps[0] = { id: 'approve', type: 'instruction', title: 'Inst', needs: [], params: { text: 'Not a gate' } };
  assert.notStrictEqual(vm.runInNewContext(`scenarioValidateDraft(${JSON.stringify(badVbType)})`, sandbox), '');
  assert.strictEqual(vm.runInNewContext(`scenarioLintDraft(${JSON.stringify(badVbType)}).ok`, sandbox), false);

  // renameStepId updates `verified_by`, and deleting the step clears `verified_by` (kills M56)!
  createdEls.length = 0;
  vm.runInNewContext(`
    const dVb = ${JSON.stringify(normRec)};
    renameStepId(dVb, 'approve', 'gate_ship');
    assert.strictEqual(dVb.steps[1].params.verified_by, 'gate_ship');
    scenariosState.editing.draft = dVb;
    scenariosState.selectedStepId = 'gate_ship';
    renderScenarios();
  `, sandbox);
  const delStepBtn = createdEls.find(e => e.tag === 'button' && e.textContent === 'Удалить шаг');
  assert.ok(delStepBtn);
  delStepBtn.trigger('click');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps.length`, sandbox), 1);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].id`, sandbox), 'rec');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].params.verified_by`, sandbox), undefined);
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps.length`, sandbox), 2);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[1].params.verified_by`, sandbox), 'gate_ship');

  // 6. P4-CRIT-05: Step Inspector undo across `continue_on_failure`, `executor.agent`, `jsonField`, `renderConditionHelper`, gate option, checklist item, `bindBoundedInt`, and `idTouched`!
  vm.runInNewContext(`
    scenariosState.advOpen = true;
    const inspDef = {
      format: 'richi-scenario', format_version: 1, id: 'insp-undo', title: 'Insp',
      steps: [
        { id: 'cmd1', type: 'command', title: 'Cmd', needs: [], params: { command: 'pytest' } },
        { id: 'g1', type: 'gate', title: 'Gate', needs: ['cmd1'], params: { question: 'Ok?', options: ['yes', 'no'] } },
        { id: 'chk1', type: 'checklist', title: 'Chk', needs: ['g1'], params: { items: [{ text: 'Item A', required: true }] } },
      ],
    };
    scenariosState.editing = {
      mode: 'add', idTouched: false, baselineIdTouched: false,
      scope: 'global', project_id: '', baselineScope: 'global', baselineProject: '',
      dirty: false, undoStack: [], invalidFields: new Map(),
      baseline: JSON.parse(JSON.stringify(inspDef)),
      draft: JSON.parse(JSON.stringify(inspDef)),
    };
    scenariosState.selectedStepId = 'cmd1';
  `, sandbox);

  // 6a. `idTouched` saved & restored on undo + resetScenarioDraft
  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const idInp = createdEls.find(e => e._fieldLabel === 'ID для вызова в чате');
  assert.ok(idInp);
  idInp.value = 'custom-manual-id';
  idInp.trigger('input');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.idTouched`, sandbox), true);
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.idTouched`, sandbox), false);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.id`, sandbox), 'insp-undo');

  // 6b. `bindBoundedInt` (`expect_exit`), `continue_on_failure`, `executor.agent`, `jsonField` (`outputs`), and `renderConditionHelper` (`step.if`)
  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const expInp = createdEls.find(e => e._fieldLabel === 'Ожидаемый код выхода');
  expInp.value = '2'; expInp.trigger('input');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].params.expect_exit`, sandbox), 2);
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].params.expect_exit`, sandbox), undefined);

  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const agSel = createdEls.find(e => e._fieldLabel && e._fieldLabel.startsWith('Закрепить конкретного агента'));
  agSel.value = 'codex'; agSel.trigger('change');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].executor.agent`, sandbox), 'codex');
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].executor`, sandbox), undefined);

  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const outTa = createdEls.find(e => e._fieldLabel && e._fieldLabel.startsWith('Ожидаемые выходные поля'));
  outTa.value = '{"data":{"x":{"type":"string"}}}'; outTa.trigger('change');
  assert.ok(vm.runInNewContext(`Boolean(scenariosState.editing.draft.steps[0].outputs)`, sandbox));
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].outputs`, sandbox), undefined);

  createdEls.length = 0;
  vm.runInNewContext(`renderScenarios()`, sandbox);
  const condRaw = createdEls.find(e => e._fieldLabel && e._fieldLabel.startsWith('Формула условия'));
  condRaw.value = "now.date != ''"; condRaw.trigger('input');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].if`, sandbox), "now.date != ''");
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[0].if`, sandbox), undefined);

  // 6c. Gate option text & Checklist item text undo
  createdEls.length = 0;
  vm.runInNewContext(`scenariosState.selectedStepId = 'g1'; renderScenarios()`, sandbox);
  const gateOptInp = createdEls.find(e => e.tag === 'input' && e.placeholder === 'Вариант 1');
  gateOptInp.value = 'ship-it'; gateOptInp.trigger('input');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[1].params.options[0]`, sandbox), 'ship-it');
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[1].params.options[0]`, sandbox), 'yes');

  createdEls.length = 0;
  vm.runInNewContext(`scenariosState.selectedStepId = 'chk1'; renderScenarios()`, sandbox);
  const chkInp = createdEls.find(e => e.tag === 'input' && String(e.placeholder).startsWith('Пункт 1:'));
  chkInp.value = 'Item B'; chkInp.trigger('input');
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[2].params.items[0].text`, sandbox), 'Item B');
  vm.runInNewContext(`undoScenarioEdit()`, sandbox);
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing.draft.steps[2].params.items[0].text`, sandbox), 'Item A');

  // 7. M34 + P4-CRIT-07: leaving clean editor (`editing != null, dirty: false`) by clicking `Ревью` subtab triggers `openReview()`,
  // AND switching scope while `reviewLoading === true` reloads the new project!
  fetchedUrls.length = 0;
  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.reviewData = { runs_analyzed: 1, kpis: {}, findings: [], projects: [{ id: 'svc', name: 'Svc' }] };
    scenariosState.reviewProject = 'svc';
    scenariosState.scope = '';
    scenariosState.editing.dirty = false;
    renderScenarios();
  `, sandbox);
  const revFromEditorBtn = createdEls.find(e => e.tag === 'button' && String(e.className).includes('scn-subtab') && e.textContent.startsWith('Ревью'));
  assert.ok(revFromEditorBtn);
  revFromEditorBtn.trigger('click');
  await new Promise(r => setImmediate(r));
  assert.strictEqual(vm.runInNewContext(`scenariosState.editing`, sandbox), null);
  assert.deepStrictEqual(fetchedUrls, ['/api/scenarios/review']);

  // While `reviewLoading === true` for `'svc'`, switching `scope = 'project:other'` and clicking `Ревью` MUST reload `other`!
  fetchedUrls.length = 0;
  createdEls.length = 0;
  vm.runInNewContext(`
    scenariosState.subtab = 'runs';
    scenariosState.reviewLoading = true;
    scenariosState.reviewProject = 'svc';
    scenariosState.scope = 'project:other';
    renderScenarios();
  `, sandbox);
  const revWhileLoadingBtn = createdEls.find(e => e.tag === 'button' && String(e.className).includes('scn-subtab') && e.textContent.startsWith('Ревью'));
  revWhileLoadingBtn.trigger('click');
  await new Promise(r => setImmediate(r));
  assert.deepStrictEqual(fetchedUrls, ['/api/scenarios/review?project=other']);

  console.log('PKG4_JS_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("PKG4_JS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
