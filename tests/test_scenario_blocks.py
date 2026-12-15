"""Tests for composable scenario blocks (`type: "scenario"`), block library, unpacking, extraction, and import/export."""
import copy
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from cli_environment import cli_environment
from richi import (
    memory,
    rules,
    scenario_commands,
    scenario_compose,
    scenario_eval,
    scenario_findings,
    scenario_format,
    scenario_runs,
    scenarios,
    serve,
)


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS_JS = serve.BASE / "map_assets" / "scenarios.js"
BLOCKS_JS = serve.BASE / "map_assets" / "scenario_blocks.js"


class ScenarioBlocksBackendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="richi-scenario-blocks-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self._env = mock.patch.dict(os.environ, cli_environment(self.root), clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)

        self.db = self.root / "data" / "memory.sqlite3"
        self.repo = self.root / "service"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "blocks@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Blocks Tester"], cwd=self.repo, check=True)
        (self.repo / "app.py").write_text(
            "def load_user(session):\n"
            "    return session.user\n"
            "\n"
            "def parse_limit(raw):\n"
            "    return int(raw)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "app.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "initial commit"], cwd=self.repo, check=True)
        self.head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc")
        self.author = rules.Author("codex:blocks-test", "codex")

    def cli(self, *args, stdin_text=None, chat="claude:chat-1", ok=True, env_extra=None):
        argv = ["--db", str(self.db)]
        if chat:
            argv.extend(["--chat", chat])
        argv.extend(args)
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(stdin_text or "")
        ctx = mock.patch.dict(os.environ, env_extra or {}, clear=False)
        with ctx, mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            rc = memory.main(argv)
        raw = out.getvalue() if rc == 0 else err.getvalue()
        if ok:
            self.assertEqual(rc, 0, f"CLI failed ({rc}): stdout={out.getvalue()!r} stderr={err.getvalue()!r}")
        else:
            self.assertNotEqual(rc, 0, f"Expected CLI failure, got 0: {out.getvalue()!r}")
        return json.loads(raw) if raw.strip() else {}

    def _add_scenario(self, definition, scope="global", project=None, ok=True):
        payload = {"action": "add", "scope": scope, "definition": definition}
        if scope == "project":
            payload["project"] = project or "svc"
        args = ["scenario", "apply", "--json", "-"]
        if scope == "project":
            args = ["--project-path", str(self.repo)] + args
        return self.cli(*args, stdin_text=json.dumps(payload), ok=ok)

    def test_builtin_blocks_catalog_and_internal_field_rejection(self):
        cat = self.cli("scenario", "catalog")
        block_entry = next(b for b in cat["step_blocks"] if b["type"] == "scenario")
        self.assertTrue(block_entry["available"])
        self.assertTrue(block_entry["authorable"])
        self.assertEqual(block_entry["role"], "richi")
        self.assertEqual(block_entry["exposes"], ["summary", "status", "data", "files", "artifacts"])

        templates = scenarios.builtin_templates()
        for bid in ("block-context-preflight", "block-grounded-review", "block-evidence-anchor"):
            self.assertIn(bid, templates)
            defn = templates[bid]["definition"]
            self.assertIn("block", defn.get("tags", []))
            self.assertEqual(scenario_format.normalize(defn), defn)

        # External JSON cannot smuggle internal compiled markers (_block_steps, _block_parent, _block_source)
        for internal_key, internal_val in (
            ("_block_parent", "parent_step"),
            ("_block_steps", ["a"]),
            ("_block_source", {"id": "x", "scope": "global", "version": 1}),
        ):
            smuggled = {
                "format": "richi-scenario",
                "format_version": 1,
                "id": "smuggled-def",
                "title": "Smuggled",
                "steps": [{
                    "id": "s1",
                    "type": "instruction",
                    "title": "Step",
                    "needs": [],
                    "params": {"text": "hi"},
                    internal_key: internal_val,
                }],
            }
            with self.assertRaises(scenario_format.FormatError):
                scenario_format.normalize(smuggled)

        # Unscoped direct self-call is rejected at normalize() time
        self_call = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "loop-self",
            "title": "Self loop",
            "steps": [{
                "id": "again",
                "type": "scenario",
                "title": "Call self",
                "needs": [],
                "params": {"scenario": "loop-self"},
            }],
        }
        with self.assertRaises(scenario_format.FormatError) as ctx:
            scenario_format.normalize(self_call)
        self.assertIn("cannot invoke its own scenario", str(ctx.exception))

    def test_depth_limits_cycles_shadowed_builtin_step_cap_and_id_collisions(self):
        # 1. Mutual cycle A -> B -> A rejected on plan and run
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "cyc-a", "title": "Cycle A",
            "steps": [{"id": "to_b", "type": "scenario", "title": "B", "needs": [], "params": {"scenario": "cyc-b"}}],
        })
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "cyc-b", "title": "Cycle B",
            "steps": [{"id": "to_a", "type": "scenario", "title": "A", "needs": [], "params": {"scenario": "cyc-a"}}],
        })
        err_cyc = self.cli("scenario", "plan", "cyc-a", ok=False)
        self.assertEqual(err_cyc["code"], "invalid_scenario")
        self.assertIn("cyclic scenario inclusion", err_cyc["error"])

        # 2. Shadowed built-in wrapper (project:review -> builtin:review via scope="builtin") is ALLOWED
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "block-context-preflight",
            "title": "Project wrapper around builtin block",
            "inputs": {"topic": {"type": "string", "title": "Topic", "required": True}},
            "steps": [
                {
                    "id": "base",
                    "type": "scenario",
                    "title": "Base preflight",
                    "needs": [],
                    "params": {
                        "scenario": "block-context-preflight",
                        "scope": "builtin",
                        "inputs": {"topic": "{{inputs.topic}}"},
                    },
                },
                {
                    "id": "note",
                    "type": "instruction",
                    "title": "Extra check",
                    "needs": ["base"],
                    "params": {"text": "Context: {{steps.base.summary}}"},
                },
            ],
        }, scope="project", project="svc")
        plan_wrap = self.cli(
            "--project-path", str(self.repo), "scenario", "plan", "block-context-preflight",
            "--project", "svc", "--input", "topic=auth",
        )
        self.assertTrue(plan_wrap["ready_to_run"])
        self.assertIn("base__brief", [s["id"] for s in plan_wrap["steps"]])

        # 3. Nesting depth 5 succeeds (root -> d1 -> d2 -> d3 -> d4 -> d5), depth 6 fails
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "depth-leaf", "title": "Leaf",
            "steps": [{"id": "leaf_work", "type": "instruction", "title": "Leaf work", "needs": [], "params": {"text": "ok"}}],
        })
        prev_id = "depth-leaf"
        for lvl in range(5, 0, -1):
            cur_id = f"depth-l{lvl}"
            self._add_scenario({
                "format": "richi-scenario", "format_version": 1, "id": cur_id, "title": f"Level {lvl}",
                "steps": [{"id": f"s{lvl}", "type": "scenario", "title": f"Call {prev_id}", "needs": [], "params": {"scenario": prev_id}}],
            })
            prev_id = cur_id
        # depth-l1 -> l2 -> l3 -> l4 -> l5 -> depth-leaf is exactly 5 nested includes: must succeed!
        plan_d5 = self.cli("scenario", "plan", "depth-l1")
        self.assertTrue(plan_d5["ready_to_run"])

        # Adding one more outer wrapper makes 6 nested includes: must fail!
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "depth-l0-too-deep", "title": "Too deep",
            "steps": [{"id": "s0", "type": "scenario", "title": "Call l1", "needs": [], "params": {"scenario": "depth-l1"}}],
        })
        err_d6 = self.cli("scenario", "plan", "depth-l0-too-deep", ok=False)
        self.assertEqual(err_d6["code"], "invalid_scenario")
        self.assertIn("exceeds maximum depth of 5", err_d6["error"])

        # 4. MAX_STEPS = 100 cap enforced on expanded graph
        ten_steps = [
            {"id": f"st_{i}", "type": "instruction", "title": f"S{i}", "needs": [], "params": {"text": "work"}}
            for i in range(10)
        ]
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "ten-block", "title": "Ten",
            "tags": ["block"], "steps": ten_steps,
        })
        # 10 invocations * (10 inner + 1 finalizer) = 110 > 100
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "overflow-110", "title": "Overflow",
            "steps": [
                {"id": f"b_{i}", "type": "scenario", "title": f"B{i}", "needs": [], "params": {"scenario": "ten-block"}}
                for i in range(10)
            ],
        })
        err_cap = self.cli("scenario", "plan", "overflow-110", ok=False)
        self.assertEqual(err_cap["code"], "invalid_scenario")
        self.assertIn("exceeds 100 steps", err_cap["error"])

        # 5. Step ID collision with sibling `blk__inner` AND >48-char step ID truncation
        long_inner = "inner_step_with_a_very_long_identifier_12345"
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "id-edge-block", "title": "ID edge",
            "tags": ["block"],
            "steps": [
                {"id": "inner", "type": "instruction", "title": "Short", "needs": [], "params": {"text": "a"}},
                {"id": long_inner, "type": "instruction", "title": "Long", "needs": ["inner"], "params": {"text": "b"}},
            ],
        })
        long_block = "parent_block_step_with_long_identifier_12345"
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "id-edge-parent", "title": "ID parent",
            "steps": [
                {"id": "blk__inner", "type": "instruction", "title": "Pre-existing sibling", "needs": [], "params": {"text": "sibling"}},
                {"id": "blk", "type": "scenario", "title": "Block 1", "needs": ["blk__inner"], "params": {"scenario": "id-edge-block"}},
                {"id": long_block, "type": "scenario", "title": "Block 2", "needs": ["blk"], "params": {"scenario": "id-edge-block"}},
            ],
        })
        plan_ids = self.cli("scenario", "plan", "id-edge-parent")
        step_ids = [s["id"] for s in plan_ids["steps"]]
        self.assertEqual(len(step_ids), len(set(step_ids)))
        for sid in step_ids:
            self.assertLessEqual(len(sid), 48, sid)
            self.assertRegex(sid, r"^[a-z][a-z0-9_-]{0,47}$")

    def test_input_bindings_shell_quoting_and_secret_safety(self):
        # Child block with command (`| shell`), secret command (`| shell`), and optional input with `| default`
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "cmd-secret-block",
            "title": "Command + Secret Block",
            "tags": ["block"],
            "inputs": {
                "msg": {"type": "string", "title": "Message", "required": True},
                "api_key": {"type": "secret", "title": "API Key", "required": True},
                "opt_flag": {"type": "string", "title": "Optional flag", "required": False},
            },
            "steps": [{
                "id": "exec",
                "type": "command",
                "title": "Run CLI safely",
                "needs": [],
                "params": {
                    "command": "deploy --msg {{inputs.msg | shell}} --opt {{inputs.opt_flag | default('std') | shell}} --token {{inputs.api_key | shell}}"
                },
            }],
        })

        # Reject hardcoded literal passed to child secret input
        err_lit_sec = self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "bad-hardcoded-secret", "title": "Bad 1",
            "steps": [{
                "id": "call", "type": "scenario", "title": "Call", "needs": [],
                "params": {"scenario": "cmd-secret-block", "inputs": {"msg": "hi", "api_key": "plaintext-secret"}},
            }],
        }, ok=False)
        self.assertIn("cannot be hardcoded", err_lit_sec["error"])

        # Reject parent secret passed to child non-secret input
        err_leak = self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "bad-leaked-secret", "title": "Bad 2",
            "inputs": {"tok": {"type": "secret", "title": "Token", "required": True}},
            "steps": [{
                "id": "call", "type": "scenario", "title": "Call", "needs": [],
                "params": {"scenario": "cmd-secret-block", "inputs": {"msg": "{{inputs.tok}}", "api_key": "{{inputs.tok}}"}},
            }],
        }, ok=False)
        self.assertIn("cannot be passed to non-secret input", err_leak["error"])

        # Valid parent passing composite string with shell metacharacters + secret forwarding
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "good-cmd-parent", "title": "Good cmd",
            "inputs": {
                "target": {"type": "string", "title": "Target", "required": True},
                "tok": {"type": "secret", "title": "Token", "required": True},
            },
            "steps": [
                {
                    "id": "prep",
                    "type": "instruction",
                    "title": "Prep",
                    "needs": [],
                    "params": {"text": "Prepare"},
                },
                {
                    "id": "deploy_blk",
                    "type": "scenario",
                    "title": "Deploy block",
                    "needs": ["prep"],
                    "params": {
                        "scenario": "cmd-secret-block",
                        "inputs": {
                            "msg": "ship ; rm -rf / {{inputs.target}} ({{steps.prep.summary}})",
                            "api_key": "{{inputs.tok}}",
                        },
                    },
                },
            ],
        })

        evil_target = "prod'$(whoami)`id`"
        started = self.cli(
            "scenario", "run", "good-cmd-parent",
            "--input", f"target={evil_target}",
            "--secret-env", "tok=TEST_DEPLOY_SECRET",
            env_extra={"TEST_DEPLOY_SECRET": "sec'ret!42"},
        )
        rid = started["run_id"]
        p_step = self.cli("scenario", "next", rid, "--claim")["step"]
        self.assertEqual(p_step["id"], "prep")
        self.cli(
            "scenario", "report", rid, "prep", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "ready; echo pwned"}),
        )
        cmd_step = self.cli(
            "scenario", "next", rid, "--claim",
            "--secret-env", "tok=TEST_DEPLOY_SECRET",
            env_extra={"TEST_DEPLOY_SECRET": "sec'ret!42"},
        )["step"]
        self.assertEqual(cmd_step["id"], "deploy_blk__exec")
        rendered_cmd = cmd_step["command"]
        # Verify shlex parses into exact safe tokens with zero command injection splitting!
        import shlex
        argv_tokens = shlex.split(rendered_cmd)
        self.assertEqual(argv_tokens[0], "deploy")
        self.assertEqual(argv_tokens[1], "--msg")
        self.assertEqual(argv_tokens[2], f"ship ; rm -rf / {evil_target} (ready; echo pwned)")
        self.assertEqual(argv_tokens[3:5], ["--opt", "std"])
        self.assertEqual(argv_tokens[5], "--token")
        self.assertEqual(argv_tokens[6], "sec'ret!42")

        # Secret never persisted in SQLite
        with closing(memory.connect(self.db)) as conn:
            dump = "\n".join(conn.iterdump())
        self.assertNotIn("sec'ret!42", dump)

    def _register_signoff_block(self):
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "custom-human-signoff",
            "title": "Human sign-off & verified memory record", "tags": ["block", "governance", "memory"],
            "inputs": {
                "subject": {"type": "string", "title": "Decision title", "required": True},
                "summary_text": {"type": "text", "title": "Outcome summary", "required": True},
            },
            "steps": [
                {"id": "approve", "type": "gate", "title": "Human confirmation", "needs": [],
                 "params": {"question": "Confirm outcome for '{{inputs.subject}}':\n{{inputs.summary_text}}",
                            "options": ["confirm", "hold"], "allow_comment": True}},
                {"id": "record", "type": "memory.record", "title": "Record verified decision",
                 "needs": ["approve"], "if": "steps.approve.answer == 'confirm'",
                 "params": {"kind": "decision", "knowledge_state": "confirmed", "verified_by": "approve",
                            "title": "{{inputs.subject}}",
                            "summary": "{{inputs.summary_text}}\n\nConfirmed via gate: {{steps.approve.summary}}",
                            "link_task": True}},
            ],
        })

    def test_waiting_queue_renders_the_same_block_and_plain_gate_as_next(self):
        self._register_signoff_block()
        self._add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "signoff-queue", "title": "Sign-off",
            "steps": [
                {"id": "draft", "type": "instruction", "params": {"text": "Draft the outcome"}},
                {"id": "signoff", "type": "scenario", "needs": ["draft"], "params": {
                    "scenario": "custom-human-signoff",
                    "inputs": {"subject": "{{agent.id}}", "summary_text": "{{steps.draft.summary}}"},
                }},
                {"id": "plain", "type": "gate", "needs": ["draft"], "params": {
                    "question": "Publish {{steps.draft.summary}}?", "options": ["yes", "no"],
                }},
            ],
        })
        run_id = self.cli("scenario", "run", "signoff-queue", env_extra={"CLAUDECODE": "1"})["run_id"]
        reviewer_env = {"CODEX_THREAD_ID": "reviewer"}
        self.cli("scenario", "claim", run_id, "draft", chat="codex:reviewer", env_extra=reviewer_env)
        self.cli("scenario", "report", run_id, "draft", "--json", "-", chat="codex:reviewer",
                 env_extra=reviewer_env,
                 stdin_text=json.dumps({"status": "done", "summary": "Revision ready"}))

        with closing(memory.connect(self.db)) as conn:
            queue = scenario_commands.map_snapshot(conn, memory)["waiting_queue"]
        questions = {item["step_key"]: item["question"] for item in queue}
        expected = {"signoff__approve": "Confirm outcome for 'codex':\nRevision ready",
                    "plain": "Publish Revision ready?"}
        for key, question in expected.items():
            with self.subTest(step=key):
                step = self.cli("scenario", "next", run_id, "--step", key)["step"]
                self.assertEqual(step["question"], question)
                self.assertEqual(questions[key], step["question"])

    def test_project_bound_check_in_nested_block_and_findings_review_hub_eval_invariants(self):
        # Parallel 2-branch review block with repo-bound `findings_grounded` check + numeric metrics
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "dual-review-block",
            "title": "Dual Review Block",
            "tags": ["block", "review"],
            "steps": [
                {
                    "id": "null_scan",
                    "type": "instruction",
                    "title": "Null scan",
                    "needs": [],
                    "params": {"text": "Check null safety"},
                    "outputs": {
                        "data": {
                            "findings": {"type": "list", "required": True},
                            "checked_files": {"type": "number", "required": True},
                        }
                    },
                    "checks": [{"kind": "findings_grounded", "path": "findings"}],
                },
                {
                    "id": "parse_scan",
                    "type": "instruction",
                    "title": "Parse scan",
                    "needs": [],
                    "params": {"text": "Check parser safety"},
                    "outputs": {
                        "data": {
                            "findings": {"type": "list", "required": True},
                            "issues_total": {"type": "number", "required": True},
                        }
                    },
                    "checks": [{"kind": "findings_grounded", "path": "findings"}],
                },
            ],
        })

        # Parent scenario 1: NO downstream critic (findings must stay stage="candidate", NOT falsely promoted!)
        # Also includes `compare` targeting the block step `review_blk` and `signoff` (`custom-human-signoff`)!
        self._register_signoff_block()
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "composed-review-pipeline",
            "title": "Composed Review Pipeline",
            "inputs": {
                "run_signoff": {"type": "boolean", "title": "Run human signoff", "default": True},
            },
            "steps": [
                {
                    "id": "preflight",
                    "type": "scenario",
                    "title": "Context Preflight",
                    "needs": [],
                    "params": {
                        "scenario": "block-context-preflight",
                        "inputs": {"topic": "load_user and parse_limit"},
                    },
                },
                {
                    "id": "review_blk",
                    "type": "scenario",
                    "title": "Dual Review",
                    "needs": ["preflight"],
                    "params": {"scenario": "dual-review-block"},
                },
                {
                    "id": "vs_base",
                    "type": "compare",
                    "title": "Compare block metrics",
                    "needs": ["review_blk"],
                    "params": {
                        "step": "review_blk",
                        "metrics": ["checked_files", "issues_total"],
                    },
                },
                {
                    "id": "signoff",
                    "type": "scenario",
                    "title": "Human Signoff",
                    "needs": ["vs_base"],
                    "if": "inputs.run_signoff == true",
                    "params": {
                        "scenario": "custom-human-signoff",
                        "inputs": {
                            "subject": "Review outcome",
                            "summary_text": "Summary: {{steps.review_blk.summary}}",
                        },
                    },
                },
            ],
        }, scope="project", project="svc")

        # 1) Workspace-wide run (no --project / --project-path) of a global scenario whose nested block uses
        #    PROJECT_BOUND_CHECKS MUST be rejected before run creation!
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "global-composed-review",
            "title": "Global Composed Review",
            "steps": [{
                "id": "review_blk",
                "type": "scenario",
                "title": "Dual Review",
                "needs": [],
                "params": {"scenario": "dual-review-block"},
            }],
        }, scope="global")
        err_ws = self.cli("scenario", "run", "global-composed-review", ok=False)
        self.assertEqual(err_ws["code"], "invalid_input")
        self.assertIn("--project", err_ws["error"])

        # Run 1 (with signoff confirmed -> creates baseline & confirmed memory entry with verified_at)
        run1 = self.cli(
            "--project-path", str(self.repo),
            "scenario", "run", "composed-review-pipeline", "--project", "svc",
        )["run_id"]

        # 2) Claiming nested `preflight__preflight` (`no_dirty_git` unchanged) WITHOUT `--project-path` MUST fail!
        err_no_pp = self.cli("scenario", "next", run1, "--claim", ok=False)
        self.assertEqual(err_no_pp["code"], "invalid_input")
        self.assertIn("--project-path", err_no_pp["error"])

        # `preflight__brief` auto-executed; complete `preflight__preflight`, which unlocks `preflight` finalizer -> parallel `review_blk`!
        pre_step = self.cli("--project-path", str(self.repo), "scenario", "next", run1, "--claim")["step"]
        self.assertEqual(pre_step["id"], "preflight__preflight")
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", run1, "preflight__preflight", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Preflight ok", "data": {"risks": ["null session"]}}),
        )

        # Both parallel branches of `review_blk` should now be claimable.
        s_a = self.cli("--project-path", str(self.repo), "scenario", "claim", run1, "review_blk__null_scan")["step"]
        s_b = self.cli("--project-path", str(self.repo), "scenario", "claim", run1, "review_blk__parse_scan")["step"]
        self.assertEqual({s_a["id"], s_b["id"]}, {"review_blk__null_scan", "review_blk__parse_scan"})

        finding_1 = {
            "file": "app.py",
            "line": 2,
            "severity": "P1",
            "title": "Missing None guard on session",
            "evidence": "Line 2 accesses session.user without checking session is not None",
        }
        finding_2 = {
            "file": "app.py",
            "line": 5,
            "severity": "P2",
            "title": "Uncaught ValueError in int(raw)",
            "evidence": "Line 5 calls int(raw) directly without handling non-numeric input",
        }
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", run1, "review_blk__null_scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "1 null issue",
                "files": ["app.py"],
                "data": {"findings": [finding_1], "checked_files": 1},
            }),
        )
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", run1, "review_blk__parse_scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "1 parse issue",
                "files": ["app.py"],
                "data": {"findings": [finding_2], "issues_total": 2},
            }),
        )

        # Now `review_blk` finalizer AND `vs_base` compare auto-completed, advancing straight to `signoff__approve` gate!
        st_mid = self.cli("scenario", "status", run1, "--findings")
        steps_by_id = {s["id"]: s for s in st_mid["steps"]}
        self.assertEqual(steps_by_id["review_blk"]["status"], "done")
        self.assertEqual(steps_by_id["review_blk"]["block_source"]["id"], "dual-review-block")
        self.assertEqual(steps_by_id["review_blk__null_scan"]["block_parent"], "review_blk")
        self.assertEqual(steps_by_id["vs_base"]["status"], "done")
        self.assertEqual(steps_by_id["signoff__approve"]["status"], "waiting_human")

        with closing(memory.connect(self.db)) as conn:
            blk_res = json.loads(
                conn.execute("SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'review_blk'", (run1,)).fetchone()[0]
            )
        self.assertEqual(blk_res["files"], ["app.py"])
        self.assertEqual(blk_res["data"]["checked_files"], 1)
        self.assertEqual(blk_res["data"]["issues_total"], 2)
        self.assertEqual(len(blk_res["data"]["findings"]), 2)

        # CRITICAL CHECK: findings are NOT duplicated by `review_blk` finalizer AND remain `candidate` (not falsely `confirmed`)!
        self.assertEqual(len(st_mid["findings"]), 2)
        for f in st_mid["findings"]:
            self.assertEqual(f["status"], "candidate")
            self.assertNotIn("review_blk", f["source_steps"])

        # Answer gate `signoff__approve` with "confirm" -> `signoff__record` writes `confirmed` entry with `verified_at`!
        ans = self.cli("scenario", "answer", run1, "signoff__approve", "confirm", "--comment", "Approved")
        self.assertEqual(ans["run_status"], "done")
        with closing(memory.connect(self.db)) as conn:
            rec_res = json.loads(
                conn.execute("SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'signoff__record'", (run1,)).fetchone()[0]
            )
        entry_id = rec_res["data"]["entry_id"]
        entry = self.cli("--project-path", str(self.repo), "entry", "get", entry_id)
        self.assertEqual(entry["knowledge_state"], "confirmed")
        self.assertTrue(entry.get("verified_at"))

        # Pin run1 as baseline, then run Run 2 with `run_signoff=false` to verify:
        # 1) `compare` diffs `review_blk` metrics against run1 (`issues_total`: 2 -> 1, delta = -1),
        # 2) `if: inputs.run_signoff == true` skips `signoff__approve`, `signoff__record`, AND `signoff` finalizer!
        self.cli("scenario", "baseline", run1)
        run2 = self.cli(
            "--project-path", str(self.repo),
            "scenario", "run", "composed-review-pipeline", "--project", "svc",
            "--input", "run_signoff=false",
        )["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", run2, "--claim")
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", run2, "preflight__preflight", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Preflight ok", "data": {"risks": []}}),
        )
        self.cli("--project-path", str(self.repo), "scenario", "claim", run2, "review_blk__null_scan")
        self.cli("--project-path", str(self.repo), "scenario", "claim", run2, "review_blk__parse_scan")
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", run2, "review_blk__null_scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "1 null issue",
                "data": {"findings": [finding_1], "checked_files": 1},
            }),
        )
        rep2 = self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", run2, "review_blk__parse_scan", "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "0 parse issues",
                "data": {"findings": [], "issues_total": 1},
            }),
        )
        self.assertEqual(rep2["run_status"], "done")
        st_done2 = self.cli("scenario", "status", run2)
        smap2 = {s["id"]: s for s in st_done2["steps"]}
        self.assertEqual(smap2["signoff__approve"]["status"], "skipped")
        self.assertEqual(smap2["signoff__record"]["status"], "skipped")
        self.assertEqual(smap2["signoff"]["status"], "skipped")
        with closing(memory.connect(self.db)) as conn:
            cmp_res = json.loads(
                conn.execute("SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'vs_base'", (run2,)).fetchone()[0]
            )["data"]
        self.assertTrue(cmp_res["has_baseline"])
        self.assertEqual(cmp_res["baseline_run_id"], run1)
        self.assertEqual(cmp_res["diffs"]["issues_total"]["delta"], -1)

        # Review Hub sees exact 3 per-run findings (2 from run1 + 1 from run2; zero double-counting from `review_blk`)
        hub = self.cli("scenario", "review-hub", "--project", "svc")
        self.assertEqual(len(hub["findings"]), 3)
        for hf in hub["findings"]:
            self.assertNotIn("review_blk", hf.get("source_steps") or ())

        # Golden Eval on a block-composed scenario WITH a downstream parent critic -> verifies transitive dominance (`confirmed`) + exact 1-to-1 score!
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "composed-with-critic",
            "title": "Composed With Critic",
            "steps": [
                {
                    "id": "scan_blk",
                    "type": "scenario",
                    "title": "Scan Block",
                    "needs": [],
                    "params": {"scenario": "dual-review-block"},
                },
                {
                    "id": "critic",
                    "type": "instruction",
                    "title": "Critic",
                    "needs": ["scan_blk"],
                    "params": {"text": "Filter candidates from {{steps.scan_blk.summary}}"},
                    "outputs": {"data": {"findings": {"type": "list", "required": True}}},
                    "checks": [{"kind": "findings_grounded", "path": "findings"}],
                },
            ],
        }, scope="project", project="svc")

        self.cli(
            "scenario", "golden", "add", "--json", "-",
            stdin_text=json.dumps({
                "id": "gold-null-1",
                "title": "Null session dereference",
                "project_id": "svc",
                "base_rev": self.head_sha,
                "head_rev": self.head_sha,
                "expected_bugs": [{
                    "id": "null-user",
                    "file": "app.py",
                    "line_range": [1, 3],
                    "symbols": ["session"],
                    "description": "Missing None guard on session",
                }],
                "known_traps": [{
                    "id": "int-parse-ok",
                    "file": "app.py",
                    "line_range": [4, 6],
                    "symbols": ["parse_limit"],
                    "description": "Caller pre-validates digits",
                }],
            }),
        )
        ev_run = self.cli(
            "--project-path", str(self.repo),
            "scenario", "eval", "composed-with-critic", "--case", "gold-null-1", "--project", "svc",
        )["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "claim", ev_run, "scan_blk__null_scan")
        self.cli("--project-path", str(self.repo), "scenario", "claim", ev_run, "scan_blk__parse_scan")
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", ev_run, "scan_blk__null_scan", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "f1", "data": {"findings": [finding_1], "checked_files": 1}}),
        )
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", ev_run, "scan_blk__parse_scan", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "f2", "data": {"findings": [finding_2], "issues_total": 1}}),
        )
        # Critic keeps finding_1 and drops trap finding_2!
        self.cli("--project-path", str(self.repo), "scenario", "claim", ev_run, "critic")
        self.cli(
            "--project-path", str(self.repo),
            "scenario", "report", ev_run, "critic", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Confirmed 1, disproved 1", "data": {"findings": [finding_1]}}),
        )
        scored = self.cli("scenario", "eval", "composed-with-critic", "--case", "gold-null-1", "--project", "svc", "--score", ev_run)["result"]
        self.assertEqual(scored["detected_count"], 1)
        self.assertEqual(scored["traps_triggered_count"], 0)
        self.assertEqual(scored["extra_unjudged_count"], 0)
        self.assertEqual(scored["recall"], 1.0)

    def test_manual_skip_all_inner_steps_fork_inline_and_export_import_trust(self):
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "two-step-block",
            "title": "Two Step Block",
            "tags": ["block"],
            "steps": [
                {"id": "a", "type": "instruction", "title": "A", "needs": [], "params": {"text": "do a"}},
                {"id": "b", "type": "instruction", "title": "B", "needs": ["a"], "params": {"text": "do b"}},
            ],
        })
        parent_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "skip-and-fork-parent",
            "title": "Skip & Fork Parent",
            "steps": [
                {"id": "blk", "type": "scenario", "title": "Block", "needs": [], "params": {"scenario": "two-step-block"}},
                {"id": "tail", "type": "instruction", "title": "Tail", "needs": ["blk"], "params": {"text": "After {{steps.blk.status}}: {{steps.blk.summary}}"}},
            ],
        }
        self._add_scenario(parent_def)

        # Show reports referenced_scenarios and empty missing_scenarios
        shown = self.cli("scenario", "show", "skip-and-fork-parent")
        self.assertEqual(len(shown["referenced_scenarios"]), 1)
        self.assertEqual(shown["referenced_scenarios"][0]["scenario"], "two-step-block")
        self.assertEqual(shown["missing_scenarios"], [])

        # 1. Skipping all inner steps marks `blk` finalizer as `skipped`
        r_skip = self.cli("scenario", "run", "skip-and-fork-parent")["run_id"]
        self.cli("scenario", "skip", r_skip, "blk__a", "--reason", "not needed")
        self.cli("scenario", "skip", r_skip, "blk__b", "--reason", "not needed")
        st_skip = self.cli("scenario", "status", r_skip)
        smap = {s["id"]: s for s in st_skip["steps"]}
        self.assertEqual(smap["blk"]["status"], "skipped")
        tail_claim = self.cli("scenario", "next", r_skip, "--claim")["step"]
        self.assertEqual(tail_claim["id"], "tail")
        self.assertIn("After skipped:", tail_claim["text"])
        self.cli("scenario", "report", r_skip, "tail", "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "tail done"}))

        # 2. Forking from inner step `blk__b` freezes `blk__a` (when done) and recomputes `blk__b`, `blk`, and `tail`!
        r_full = self.cli("scenario", "run", "skip-and-fork-parent")["run_id"]
        for sid in ("blk__a", "blk__b", "tail"):
            self.cli("scenario", "next", r_full, "--claim")
            self.cli("scenario", "report", r_full, sid, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": f"{sid} ok"}))
        fork_plan = self.cli("scenario", "fork", r_full, "--from", "blk__b", "--dry-run")
        self.assertEqual(fork_plan["frozen_steps"], ["blk__a"])
        self.assertEqual(set(fork_plan["recompute_steps"]), {"blk__b", "blk", "tail"})

        # 3. Programmatic `inline_step` unpacks `blk` into `blk__a` and `blk__b` and rewires `tail`
        with closing(memory.connect(self.db)) as conn:
            with self.assertRaisesRegex(scenario_format.FormatError, "aggregated result"):
                scenario_compose.inline_step(parent_def, "blk", lambda sid, scope=None: scenarios.resolve(conn, sid, scope=scope))
            parent_def["steps"][1]["params"]["text"] = "Continue"
            unpacked = scenario_compose.inline_step(
                parent_def, "blk",
                lambda sid, scope=None: scenarios.resolve(conn, sid, scope=scope),
            )
        self.assertEqual([s["id"] for s in unpacked["steps"]], ["blk__a", "blk__b", "tail"])
        tail_step = unpacked["steps"][2]
        self.assertEqual(tail_step["needs"], ["blk__b"])
        self.assertEqual(tail_step["params"]["text"], "Continue")

        # 4. Export & 2-step `--inspect` / `--trust-sha256` import surfaces `sub_scenarios`
        bundle_path = self.root / "exported-parent.json"
        exp = self.cli("scenario", "export", "skip-and-fork-parent", "--out", str(bundle_path))
        self.assertEqual(len(exp["security_summary"]["sub_scenarios"]), 1)
        self.assertEqual(exp["security_summary"]["sub_scenarios"][0]["scenario"], "two-step-block")

        insp = self.cli("scenario", "import", str(bundle_path), "--project", "svc", "--inspect")
        self.assertTrue(insp["requires_trust"])
        self.assertEqual(insp["security_summary"]["sub_scenarios"][0]["scenario"], "two-step-block")

        # Without --trust-sha256 -> trust_required
        untrusted = self.cli("scenario", "import", str(bundle_path), "--project", "svc", ok=False)
        self.assertEqual(untrusted["code"], "trust_required")

        # With --trust-sha256 -> imported
        imp = self.cli(
            "--project-path", str(self.repo),
            "scenario", "import", str(bundle_path), "--project", "svc",
            "--trust-sha256", insp["sha256"],
        )
        self.assertEqual(imp["status"], "created")

    def test_gate_c_backend_regressions_and_mutant_killers(self):
        # 1. Kills M7 (`scenario_format.py:995`): save-time normalize() rejects composite or filtered secrets in scenario.params.inputs
        for bad_sec_val in ("Bearer {{inputs.tok}}", "{{inputs.tok | shell}}"):
            bad_def = {
                "format": "richi-scenario",
                "format_version": 1,
                "id": "bad-sec-save-time",
                "title": "Bad secret save time",
                "inputs": {"tok": {"type": "secret", "title": "Token", "required": True}},
                "steps": [{
                    "id": "call",
                    "type": "scenario",
                    "title": "Call",
                    "needs": [],
                    "params": {"scenario": "some-block", "inputs": {"api_key": bad_sec_val}},
                }],
            }
            with self.assertRaises(scenario_format.FormatError) as ctx_m7:
                scenario_format.normalize(bad_def)
            self.assertIn("secret", str(ctx_m7.exception).lower())

        # 2. Kills M5 (`scenario_compose.py:544`): 2-level `Root -> OuterBlock(inputs) -> InnerBlock(inputs)` forwarding
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "inner-leaf-blk",
            "title": "Inner Leaf Block",
            "tags": ["block"],
            "inputs": {
                "label": {"type": "string", "title": "Label", "required": True},
                "upstream_note": {"type": "string", "title": "Upstream Note", "required": True},
                "leaf_secret": {"type": "secret", "title": "Leaf Secret", "required": True},
            },
            "steps": [{
                "id": "exec",
                "type": "command",
                "title": "Inner exec",
                "needs": [],
                "params": {
                    "command": "run-leaf {{inputs.label | shell}} {{inputs.upstream_note | shell}} {{inputs.leaf_secret | shell}}"
                },
            }],
        })
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "outer-mid-blk",
            "title": "Outer Mid Block",
            "tags": ["block"],
            "inputs": {
                "mid_topic": {"type": "string", "title": "Mid Topic", "required": True},
                "mid_secret": {"type": "secret", "title": "Mid Secret", "required": True},
            },
            "steps": [
                {
                    "id": "prep",
                    "type": "instruction",
                    "title": "Outer prep",
                    "needs": [],
                    "params": {"text": "Prep for {{inputs.mid_topic}}"},
                },
                {
                    "id": "leaf",
                    "type": "scenario",
                    "title": "Call inner leaf",
                    "needs": ["prep"],
                    "params": {
                        "scenario": "inner-leaf-blk",
                        "inputs": {
                            "label": "topic:{{inputs.mid_topic}}",
                            "upstream_note": "{{steps.prep.summary}}",
                            "leaf_secret": "{{inputs.mid_secret}}",
                        },
                    },
                },
            ],
        })
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "root-two-level",
            "title": "Root Two Level",
            "inputs": {
                "root_topic": {"type": "string", "title": "Root Topic", "required": True},
                "root_secret": {"type": "secret", "title": "Root Secret", "required": True},
            },
            "steps": [{
                "id": "outer",
                "type": "scenario",
                "title": "Call outer",
                "needs": [],
                "params": {
                    "scenario": "outer-mid-blk",
                    "inputs": {
                        "mid_topic": "{{inputs.root_topic}}",
                        "mid_secret": "{{inputs.root_secret}}",
                    },
                },
            }],
        })
        r_2lvl = self.cli(
            "scenario", "run", "root-two-level",
            "--input", "root_topic=billing-v2",
            "--secret-env", "root_secret=TEST_2LVL_SEC",
            env_extra={"TEST_2LVL_SEC": "s3cr3t-xyz"},
        )["run_id"]
        st_prep = self.cli("scenario", "next", r_2lvl, "--claim")["step"]
        self.assertEqual(st_prep["id"], "outer__prep")
        self.assertIn("billing-v2", st_prep["text"])
        self.cli(
            "scenario", "report", r_2lvl, "outer__prep", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "prep-done"}),
        )
        st_leaf = self.cli(
            "scenario", "next", r_2lvl, "--claim",
            "--secret-env", "root_secret=TEST_2LVL_SEC",
            env_extra={"TEST_2LVL_SEC": "s3cr3t-xyz"},
        )["step"]
        self.assertEqual(st_leaf["id"], "outer__leaf__exec")
        import shlex
        self.assertEqual(
            shlex.split(st_leaf["command"]),
            ["run-leaf", "topic:billing-v2", "prep-done", "s3cr3t-xyz"],
        )

        # 3. Kills M4 (`scenario_compose.py:805`): sequential block `s1 -> s2` terminal sink supersedes non-sink list/summary
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "seq-sink-blk",
            "title": "Sequential Sink Block",
            "tags": ["block"],
            "steps": [
                {"id": "s1", "type": "instruction", "title": "Draft", "needs": [], "params": {"text": "draft"}},
                {"id": "s2", "type": "instruction", "title": "Final", "needs": ["s1"], "params": {"text": "final"}},
            ],
        })
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "seq-sink-parent",
            "title": "Sequential Sink Parent",
            "steps": [
                {"id": "blk", "type": "scenario", "title": "Seq Block", "needs": [], "params": {"scenario": "seq-sink-blk"}},
                {"id": "after", "type": "instruction", "title": "After", "needs": ["blk"], "params": {"text": "{{steps.blk.summary}}"}},
            ],
        })
        r_seq = self.cli("scenario", "run", "seq-sink-parent")["run_id"]
        self.cli("scenario", "next", r_seq, "--claim")
        self.cli(
            "scenario", "report", r_seq, "blk__s1", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "draft-s1", "data": {"items": ["old"], "s1_meta": 7}}),
        )
        self.cli("scenario", "next", r_seq, "--claim")
        self.cli(
            "scenario", "report", r_seq, "blk__s2", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "final-s2", "data": {"items": ["new"]}}),
        )
        with closing(memory.connect(self.db)) as conn:
            seq_blk_res = json.loads(
                conn.execute("SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'blk'", (r_seq,)).fetchone()[0]
            )
        self.assertEqual(seq_blk_res["summary"], "final-s2")
        self.assertEqual(seq_blk_res["data"]["items"], ["new"])
        self.assertEqual(seq_blk_res["data"]["s1_meta"], 7)

        # 4. DB-04 + DB-07 (`GA-03`, `GA-06`, `B-06.2`): scientific-notation float `1e-5`, CRLF in text condition,
        #    out-of-range `1e20` -> clean FormatError, unbound optional relational condition under parent_if=false,
        #    and `if`-guarded empty `multiselect` matrix `default: []`!
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "cond-matrix-edge-blk",
            "title": "Cond & Matrix Edge Block",
            "tags": ["block"],
            "inputs": {
                "eps": {"type": "number", "title": "Eps", "default": 1e-5},
                "note": {"type": "text", "title": "Note", "default": "line1\r\nline2"},
                "limit": {"type": "number", "title": "Optional Limit", "required": False},
                "targets": {"type": "multiselect", "title": "Targets", "options": ["a", "b"], "default": []},
            },
            "steps": [
                {
                    "id": "check_eps",
                    "type": "instruction",
                    "title": "Eps",
                    "needs": [],
                    "if": "inputs.eps > 0 and inputs.note != ''",
                    "params": {"text": "eps ok"},
                },
                {
                    "id": "opt_rel",
                    "type": "instruction",
                    "title": "Optional relational",
                    "needs": [],
                    "if": "false",
                    "params": {"text": "guarded"},
                },
                {
                    "id": "mat_step",
                    "type": "instruction",
                    "title": "Guarded empty matrix",
                    "needs": ["check_eps"],
                    "if": "inputs.targets",
                    "matrix": {"t": "{{inputs.targets}}"},
                    "params": {"text": "Target {{matrix.t}}"},
                },
            ],
        })
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "cond-matrix-parent",
            "title": "Cond & Matrix Parent",
            "steps": [
                {"id": "b1", "type": "scenario", "title": "Active", "needs": [], "params": {"scenario": "cond-matrix-edge-blk"}},
            ],
        })
        plan_cm = self.cli("scenario", "plan", "cond-matrix-parent")
        self.assertTrue(plan_cm["ready_to_run"])
        r_cm = self.cli("scenario", "run", "cond-matrix-parent")["run_id"]
        cl_eps = self.cli("scenario", "next", r_cm, "--claim")["step"]
        self.assertEqual(cl_eps["id"], "b1__check_eps")
        rep_cm = self.cli(
            "scenario", "report", r_cm, "b1__check_eps", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "eps verified"}),
        )
        self.assertEqual(rep_cm["run_status"], "done")
        st_cm = {s["id"]: s["status"] for s in self.cli("scenario", "status", r_cm)["steps"]}
        self.assertEqual(st_cm["b1__mat_step"], "skipped")
        self.assertEqual(st_cm["b1"], "done")

        # Out-of-range float `1e20` in condition raises clean `invalid_scenario` (not uncaught TemplateError)
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "huge-float-parent",
            "title": "Huge Float",
            "steps": [{
                "id": "b",
                "type": "scenario",
                "title": "Huge",
                "needs": [],
                "params": {"scenario": "cond-matrix-edge-blk", "inputs": {"eps": 1e20}},
            }],
        })
        err_huge = self.cli("scenario", "plan", "huge-float-parent", ok=False)
        self.assertEqual(err_huge["code"], "invalid_scenario")

        # Unbound optional relational condition `inputs.limit > 0` short-circuits under `parent_if: "false"`
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "opt-rel-blk",
            "title": "Opt Rel Block",
            "inputs": {"limit": {"type": "number", "title": "Limit", "required": False}},
            "steps": [{"id": "s", "type": "instruction", "title": "S", "needs": [], "if": "inputs.limit > 0", "params": {"text": "x"}}],
        })
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "opt-rel-guarded-parent",
            "title": "Guarded Parent",
            "steps": [{"id": "b", "type": "scenario", "title": "B", "needs": [], "if": "false", "params": {"scenario": "opt-rel-blk"}}],
        })
        self.assertTrue(self.cli("scenario", "plan", "opt-rel-guarded-parent")["ready_to_run"])

        # 5. DB-05 + DB-09.1 (`B-03`, `GA-09.1`): `fork --use-latest` recomputes block finalizer when block v2 removes step `b`
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "evolving-blk",
            "title": "Evolving Block",
            "tags": ["block"],
            "steps": [
                {"id": "a", "type": "instruction", "title": "A", "needs": [], "params": {"text": "do a"}},
                {"id": "b", "type": "instruction", "title": "B", "needs": ["a"], "params": {"text": "do b"}},
            ],
        })
        self._add_scenario({
            "format": "richi-scenario",
            "format_version": 1,
            "id": "evolving-parent",
            "title": "Evolving Parent",
            "steps": [
                {"id": "blk", "type": "scenario", "title": "Block", "needs": [], "params": {"scenario": "evolving-blk"}},
                {"id": "tail", "type": "instruction", "title": "Tail", "needs": ["blk"], "params": {"text": "Got {{steps.blk.summary}}"}},
            ],
        })
        r_ev1 = self.cli("scenario", "run", "evolving-parent")["run_id"]
        for sid, summ in (("blk__a", "from_A"), ("blk__b", "STALE_FROM_DELETED_B"), ("tail", "done_v1")):
            self.cli("scenario", "next", r_ev1, "--claim")
            self.cli("scenario", "report", r_ev1, sid, "--json", "-", stdin_text=json.dumps({"status": "done", "summary": summ}))

        # Update `evolving-blk` to v2 removing step `b`
        blk_shown = self.cli("scenario", "show", "evolving-blk")
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({
                "action": "update",
                "id": "evolving-blk",
                "scope": "global",
                "expected_updated_at": blk_shown["updated_at"],
                "definition": {
                    "format": "richi-scenario",
                    "format_version": 1,
                    "id": "evolving-blk",
                    "title": "Evolving Block v2",
                    "tags": ["block"],
                    "steps": [
                        {"id": "a", "type": "instruction", "title": "A", "needs": [], "params": {"text": "do a"}},
                    ],
                },
            }),
        )
        fk_preview = self.cli("scenario", "fork", r_ev1, "--from", "tail", "--use-latest", "--dry-run")
        self.assertEqual(fk_preview["frozen_steps"], ["blk__a"])
        self.assertEqual(fk_preview["recompute_steps"], ["blk", "tail"])

        fk_res = self.cli("scenario", "fork", r_ev1, "--from", "tail", "--use-latest")
        fk_rid = fk_res["run_id"]
        tail_v2 = self.cli("scenario", "next", fk_rid, "--claim")["step"]
        self.assertEqual(tail_v2["id"], "tail")
        self.assertEqual(tail_v2["text"], "Got from_A")
        self.assertNotIn("STALE_FROM_DELETED_B", tail_v2["text"])

        # Verify scenario_sha256 consistency on prod and fork runs
        parent_sha = self.cli("scenario", "show", "evolving-parent")["sha256"]
        with closing(memory.connect(self.db)) as conn:
            sha_r1 = conn.execute("SELECT scenario_sha256 FROM scenario_runs WHERE id = ?", (r_ev1,)).fetchone()[0]
            sha_fk = conn.execute("SELECT scenario_sha256 FROM scenario_runs WHERE id = ?", (fk_rid,)).fetchone()[0]
        self.assertEqual(sha_r1, parent_sha)
        self.assertEqual(sha_fk, parent_sha)

        # 6. DB-01.3 (`B-01.3`): `serve.scenarios_change` sets sanitized provenance on BOTH add and update
        upd_import = json.loads(serve.scenarios_change({"action": "update", "id": "x", "source": "map-import"}).decode("utf-8"))
        self.assertEqual(upd_import["source"], serve.RULES_SOURCE + ":import")
        upd_local = json.loads(serve.scenarios_change({"action": "update", "id": "x", "source": "spoofed"}).decode("utf-8"))
        self.assertEqual(upd_local["source"], serve.RULES_SOURCE)


