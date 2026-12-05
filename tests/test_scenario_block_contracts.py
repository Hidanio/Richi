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

    def cli(self, *args, data=None, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO(json.dumps(data))), redirect_stdout(out), redirect_stderr(err):
            code = memory.main(["--db", str(self.db), "--chat", "claude:block-test", *args])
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
