"""Contracts between stored block definitions and between compiled blocks and forked runs."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cli_environment import cli_environment
from richi import memory, scenarios


def instruction(name, needs=(), **fields):
    return {"id": name, "type": "instruction", "title": name, "needs": list(needs),
            "params": {"text": name}, **fields}


def block(name, target, needs=(), **params):
    return {"id": name, "type": "scenario", "title": name, "needs": list(needs),
            "params": {"scenario": target, **params}}


def definition(name, *steps, inputs=None):
    return {"format": "richi-scenario", "format_version": 1, "id": name, "title": name,
            "steps": list(steps), "inputs": inputs or {}}


def child(input_type):
    return definition("child", instruction("work"), inputs={"token": {"type": input_type, "title": "Token"}})


class BlockContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        env = patch.dict(os.environ, cli_environment(root), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.db = root / "memory.sqlite3"
        self.cli("init")
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            for project_id in ("alpha", "beta"):
                memory.project_put(conn, {"id": project_id, "name": project_id})

    def cli(self, *args, data=None, ok=True, agent=None):
        out, err = io.StringIO(), io.StringIO()
        env = {"claude": {"CLAUDECODE": "1"}, "codex": {"CODEX_THREAD_ID": "block-test"}}
        with patch.dict(os.environ, env.get(agent, {})), patch("sys.stdin", io.StringIO(json.dumps(data))), \
                redirect_stdout(out), redirect_stderr(err):
            code = memory.main(["--db", str(self.db), "--chat", (agent or "claude") + ":block-test", *args])
        self.assertEqual(code == 0, ok, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue() if ok else err.getvalue())

    def save(self, payload, project=None, previous=None, ok=True):
        change = {"action": "add", "scope": "global", "definition": payload}
        if project is not None:
            change.update(scope="project", project=project)
        if previous is not None:
            change.update(action="update", expected_updated_at=previous["updated_at"])
        return self.cli("scenario", "apply", "--json", "-", data=change, ok=ok)

    def test_scoped_bindings_and_forward_reference_creation(self):
        parent = definition("parent", block("call", "child", inputs={"token": "example-literal"}))
        self.save(parent, project="alpha")
        self.assertIn("secret", self.save(child("secret"), project="alpha", ok=False)["error"])
        self.save(child("secret"), project="beta")
        old = self.save(child("string"))["scenario"]
        self.assertIn("parent", self.save(child("secret"), previous=old, ok=False)["error"])
        self.assertIn("secret", self.save(parent, ok=False)["error"])

        # An explicit global scope bypasses the project's secret override.
        parent["steps"][0]["params"]["scope"] = "global"
        self.save(parent)
        self.save(parent, project="beta")
        with closing(memory.connect(self.db)) as conn:
            self.assertIsNone(scenarios.resolve(conn, "child", "alpha", scope="project"))
            self.assertEqual(scenarios.resolve(conn, "child")["updated_at"], old["updated_at"])

    def test_secret_on_shadow_removal_and_project_override(self):
        self.save(child("secret"))
        project_child = self.save(child("string"), project="alpha")["scenario"]
        parent = definition("parent", block("call", "child", inputs={"token": "alpha-example"}))
        self.save(parent, project="alpha")
        remove = {"action": "remove", "scope": "project", "project": "alpha",
                  "id": "child", "expected_updated_at": project_child["updated_at"]}
        self.assertIn("secret", self.cli("scenario", "apply", "--json", "-", data=remove, ok=False)["error"])
        self.assertEqual(self.cli("scenario", "show", "child", "--project", "alpha")["scope"], "project")

        # A global caller can be run in alpha, even if a different project overrides the same parent ID.
        self.save(definition("outer", block("call", "future", inputs={"token": "demo"})))
        self.save(definition("outer", instruction("other")), project="alpha")
        secret_override = child("secret")
        secret_override["id"] = "future"
        self.assertIn("outer", self.save(secret_override, project="alpha", ok=False)["error"])

    def test_rejected_literal_never_enters_history_and_legacy_drift_is_visible(self):
        self.save(child("secret"))
        parent = definition("parent", block("call", "child", inputs={"token": "example-never-store"}))
        error = self.save(parent, ok=False)
        self.assertNotIn("example-never-store", error["error"])
        with closing(memory.connect(self.db)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM metadata WHERE value LIKE '%example-never-store%'").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM scenario_events WHERE scenario_id='parent'").fetchone())

        bad_builtin = definition("bad", block("call", "block-context-preflight", inputs={"unknown": "value"}))
        self.assertIn("unknown", self.save(bad_builtin, ok=False)["error"])
        self.save(definition("caller", block("call", "future", inputs={"unexpected": "value"})))
        self.save(definition("future", instruction("work")))
        shown = self.cli("scenario", "show", "caller")
        self.assertIn("does not declare", shown["referenced_scenarios"][0]["binding_error"])
        self.assertEqual(shown["missing_scenarios"], [])

    def report(self, run_id, status):
        step = self.cli("scenario", "next", run_id, "--claim")["step"]["id"]
        self.cli("scenario", "report", run_id, step, "--json", "-", data={"status": status, "summary": step})
        return step

    def test_block_entry_survives_handoff_and_child_keeps_its_own_condition(self):
        guard = "agent.id == 'codex'"
        gate = {"id": "gate", "type": "gate", "needs": ["work"], "params": {"question": "Approve?"}}
        for name, child_guard in (("required", {}), ("conditional", {"if": guard})):
            self.save(definition(name, instruction("work"), dict(gate, **child_guard)))
            self.save(definition("parent-" + name, instruction("prepare"),
                                 dict(block("call", name, ["prepare"]), **{"if": guard})))
            run = self.cli("scenario", "run", "parent-" + name, agent="claude")["run_id"]
            self.cli("scenario", "claim", run, "prepare", agent="codex")
            self.cli("scenario", "report", run, "prepare", "--json", "-", agent="codex",
                     data={"status": "done", "summary": "Prepared"})
            self.cli("scenario", "claim", run, "call__work", agent="claude")
            self.cli("scenario", "report", run, "call__work", "--json", "-", agent="claude",
                     data={"status": "done", "summary": "Worked"})
            result = self.cli("scenario", "status", run)
            states = {s["id"]: s["status"] for s in result["steps"]}
            if child_guard:
                self.assertEqual((states["call__gate"], states["call"], result["status"]), ("skipped", "done", "done"))
            else:
                self.assertEqual((states["call__gate"], result["status"]), ("waiting_human", "waiting"))
                self.assertEqual(self.cli("scenario", "answer", run, "call__gate", "yes")["run_status"], "done")
                fork = self.cli("scenario", "fork", run, "--from", "call__gate", agent="claude")
                self.assertIn("call__work", fork["frozen_steps"])
                states = {s["id"]: s["status"] for s in self.cli("scenario", "status", fork["run_id"])["steps"]}
                self.assertEqual(states["call__gate"], "waiting_human")
            # The same parent guard, false when the call becomes reachable.
            run = self.cli("scenario", "run", "parent-" + name, agent="codex")["run_id"]
            self.cli("scenario", "claim", run, "prepare", agent="claude")
            self.cli("scenario", "report", run, "prepare", "--json", "-", agent="claude",
                     data={"status": "done", "summary": "Prepared"})
            states = {s["id"]: s["status"] for s in self.cli("scenario", "status", run)["steps"]}
            self.assertEqual([states[k] for k in ("call__work", "call__gate", "call")], ["skipped"] * 3)

    def test_partially_executed_legacy_block_uses_frozen_guard_structure(self):
        guard = "agent.id == 'claude'"
        self.save(definition("legacy-child", instruction("work"),
                             {"id": "gate", "type": "gate", "needs": ["work"], "params": {"question": "Proceed?"}},
                             instruction("extra", ["gate"], **{"if": guard})))
        self.save(definition("legacy-parent", dict(block("call", "legacy-child"), **{"if": guard})))
        run = self.cli("scenario", "run", "legacy-parent", agent="claude")["run_id"]
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            snapshot = json.loads(conn.execute("SELECT definition_json FROM scenario_runs WHERE id=?", (run,)).fetchone()[0])
            for step in snapshot["steps"]:
                step.pop("_block_inputs", None)
                if step.get("_block_parent"):
                    step["if"] = ("(%s) and (%s)" % (guard, step["if"])) if "if" in step else guard
            conn.execute("UPDATE scenario_runs SET definition_json=?, meta_json='{}' WHERE id=?",
                         (json.dumps(snapshot), run))
        self.cli("scenario", "claim", run, "call__work", agent="codex")
        self.cli("scenario", "report", run, "call__work", "--json", "-", agent="codex",
                 data={"status": "done", "summary": "Worked"})
        result = self.cli("scenario", "status", run)
        self.assertEqual(result["status"], "waiting")
        self.cli("scenario", "answer", run, "call__gate", "yes", agent="codex")
        states = {s["id"]: s["status"] for s in self.cli("scenario", "status", run)["steps"]}
        self.assertEqual((states["call__extra"], states["call"]), ("skipped", "done"))

    def test_block_input_contract_validates_an_upstream_report_before_child_work(self):
        self.save(definition("deploy", instruction("work", params={"text": "Use {{inputs.env}}"}),
                             inputs={"env": {"type": "select", "options": ["stage", "test"], "required": True}}))
        choose = instruction("choose", outputs={"data": {"env": {"type": "string", "required": True}}})
        self.save(definition("release", choose, block("deploy", "deploy", ["choose"],
                                                      inputs={"env": "{{steps.choose.data.env}}"})))
        self.assertTrue(self.cli("scenario", "plan", "release")["ready_to_run"])
        for env in ("stage", "prod"):
            run = self.cli("scenario", "run", "release")["run_id"]
            self.cli("scenario", "claim", run, "choose")
            self.cli("scenario", "report", run, "choose", "--json", "-",
                     data={"status": "done", "summary": "Destination", "data": {"env": env}})
            nxt = self.cli("scenario", "next", run, "--claim")
            if env == "stage":
                self.assertEqual(nxt["step"]["text"], "Use stage")
            else:
                self.assertIsNone(nxt["step"])
                self.assertEqual(nxt["blocked"][0]["key"], "deploy__work")
                self.assertIn("must be one of", nxt["blocked"][0]["reason"])

    def test_legacy_dynamic_binding_without_frozen_contract_explains_how_to_continue(self):
        self.save(definition("child", instruction("work"), inputs={"env": {"type": "select", "options": ["stage"]}}))
        self.save(definition("parent", instruction("prepare"), block("call", "child", ["prepare"],
                             inputs={"env": "{{inputs.target}}"}), inputs={"target": {"type": "string"}}))
        run = self.cli("scenario", "run", "parent", "--input", "target=stage")["run_id"]
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            snapshot = json.loads(conn.execute("SELECT definition_json FROM scenario_runs WHERE id=?", (run,)).fetchone()[0])
            next(s for s in snapshot["steps"] if s["id"] == "call").pop("_block_inputs")
            conn.execute("UPDATE scenario_runs SET definition_json=? WHERE id=?", (json.dumps(snapshot), run))
        self.assertEqual(self.report(run, "done"), "prepare")
        result = self.cli("scenario", "next", run, "--claim")
        self.assertIsNone(result["step"])
        self.assertIn("no frozen input contract for env", result["blocked"][0]["reason"])

    def test_plan_warns_only_about_reachable_known_invalid_inputs(self):
        self.save(definition("select-child", instruction("work"),
                             inputs={"env": {"type": "select", "options": ["stage"], "required": True}}))
        call = block("child", "select-child", inputs={"env": "{{inputs.target}}"})
        specs = {"target": {"type": "string"}, "enabled": {"type": "boolean", "default": True}}
        self.save(definition("select-parent", dict(call, **{"if": "inputs.enabled"}), inputs=specs))
        for value, enabled, ready in (("stage", "true", True), ("prod", "true", False), ("prod", "false", True)):
            plan = self.cli("scenario", "plan", "select-parent", "--input", "target=" + value,
                            "--input", "enabled=" + enabled)
            self.assertEqual(plan["ready_to_run"], ready, plan)
        self.save(definition("late-call", dict(call, **{"if": "agent.id == 'codex'"}), inputs=specs))
        self.assertTrue(self.cli("scenario", "plan", "late-call", "--input", "target=prod")["ready_to_run"])

    def test_dynamic_input_uses_caller_context_after_handoff(self):
        self.save(definition("agent-task", instruction("work", params={"text": "{{inputs.owner}} / {{agent.id}}"}),
                             inputs={"owner": {"type": "select", "options": ["claude"]}}))
        self.save(definition("wrapper", block("call", "agent-task", inputs={"owner": "{{agent.id}}"})))
        run = self.cli("scenario", "run", "wrapper", agent="claude")["run_id"]
        step = self.cli("scenario", "next", run, "--claim", agent="codex")["step"]
        self.assertEqual(step["text"], "claude / codex")
        bad = self.cli("scenario", "run", "wrapper", agent="codex")
        self.assertEqual(bad["status"], "waiting")
        self.assertEqual(bad["steps"][0]["status"], "blocked")
        self.cli("scenario", "retry", bad["run_id"], "call__work", agent="claude")
        self.assertIsNone(self.cli("scenario", "next", bad["run_id"], "--claim", agent="claude")["step"])

    def test_latest_fork_reopens_approval_skipped_by_an_enclosing_block(self):
        self.save(definition("approve", {"id": "sign", "type": "gate", "params": {"question": "Ship?"}}))
        call = dict(block("call", "approve"), **{"if": "false"})
        parent = definition("release", call, instruction("finish", ["call"]))
        saved = self.save(parent)["scenario"]
        run = self.cli("scenario", "run", "release")["run_id"]
        call["if"] = "true"
        self.save(parent, previous=saved)
        for flags in (("--dry-run",), ()):
            result = self.cli("scenario", "fork", run, "--from", "finish", "--use-latest", *flags, ok=False)
            self.assertIn("Fork from 'call__sign'", result["error"])
        retry = self.cli("scenario", "fork", run, "--from", "call", "--use-latest")
        statuses = {s["id"]: s["status"] for s in self.cli("scenario", "status", retry["run_id"])["steps"]}
        self.assertEqual(statuses["call__sign"], "waiting_human")

    def test_nested_fork_recomputes_its_subtree_and_preserves_a_completed_sibling(self):
        leaf = definition("leaf", instruction("work"), instruction("disabled", **{"if": "false"}))
        saved = self.save(leaf)["scenario"]
        self.save(definition("middle", block("use", "leaf")))
        self.save(definition("outer", instruction("prep"), dict(block("left", "middle", ["prep"]), **{"if": "true"}),
                             block("right", "middle", ["prep"]), instruction("tail", ["left", "right"])))
        run = self.cli("scenario", "run", "outer")["run_id"]
        blocked = self.cli("scenario", "fork", run, "--from", "left", "--dry-run", ok=False)
        self.assertIn("prerequisite step 'prep'", blocked["error"])
        self.assertEqual({self.report(run, "done") for _ in range(4)},
                         {"prep", "left__use__work", "right__use__work", "tail"})
        steps = {step["id"]: step for step in self.cli("scenario", "status", run)["steps"]}
        self.assertEqual(steps["left__use__disabled"]["status"], "skipped")
        preview = self.cli("scenario", "fork", run, "--from", "left", "--dry-run")
        fork = self.cli("scenario", "fork", run, "--from", "left")
        self.assertEqual(fork["frozen_steps"], preview["frozen_steps"])
        self.assertEqual(set(fork["recompute_steps"]), {"left", "left__use", "left__use__work",
                                                        "left__use__disabled", "tail"})
        self.assertEqual(self.report(fork["run_id"], "failed"), "left__use__work")
        retry = self.cli("scenario", "fork", fork["run_id"], "--from", "left")
        self.assertEqual(self.report(retry["run_id"], "done"), "left__use__work")

        leaf["steps"].append(instruction("extra", ["work"]))
        self.save(leaf, previous=saved)
        latest = self.cli("scenario", "fork", run, "--from", "left", "--use-latest")
        self.assertIn("left__use__extra", latest["recompute_steps"])
        self.assertIn("right__use__work", latest["frozen_steps"])
        self.assertIn("prep", latest["frozen_steps"])