class ScenarioBlocksPureJsTests(unittest.TestCase):
    def test_pure_js_block_lint_unpack_extract_replace_and_portable_bundle(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        scn_src = SCENARIOS_JS.read_text(encoding="utf-8")
        blk_src = BLOCKS_JS.read_text(encoding="utf-8")
        m_scn = re.search(r"// scenarios-pure: begin\..*?// scenarios-pure: end\.", scn_src, re.S)
        m_blk = re.search(r"// scenario-blocks-pure: begin\..*?// scenario-blocks-pure: end\.", blk_src, re.S)
        self.assertIsNotNone(m_scn)
        self.assertIsNotNone(m_blk)

        script = m_scn.group(0) + "\n" + m_blk.group(0) + r"""
const assert = require('assert');

// 1. scenarioIsBlock + Normalize + Validate
const blockA = scenarioNormalizeDraft({
  id: 'preflight-block',
  title: 'Preflight Block',
  tags: ['block', 'memory'],
  inputs: {
    topic: { type: 'string', title: 'Topic', required: true },
    token: { type: 'secret', title: 'Token', required: false },
  },
  steps: [
    { id: 'brief', type: 'memory.brief', title: 'Brief', needs: [], params: { question: '{{inputs.topic}}' } },
    { id: 'cmd', type: 'command', title: 'Run check', needs: ['brief'], params: { command: 'check {{inputs.topic | shell}}' } },
  ],
});
assert.strictEqual(scenarioIsBlock(blockA), true);
assert.strictEqual(scenarioValidateDraft(blockA), '');

// Unscoped self-call is rejected by scenarioValidateDraft
const selfCall = scenarioNormalizeDraft({
  id: 'self-loop',
  title: 'Self Loop',
  steps: [{ id: 's1', type: 'scenario', title: 'Self', needs: [], params: { scenario: 'self-loop' } }],
});
assert.ok(String(scenarioValidateDraft(selfCall) || '').includes('сам себя'));

// Shadowed builtin wrapper (`scope: 'builtin'`) passes both validate & lint!
const shadowBuiltin = scenarioNormalizeDraft({
  id: 'preflight-block',
  title: 'Shadow wrapper',
  inputs: { topic: { type: 'string', title: 'Topic', required: true } },
  steps: [{
    id: 'base',
    type: 'scenario',
    title: 'Builtin base',
    needs: [],
    params: { scenario: 'preflight-block', scope: 'builtin', inputs: { topic: '{{inputs.topic}}' } },
  }],
});
assert.strictEqual(scenarioValidateDraft(shadowBuiltin), '');
const shadowLint = scenarioLintDraft(shadowBuiltin, null, [
  { id: 'preflight-block', scope: 'builtin', builtin: true, definition: blockA },
]);
assert.strictEqual(shadowLint.ok, true);

// 2. Lint catches missing required input, unknown input, secret mismatch, mutual cycle A -> B -> A, and depth > 5
const badCaller = scenarioNormalizeDraft({
  id: 'bad-caller',
  title: 'Bad Caller',
  inputs: { sec: { type: 'secret', title: 'Sec' } },
  steps: [{
    id: 'call',
    type: 'scenario',
    title: 'Call blockA',
    needs: [],
    params: {
      scenario: 'preflight-block',
      inputs: {
        unknown_key: '1',
        token: 'hardcoded',
      },
    },
  }],
});
const badLint = scenarioLintDraft(badCaller, null, [
  { id: 'preflight-block', scope: 'global', definition: blockA },
]);
assert.strictEqual(badLint.ok, false);
assert.ok(badLint.issues.some(w => w.severity === 'err' && w.message.includes('обязательный вход «topic»')), 'missing required input');
assert.ok(badLint.issues.some(w => w.severity === 'err' && w.message.includes('не объявляет входной параметр «unknown_key»')), 'unknown input');
assert.ok(badLint.issues.some(w => w.severity === 'err' && w.message.includes('Секретный вход «token»')), 'hardcoded secret');

const cycA = scenarioNormalizeDraft({
  id: 'cyc-a', title: 'A',
  steps: [{ id: 'b', type: 'scenario', title: 'B', needs: [], params: { scenario: 'cyc-b' } }],
});
const cycB = scenarioNormalizeDraft({
  id: 'cyc-b', title: 'B',
  steps: [{ id: 'a', type: 'scenario', title: 'A', needs: [], params: { scenario: 'cyc-a' } }],
});
const cycLint = scenarioLintDraft(cycA, null, [
  { id: 'cyc-a', scope: 'global', definition: cycA },
  { id: 'cyc-b', scope: 'global', definition: cycB },
]);
assert.ok(cycLint.issues.some(w => w.severity === 'err' && w.message.includes('цикл вложенности')));

// Depth 5 allowed, depth 6 flagged by lint
const depthRecords = [
  { id: 'd-leaf', scope: 'global', definition: scenarioNormalizeDraft({ id: 'd-leaf', title: 'Leaf', steps: [{ id: 'w', type: 'instruction', title: 'W', needs: [], params: { text: 'ok' } }] }) },
];
let prevDid = 'd-leaf';
for (let lvl = 5; lvl >= 1; lvl--) {
  const curDid = 'd-l' + lvl;
  depthRecords.push({
    id: curDid,
    scope: 'global',
    definition: scenarioNormalizeDraft({ id: curDid, title: 'L' + lvl, steps: [{ id: 's', type: 'scenario', title: 'Call', needs: [], params: { scenario: prevDid } }] }),
  });
  prevDid = curDid;
}
const d5Def = depthRecords.find(r => r.id === 'd-l1').definition;
assert.strictEqual(scenarioLintDraft(d5Def, null, depthRecords).ok, true, 'depth 5 must pass JS lint');
const d6Def = scenarioNormalizeDraft({ id: 'd-l0', title: 'L0', steps: [{ id: 's', type: 'scenario', title: 'Call', needs: [], params: { scenario: 'd-l1' } }] });
const d6Lint = scenarioLintDraft(d6Def, null, depthRecords);
assert.strictEqual(d6Lint.ok, false);
assert.ok(d6Lint.issues.some(w => w.severity === 'err' && w.message.includes('глубина вложенности')));

// 4. scenarioCanReplaceSubgraph + scenarioExtractBlockFromSteps + scenarioReplaceStepsWithBlock
const fourStep = scenarioNormalizeDraft({
  id: 'four-step',
  title: 'Four Step',
  inputs: { branch: { type: 'string', title: 'Branch', required: true } },
  steps: [
    { id: 's1', type: 'instruction', title: 'S1', needs: [], params: { text: 'Start {{inputs.branch}}' } },
    { id: 's2', type: 'instruction', title: 'S2', needs: ['s1'], params: { text: 'Mid {{steps.s1.summary}} on {{inputs.branch}}' } },
    { id: 's3', type: 'command', title: 'S3', needs: ['s2'], params: { command: 'verify {{steps.s2.summary | shell}} {{steps.s1.summary | shell}}' } },
    { id: 's4', type: 'instruction', title: 'S4', needs: ['s3'], params: { text: 'Done {{steps.s3.summary}}' } },
  ],
});
// Non-convex selection [s1, s3] (skipping intermediate s2) MUST reject in-place replacement!
const nonConvex = scenarioCanReplaceSubgraph(fourStep.steps, ['s1', 's3']);
assert.strictEqual(nonConvex.ok, false);

// Convex selection [s2, s3] extracts cleanly, synthesizes upstream input from s1, and replaces in-place!
const extracted = scenarioExtractBlockFromSteps(fourStep, ['s2', 's3'], {
  id: 'mid-verify-block',
  title: 'Mid Verify Block',
  tags: ['qa'],
});
assert.strictEqual(extracted.canReplace.ok, true);
assert.ok(extracted.blockDef.tags.includes('block'));
assert.ok(extracted.blockDef.inputs.branch, 'forwarded parent input branch');
assert.strictEqual(scenarioValidateDraft(extracted.blockDef), '', 'extracted block validates: ' + scenarioValidateDraft(extracted.blockDef));

const replaced = scenarioReplaceStepsWithBlock(
  fourStep, ['s2', 's3'], 'mid_verify', extracted.blockDef, extracted.callBindings, 'global'
);
assert.deepStrictEqual(replaced.draft.steps.map(s => s.id), ['s1', 'mid_verify', 's4']);
assert.deepStrictEqual(replaced.draft.steps[1].needs, ['s1']);
assert.deepStrictEqual(replaced.draft.steps[2].needs, ['mid_verify']);
assert.ok(replaced.draft.steps[2].params.text.includes('{{steps.mid_verify.summary}}'));
assert.strictEqual(scenarioValidateDraft(replaced.draft), '');
const repLint = scenarioLintDraft(replaced.draft, null, [
  { id: 'mid-verify-block', scope: 'global', definition: extracted.blockDef },
]);
assert.strictEqual(repLint.ok, true);

// 5. Portable JSON bundle export/import helpers + surface summary
const bundle = scenarioBuildPortableBundle(extracted.blockDef, { ensureBlockTag: true });
const reparsed1 = scenarioParsePortableBundle(JSON.stringify(bundle));
assert.strictEqual(reparsed1.definition.id, 'mid-verify-block');
const reparsed2 = scenarioParsePortableBundle(JSON.stringify({ sha256: '0'.repeat(64), definition: bundle }));
assert.strictEqual(reparsed2.definition.id, 'mid-verify-block');
const surf = scenarioSummarizeImportSurface(replaced.draft);
assert.strictEqual(surf.subScenarios.length, 1);
assert.strictEqual(surf.subScenarios[0].scenario, 'mid-verify-block');
assert.strictEqual(surf.requiresTrust, true);
assert.deepEqual(surf.subScenarios[0].inputs,extracted.callBindings);
const recordSurface=scenarioSummarizeImportSurface({steps:[{id:'rec',type:'memory.record',
  params:{entry_id:'fact:foo',title:'New title',summary:'Full text'}}]});
const rec=recordSurface.memoryRecords[0];
assert.deepEqual([rec.entryId,rec.title,rec.summary],['fact:foo','New title','Full text']);

// 6. DB-01: scenarioImportCommands emits 2-step `scenario import --inspect` + `--trust-sha256` (never `scenario apply`)
const impCli = scenarioImportCommands(extracted.blockDef, {
  fileName: 'mid-verify-block.richi-block.json',
  scope: 'project',
  projectId: 'svc-a',
  replace: true,
  mapStore: ['--workspace', 'demo'],
});
assert.ok(impCli.includes('scenario import mid-verify-block.richi-block.json --project svc-a --inspect'), impCli);
assert.ok(impCli.includes('scenario import mid-verify-block.richi-block.json --project svc-a --replace --trust-sha256 <SHA256_FROM_INSPECT>'), impCli);
assert.ok(!impCli.includes('scenario apply'), 'must never emit scenario apply for external import');

// 7. DB-02 + DB-08: Project-scope isolation, type mismatch lint, and 100-step expanded cap in scenarioLintDraft
const svcBPrivate = {
  id: 'svc-b-only',
  scope: 'project',
  project_id: 'svc-b',
  definition: scenarioNormalizeDraft({
    id: 'svc-b-only', title: 'SVC-B Private', tags: ['block'],
    steps: [{ id: 's', type: 'instruction', title: 'S', needs: [], params: { text: 'secret b' } }],
  }),
};
const svcACaller = scenarioNormalizeDraft({
  id: 'svc-a-caller', title: 'SVC-A Caller',
  steps: [{ id: 'c', type: 'scenario', title: 'Call B', needs: [], params: { scenario: 'svc-b-only' } }],
});
const crossProjLint = scenarioLintDraft(svcACaller, null, [svcBPrivate], { scope: 'project', projectId: 'svc-a' });
assert.ok(crossProjLint.issues.some(w => w.severity === 'warn' && w.message.includes('не найден в доступной области')), 'svc-b block must not resolve in svc-a');

const globalReqProj = scenarioNormalizeDraft({
  id: 'glob-bad', title: 'Glob Bad',
  steps: [{ id: 'c', type: 'scenario', title: 'Call proj', needs: [], params: { scenario: 'svc-b-only', scope: 'project' } }],
});
const globProjLint = scenarioLintDraft(globalReqProj, null, [svcBPrivate], { scope: 'global' });
assert.strictEqual(globProjLint.ok, false);

const typedBlk = {
  id: 'typed-blk', scope: 'global',
  definition: scenarioNormalizeDraft({
    id: 'typed-blk', title: 'Typed', tags: ['block'],
    inputs: { count: { type: 'number', title: 'Count', required: true } },
    steps: [{ id: 's', type: 'instruction', title: 'S', needs: [], params: { text: 'ok' } }],
  }),
};
const badTypeCaller = scenarioNormalizeDraft({
  id: 'bad-type', title: 'Bad Type',
  steps: [{ id: 'c', type: 'scenario', title: 'Call', needs: [], params: { scenario: 'typed-blk', inputs: { count: 'not-a-number' } } }],
});
const badTypeLint = scenarioLintDraft(badTypeCaller, null, [typedBlk], { scope: 'global' });
assert.strictEqual(badTypeLint.ok, false);
assert.ok(badTypeLint.issues.some(w => w.severity === 'err' && w.message.includes('number')));

// 8. DB-03 (`B-02` + `GA-04` + `B-04`):
// 8c. `verified_by` guard in `scenarioCanReplaceSubgraph`, plus `matrix`, `checks[].path`, and `| join` in Extract/Replace/Unpack!
const gateAndRecord = scenarioNormalizeDraft({
  id: 'gate-rec',
  title: 'Gate & Record',
  inputs: { angles: { type: 'multiselect', title: 'Angles', options: ['sec', 'perf'], default: ['sec'] } },
  steps: [
    { id: 'prep', type: 'instruction', title: 'Prep', needs: [], params: { text: 'prep' } },
    {
      id: 'scan',
      type: 'instruction',
      title: 'Scan',
      needs: ['prep'],
      if: '1 == 1',
      matrix: { a: '{{inputs.angles}}' },
      params: { text: 'Files: {{steps.prep.files | join(", ")}}' },
      checks: [{ kind: 'file_exists', path: 'reports/{{steps.prep.summary}}.json' }],
    },
    { id: 'approve', type: 'gate', title: 'Approve', needs: ['scan'], params: { question: 'OK?', options: ['yes', 'no'] } },
    {
      id: 'rec',
      type: 'memory.record',
      title: 'Rec',
      needs: ['approve'],
      params: { kind: 'decision', knowledge_state: 'confirmed', verified_by: 'approve', title: 'T', summary: '{{steps.approve.summary}}' },
    },
    {
      id: 'verify_out',
      type: 'instruction',
      title: 'Verify file',
      needs: ['rec'],
      params: { text: 'Verify output' },
      checks: [{ kind: 'file_exists', path: 'out/{{steps.scan.summary}}.txt' }],
    },
  ],
});
assert.strictEqual(scenarioCanReplaceSubgraph(gateAndRecord.steps, ['approve']).ok, false, 'cannot replace gate referenced by unselected verified_by');
const extScan = scenarioExtractBlockFromSteps(gateAndRecord, ['scan'], { id: 'scan-blk', title: 'Scan Block' });
assert.ok(extScan.blockDef.inputs.angles, 'matrix input angles preserved in extracted block');
assert.ok(Object.values(extScan.callBindings).some(v => v.includes('join(", ")')), 'join filter moved to callBindings: ' + JSON.stringify(extScan.callBindings));
const repScan = scenarioReplaceStepsWithBlock(gateAndRecord, ['scan'], 'scan_node', extScan.blockDef, extScan.callBindings, 'global');
assert.ok(repScan.draft.steps.find(s => s.id === 'verify_out').checks[0].path.includes('{{steps.scan_node.summary}}'), 'outer checks[].path rewritten on replace');

// Show the exact report used for a memory write before confirming an import.
const previews = ['prep', 'scan', ''].map(source => {
  const draft = JSON.parse(JSON.stringify(gateAndRecord));
  if(source) draft.steps.find(s => s.id === 'rec').params.evidence_from = source;
  const {definition, surface} = scenarioParsePortableBundle(JSON.stringify(draft));
  const [record] = surface.memoryRecords;
  assert.equal(record.evidenceFrom, source);
  const text = scenarioImportRecordText(record);
  assert.ok(text.includes('verified_by: approve'));
  if(source){
    assert.ok(text.includes('«'+source+'» (evidence_from)'));
    assert.ok(text.includes('артефакты') && text.includes('замеры'));
  }else{
    assert.ok(!text.includes('evidence_from'));
  }
  return {definition, record, text};
});
assert.notEqual(previews[0].text, previews[1].text);
console.log(JSON.stringify(previews));

""";
        proc = subprocess.run([node, "-"], input=script, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"Node pure JS tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        for preview in json.loads(proc.stdout):
            [record] = scenario_eval.security_summary(preview["definition"])["memory_records"]
            self.assertEqual(record.get("evidence_from", ""), preview["record"]["evidenceFrom"])
            self.assertEqual(record["verified_by"], preview["record"]["verifiedBy"])


if __name__ == "__main__":
    unittest.main()
