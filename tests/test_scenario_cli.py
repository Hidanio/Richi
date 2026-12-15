"""End-to-end CLI tests for `richi scenario ...` on synthetic stores and repositories."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from cli_environment import cli_environment
from richi import memory


class ScenarioCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="richi-scn-cli-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "memory.sqlite3"
        self.repo = self.root / "service"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.repo, check=True)
        (self.repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)

        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "service", "--name", "Service")

    def cli(self, *args, chat="claude:chat-1", stdin_text=None, ok=True, extra_env=None):
        out, err = io.StringIO(), io.StringIO()
        env = cli_environment(self.root)
        if extra_env:
            env.update(extra_env)
        if chat is not None:
            env["RICHI_CHAT_ID"] = chat
        argv = ["--db", str(self.db), "--compact-json"] + list(args)
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            if stdin_text is not None:
                with mock.patch("sys.stdin", io.StringIO(stdin_text)):
                    code = memory.main(argv)
            else:
                code = memory.main(argv)
        raw = out.getvalue() if code == 0 else err.getvalue()
        payload = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
        if ok:
            self.assertEqual(code, 0, raw)
        else:
            self.assertNotEqual(code, 0, raw)
        return payload

    def test_map_definition_scope_is_independent_of_the_execution_project(self):
        from richi import scenario_findings

        scenario_id = "review"
        for scope in ("global", "project"):
            change = {"action": "add", "scope": scope, "definition": {
                "format": "richi-scenario", "format_version": 1, "id": scenario_id, "title": scope,
                "steps": [{"id": scope, "type": "instruction", "params": {"text": scope}}]}}
            if scope == "project":
                change["project"] = "service"
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))

        prefix = ("--project-path", str(self.repo), "scenario")
        for scope, first in (("global", "global"), ("project", "project"), ("builtin", "context")):
            with self.subTest(scope=scope):
                args = (scenario_id, "--definition-scope", scope)
                plan = self.cli(*prefix, "plan", *args)
                self.assertEqual((plan["scenario"]["scope"], plan["steps"][0]["id"]), (scope, first))
                # Only the built-in starts with memory.brief and needs a Git preflight.
                with mock.patch.object(scenario_findings, "resolve_brief_git_spec",
                                       wraps=scenario_findings.resolve_brief_git_spec) as git_spec:
                    started = self.cli(*prefix, "run", *args)
                    self.assertEqual(git_spec.called, scope == "builtin")
                stored = self.cli(*prefix, "status", started["run_id"])
                self.assertEqual((stored["scope"], stored["project_id"], stored["steps"][0]["id"]),
                                 (scope, "service", first))
                fork = (*prefix, "fork", started["run_id"], "--use-latest", "--from", first)
                self.assertIn(first, self.cli(*fork, "--dry-run")["recompute_steps"])
                with mock.patch.object(scenario_findings, "resolve_brief_git_spec",
                                       wraps=scenario_findings.resolve_brief_git_spec) as git_spec:
                    child = self.cli(*fork)
                    self.assertEqual(git_spec.called, scope == "builtin")
                self.assertEqual(child["scope"], scope)
                second = self.cli(*prefix, "fork", child["run_id"], "--use-latest", "--from", first)
                self.assertEqual(second["scope"], scope)

        default = self.cli("scenario", "run", scenario_id, "--project", "service")
        self.assertEqual(default["scope"], "project")
        self.assertEqual(default["steps"][0]["id"], "project")

    def test_latest_fork_rechecks_report_data_and_required_files(self):
        steps = [{"id": name, "type": "instruction", "params": {"text": name}} for name in ("build", "check")]
        steps[1]["needs"] = ["build"]
        definition = {"format": "richi-scenario", "format_version": 1, "id": "build-job", "title": "Build", "steps": steps}
        change = {"action": "add", "scope": "global", "definition": definition}
        saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
        original = self.cli("scenario", "run", "build-job")["run_id"]
        self.cli("scenario", "claim", original, "build")
        self.cli("scenario", "report", original, "build", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Built", "data": {"count": 2}}))
        fork = ("scenario", "fork", original, "--from", "check", "--use-latest")
        for outputs, compatible in (
            ({"data": {"size": {"type": "number", "required": True}}}, False),
            ({"data": {"count": {"type": "boolean"}}}, False),
            ({"files": {"required": True}}, False),
            ({"data": {"count": {"type": "number", "required": True}, "size": {"type": "number"}}}, True),
        ):
            with self.subTest(outputs=outputs):
                steps[0]["outputs"] = outputs
                change.update(action="update", expected_updated_at=saved["updated_at"])
                saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
                for args in (("--dry-run",), ()):
                    result = self.cli(*fork, *args, ok=compatible)
                    if compatible:
                        self.assertEqual(result["frozen_steps"], ["build"])
                    else:
                        self.assertEqual(result["code"], "invalid_state")
                        self.assertIn("Fork from 'build'", result["error"])
                        producer = self.cli("scenario", "fork", original, "--from", "build", "--use-latest", *args)
                        self.assertIn("build", producer["recompute_steps"])

    def test_latest_fork_reruns_steps_whose_report_checks_changed(self):
        collect = {"id": "collect", "type": "instruction", "params": {"text": "Collect samples"},
                   "outputs": {"data": {"samples": {"type": "list", "required": True}}}}
        definition = {"format": "richi-scenario", "format_version": 1, "id": "collect", "title": "Collect", "steps": [
            collect, {"id": "finish", "type": "instruction", "needs": ["collect"], "params": {"text": "Finish"}},
            {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Side"}}]}
        change = {"action": "add", "scope": "global", "definition": definition}
        saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
        run = self.cli("scenario", "run", "collect")["run_id"]
        report = {"status": "done", "summary": "Collected", "data": {"samples": []}}
        self.cli("scenario", "claim", run, "collect")
        self.cli("scenario", "report", run, "collect", "--json", "-", stdin_text=json.dumps(report))

        collect["checks"] = [{"kind": "min_items", "path": "samples", "count": 1}]
        change.update(action="update", expected_updated_at=saved["updated_at"])
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))
        for flags in (("--dry-run",), ()):
            frozen = self.cli("scenario", "fork", run, "--from", "finish", *flags)
            self.assertIn("collect", frozen["frozen_steps"])
            fork = ("scenario", "fork", run, "--use-latest", *flags)
            error = self.cli(*fork, "--from", "finish", ok=False)
            self.assertEqual(error["code"], "invalid_state")
            self.assertIn("Fork from 'collect'", error["error"])
            side = self.cli(*fork, "--from", "side")
            self.assertEqual(set(side["recompute_steps"]), {"collect", "finish", "side"})
            producer = self.cli(*fork, "--from", "collect")
            self.assertIn("collect", producer["recompute_steps"])

        rerun = producer["run_id"]
        self.cli("scenario", "claim", rerun, "collect")
        rejected = self.cli("scenario", "report", rerun, "collect", "--json", "-", stdin_text=json.dumps(report))
        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("min_items", str(rejected["reasons"]))
        report["data"]["samples"] = ["sample"]
        self.cli("scenario", "report", rerun, "collect", "--json", "-", stdin_text=json.dumps(report))
        for flags in (("--dry-run",), ()):
            same = self.cli("scenario", "fork", rerun, "--from", "finish", "--use-latest", *flags)
            self.assertIn("collect", same["frozen_steps"])

    def test_latest_fork_requires_current_work_before_reusing_an_approval(self):
        for changed in ("if", "needs", "params", "input"):
            with self.subTest(changed=changed):
                worker = {"id": "inspect", "type": "instruction", "if": "false" if changed == "if" else "true",
                          "needs": [], "params": {"text": "Inspect {{inputs.target | default('draft')}}"}}
                definition = {"format": "richi-scenario", "format_version": 1, "id": "job-" + changed, "title": "Job",
                              "inputs": {"target": {"type": "string"}}, "steps": [
                                  {"id": "prepare", "type": "instruction", "params": {"text": "Prepare"}}, worker,
                                  {"id": "approve", "type": "gate", "needs": ["inspect"], "params": {"question": "Approve?"}},
                                  {"id": "finish", "type": "instruction", "needs": ["approve"], "params": {"text": "Finish"}},
                                  {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Side"}}]}
                change = {"action": "add", "scope": "global", "definition": definition}
                saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
                run = self.cli("scenario", "run", definition["id"])["run_id"]
                for sid in (["prepare"] if changed == "if" else ["inspect", "prepare"]):
                    self.cli("scenario", "claim", run, sid)
                    self.cli("scenario", "report", run, sid, "--json", "-",
                             stdin_text=json.dumps({"status": "done", "summary": "Done"}))
                self.cli("scenario", "answer", run, "approve", "yes")
                definition["steps"][0]["title"] = "Updated display label"
                if changed == "input":
                    definition["inputs"]["target"]["default"] = "production"
                else:
                    alternatives = {"if": "true", "needs": ["prepare"], "params": {"text": "Inspect publication"}}
                    worker[changed] = alternatives[changed]
                change.update(action="update", expected_updated_at=saved["updated_at"])
                self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))

                for flags in (("--dry-run",), ()):
                    fork = ("scenario", "fork", run, "--use-latest", *flags)
                    error = self.cli(*fork, "--from", "finish", ok=False)
                    self.assertIn("Fork from 'inspect'", error["error"])
                    side = self.cli(*fork, "--from", "side")
                    self.assertIn("inspect", side["recompute_steps"])
                    self.assertIn("approve", side["recompute_steps"])
                    self.assertIn("prepare", side["frozen_steps"])
                    if not flags:
                        states = {s["id"]: s["status"] for s in self.cli("scenario", "status", side["run_id"])["steps"]}
                        self.assertEqual((states["inspect"], states["approve"], states["finish"]), ("ready", "pending", "pending"))

    def test_manual_skip_keeps_its_author_and_requires_review_of_changed_work(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                name = "manual-skip" if enabled else "conditional-skip"
                inspect = {"id": "inspect", "type": "instruction", "if": "true" if enabled else "false",
                           "params": {"text": "Check the draft"}}
                definition = {"format": "richi-scenario", "format_version": 1, "id": name, "title": name,
                              "steps": [inspect, {"id": "approve", "type": "gate", "needs": ["inspect"],
                                                  "params": {"question": "Publish?"}},
                                        {"id": "finish", "type": "instruction", "needs": ["approve"],
                                         "params": {"text": "Finish"}},
                                        {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Side"}}]}
                change = {"action": "add", "scope": "global", "definition": definition}
                saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
                rid = self.cli("scenario", "run", name, chat=None)["run_id"]
                if enabled:
                    self.cli("scenario", "skip", rid, "inspect", "--reason", "if evaluated to false")
                self.cli("scenario", "claim", rid, "side")
                self.cli("scenario", "release", rid, "side")
                owner = self.cli("scenario", "status", rid)["created_by_chat"]
                self.assertEqual(owner, "claude:chat-1" if enabled else None)
                self.cli("scenario", "answer", rid, "approve", "yes")

                inspect["params"]["text"] = "Check the publication"
                change.update(action="update", expected_updated_at=saved["updated_at"])
                self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))
                for flags in (("--dry-run",), ()):
                    fork = self.cli("scenario", "fork", rid, "--from", "finish", "--use-latest", *flags, ok=not enabled)
                    if enabled:
                        self.assertEqual(fork["code"], "invalid_state")
                        self.assertIn("Fork from 'inspect'", fork["error"])
                    else:
                        self.assertIn("inspect", fork["frozen_steps"])
                        self.assertIn("approve", fork["frozen_steps"])

    def test_latest_fork_rechecks_human_approvals_and_matrix_instances(self):
        for kind in ("gate", "checklist", "instruction"):
            with self.subTest(kind=kind):
                if kind == "gate":
                    original = {"params": {"question": "Approve draft?", "options": ["yes", "no"]}}
                    changed = [
                        {"params": {"question": "Approve publication?", "options": ["yes", "no"]}},
                        {"params": {"question": "Approve draft?", "options": ["publish", "reject"]}},
                    ]
                    compatible = original
                elif kind == "checklist":
                    original = {"params": {"items": [{"text": "Draft", "required": True}, {"text": "Publish"}]}}
                    changed = [
                        {"params": {"items": [{"text": "Publish", "required": True}, {"text": "Draft"}]}},
                        {"params": {"items": [{"text": "Draft", "required": True}, {"text": "Publish", "required": True}]}},
                    ]
                    compatible = original
                else:
                    original = {"params": {"text": "Scan {{matrix.os}}"}, "matrix": {"os": ["linux", "mac"]}}
                    changed = [dict(original, matrix={"os": ["linux", "mac", "windows"]}),
                               dict(original, matrix={"os": ["linux", "windows"]})]
                    compatible = dict(original, matrix={"os": "{{inputs.platforms}}"})
                name = "fork-" + kind
                step = {"id": "review", "type": kind, "needs": [], **original}
                definition = {"format": "richi-scenario", "format_version": 1, "id": name, "title": name,
                              "inputs": {"platforms": {"type": "multiselect", "options": ["linux", "mac"], "default": ["linux", "mac"]}},
                              "steps": [step, {"id": "finish", "type": "instruction", "needs": ["review"], "params": {"text": "Finish"}},
                                        {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Side"}}]}
                change = {"action": "add", "scope": "global", "definition": definition}
                saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
                run = self.cli("scenario", "run", name)["run_id"]
                if kind == "instruction":
                    for index, platform in enumerate(original["matrix"]["os"]):
                        key = "review." + str(index)
                        self.cli("scenario", "claim", run, key)
                        self.cli("scenario", "report", run, key, "--json", "-",
                                 stdin_text=json.dumps({"status": "done", "summary": "Scanned " + platform}))
                else:
                    self.cli("scenario", "answer", run, "review", "yes" if kind == "gate" else "0")

                for version in [*changed, compatible]:
                    step.update(version)
                    change.update(action="update", expected_updated_at=saved["updated_at"])
                    saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
                    for flags in (("--dry-run",), ()):
                        frozen = self.cli("scenario", "fork", run, "--from", "finish", *flags)
                        self.assertIn("review", frozen["frozen_steps"])
                        ok = version == compatible
                        latest = self.cli("scenario", "fork", run, "--from", "finish", "--use-latest", *flags, ok=ok)
                        if ok:
                            self.assertIn("review", latest["frozen_steps"])
                        else:
                            self.assertEqual(latest["code"], "invalid_state")
                            self.assertIn("Fork from 'review'", latest["error"])
                            sibling = self.cli("scenario", "fork", run, "--from", "side", "--use-latest", *flags)
                            self.assertIn("review", sibling["recompute_steps"])
                            self.assertIn("finish", sibling["recompute_steps"])
                            if not flags:
                                rows = [s for s in self.cli("scenario", "status", sibling["run_id"])["steps"]
                                        if s["id"] == "review"]
                                if kind == "instruction":
                                    self.assertEqual(len(rows), len(version["matrix"]["os"]))
                                    self.assertTrue(all(s["status"] == "ready" for s in rows))
                                else:
                                    self.assertEqual(rows[0]["status"], "waiting_human")

    def test_latest_fork_compares_rendered_question_and_rejects_unrecorded_context(self):
        for name, question in (("target", "Deploy {{inputs.target | default('draft')}}?"),
                               ("actor", "Approve release by {{agent.id}}?")):
            with self.subTest(name=name):
                spec = {"type": "string"}
                definition = {"format": "richi-scenario", "format_version": 1, "id": name, "title": name,
                              "inputs": {"target": spec}, "steps": [
                                  {"id": "sign", "type": "gate", "params": {"question": question}},
                                  {"id": "finish", "type": "instruction", "needs": ["sign"], "params": {"text": "Finish"}}]}
                change = {"action": "add", "scope": "global", "definition": definition}
                saved = self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))["scenario"]
                run = self.cli("scenario", "run", name)["run_id"]
                self.cli("scenario", "answer", run, "sign", "yes")
                # The question template stays byte-for-byte identical in both definitions.
                spec["default"] = "production"
                change.update(action="update", expected_updated_at=saved["updated_at"])
                self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(change))
                for flags in (("--dry-run",), ()):
                    old = self.cli("scenario", "fork", run, "--from", "finish", *flags)
                    self.assertIn("sign", old["frozen_steps"])
                    latest = self.cli("scenario", "fork", run, "--from", "finish", "--use-latest", *flags, ok=False)
                    self.assertIn("Fork from 'sign'", latest["error"])

    def test_plan_and_run_agree_when_a_project_is_required(self):
        plan = self.cli("scenario", "plan", "review", "--input", "depth=fast")
        self.assertFalse(plan["ready_to_run"])
        self.assertEqual(plan["missing_required_inputs"], [])
        self.assertEqual(self.cli("scenario", "run", "review", "--input", "depth=fast", ok=False)["code"], "invalid_input")
        project = ("--project-path", str(self.repo))
        self.assertTrue(self.cli(*project, "scenario", "plan", "review", "--input", "depth=fast")["ready_to_run"])
        self.assertEqual(self.cli(*project, "scenario", "run", "review", "--input", "depth=fast")["status"], "running")

    def test_e2e_review_cli_walkthrough_and_chat_handoff(self):
        # Discover templates, copy, plan, run.
        templates = self.cli("scenario", "templates")
        self.assertEqual(
            [item["id"] for item in templates["templates"]],
            [
                "block-context-preflight", "block-evidence-anchor",
                "block-grounded-review", "bug-hunt", "deep-review",
                "engineering-research", "feature-development", "incident-triage",
                "knowledge-validation", "onboarding",
                "project-onboarding", "release-notes",
                "review", "workspace-hygiene",
            ],
        )
        copied = self.cli("--project-path", str(self.repo), "scenario", "copy", "review",
                          "--project", "service", "--id", "svc-review")
        self.assertEqual(copied["status"], "created")
        listed = self.cli("scenario", "list", "--project", "service")
        self.assertEqual([item["id"] for item in listed["scenarios"]], ["svc-review"])
        shown = self.cli("--project-path", str(self.repo), "scenario", "show", "svc-review", "--agent", "codex")
        self.assertEqual(shown["resolved_skills"]["angle"], "code-review")
        planned = self.cli("--project-path", str(self.repo), "scenario", "plan", "svc-review",
                           "--input", "target=main...feature_x", "--input", "angles=security-boundaries,tests-breakage", "--agent", "codex")
        self.assertTrue(planned["ready_to_run"])
        self.assertEqual(planned["run_title"], "Review (standard): main...feature_x")

        # Start run in chat-1.
        started = self.cli("--project-path", str(self.repo), "scenario", "run", "svc-review",
                           "--input", "target=main...feature_x", "--input", "angles=security-boundaries,tests-breakage", chat="claude:chat-1")
        run_id = started["run_id"]
        self.assertEqual(started["status"], "running")

        finding_s1 = {
            "file": "app.py", "line": 1, "severity": "P1",
            "title": "Unchecked stdout write in app", "evidence": "print('ok') writes without verifying output channel",
        }
        # Claim angle.0, get rejected once, then report valid findings.
        step0 = self.cli("--project-path", str(self.repo), "scenario", "next", run_id, "--claim", chat="claude:chat-1")
        self.assertEqual(step0["step"]["key"], "angle.0")
        rejected = self.cli("--project-path", str(self.repo), "scenario", "report", run_id, "angle.0",
                            "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "missing findings", "data": {}}),
                            chat="claude:chat-1")
        self.assertEqual(rejected["status"], "rejected")
        accepted = self.cli("--project-path", str(self.repo), "scenario", "report", run_id, "angle.0",
                            "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "1 issue",
                                                                  "data": {"findings": [finding_s1]}}),
                            chat="claude:chat-1")
        self.assertEqual(accepted["status"], "accepted")

        # Handoff to chat-2: discover active run, claim angle.1, release, re-claim, report.
        active = self.cli("--project-path", str(self.repo), "scenario", "runs", "--active", chat="codex:chat-2")
        self.assertEqual([item["run_id"] for item in active["runs"]], [run_id])
        prefix = ("--project-path", str(self.repo), "scenario", "status", run_id)
        snapshot = self.cli(*prefix, "--step", "angle.0", chat="codex:chat-2")
        self.assertEqual(snapshot["data"], {"findings": [finding_s1]})
        self.assertEqual(snapshot["step_key"], "angle.0")
        self.assertEqual(snapshot["status"], "done")
        self.assertEqual(snapshot["attempts"], 1)
        self.assertEqual(snapshot["artifacts"], [])
        self.assertEqual(self.cli(*prefix, "--step", "angle.1")["data"], {})
        self.cli(*prefix, "--step", "angle", ok=False)
        self.cli(*prefix, "--step", "angle.0", "--findings", ok=False)
        self.cli("--project-path", str(self.repo), "scenario", "claim", run_id, "angle.1", chat="codex:chat-2")
        self.cli("--project-path", str(self.repo), "scenario", "release", run_id, "angle.1", chat="codex:chat-2")
        step1 = self.cli("--project-path", str(self.repo), "scenario", "next", run_id, "--claim", chat="codex:chat-2")
        self.assertEqual(step1["step"]["key"], "angle.1")
        self.cli("--project-path", str(self.repo), "scenario", "report", run_id, "angle.1",
                 "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "0 issues",
                                                       "data": {"findings": []}}),
                 chat="codex:chat-2")

        # Validate step, then human gate answer.
        validate = self.cli("--project-path", str(self.repo), "scenario", "next", run_id, "--claim", chat="codex:chat-2")
        self.assertEqual(validate["step"]["key"], "validate")
        self.assertIn("Unchecked stdout", validate["step"]["text"])
        self.cli("--project-path", str(self.repo), "scenario", "report", run_id, "validate",
                 "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Validated 1 issue",
                                                       "data": {"findings": [finding_s1], "disproved": []}}),
                 chat="codex:chat-2")
        gate = self.cli("--project-path", str(self.repo), "scenario", "next", run_id, chat="codex:chat-2")
        self.assertEqual(gate["step"]["type"], "gate")
        answered = self.cli("--project-path", str(self.repo), "scenario", "answer", run_id, "decision", "approve_as_is",
                            "--comment", "Ship after fixing S1", chat="codex:chat-2")
        self.assertEqual(answered["run_status"], "done")

        # Verify final status, run task entry, and unified journal.
        status = self.cli("scenario", "status", run_id)
        self.assertEqual(status["status"], "done")
        task = self.cli("entry", "get", status["task_entry_id"])
        self.assertEqual(task["work_state"], "done")
        self.assertIn("scenario-run", task["tags"])
        journal = self.cli("scenario", "log", "--run", run_id, "--entries", "50")
        self.assertTrue(len(journal["entries"]) >= 8)

    def test_log_management_preserves_active_runs_and_scopes_clear(self):
        self.cli("scenario", "copy", "review", "--global", "--id", "first")
        self.cli("scenario", "copy", "review", "--global", "--id", "second")
        self.assertEqual(self.cli("scenario", "log", "--ttl-hours", "0")["ttl_hours"], 0)
        self.assertEqual(self.cli("scenario", "log", "--clear", "--id", "first",
                                  "--older-than-hours", "2")["deleted"], 0)
        self.assertEqual(self.cli("scenario", "log", "--clear", "--id", "first")["deleted"], 1)
        self.assertTrue(self.cli("scenario", "log", "--id", "second")["entries"])
        run_id = self.cli("--project-path", str(self.repo), "scenario", "run", "second",
                          "--input", "target=HEAD")["run_id"]
        self.assertEqual(self.cli("scenario", "log", "--clear", "--run", run_id, ok=False)["code"], "conflict")
        self.assertTrue(self.cli("scenario", "log", "--run", run_id)["entries"])
        for args in (["--ttl-hours", "0", "--run", "unknown"], ["--older-than-hours", "5"]):
            self.assertEqual(self.cli("scenario", "log", *args, ok=False)["code"], "usage_error")

    def test_apply_and_control_commands_via_cli(self):
        definition = {
            "format": "richi-scenario", "format_version": 1, "id": "mini", "title": "Mini",
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "do work"}}],
        }
        added = self.cli("scenario", "apply", "--json", "-",
                         stdin_text=json.dumps({"action": "add", "scope": "global", "definition": definition}))
        self.assertEqual(added["status"], "created")
        started = self.cli("scenario", "run", "mini")
        rid = started["run_id"]
        self.cli("scenario", "pause", rid)
        self.cli("scenario", "resume", rid)
        self.cli("scenario", "next", rid, "--claim")
        self.cli("scenario", "report", rid, "s1", "--json", "-",
                 stdin_text=json.dumps({"status": "failed", "summary": "err"}))
        self.cli("scenario", "retry", rid, "s1")
        self.cli("scenario", "skip", rid, "s1", "--reason", "not applicable")
        self.assertEqual(self.cli("scenario", "status", rid)["status"], "done")
        started2 = self.cli("scenario", "run", "mini")
        self.cli("scenario", "cancel", started2["run_id"])
        self.assertEqual(self.cli("scenario", "status", started2["run_id"])["status"], "cancelled")

    def test_cross_project_guard_subdir_project_path_large_report_mine_and_show_fallback(self):
        # Register a second repo `other`.
        other = self.root / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=other, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=other, check=True)
        (other / "x.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "x.txt"], cwd=other, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=other, check=True)
        self.cli("project", "add", str(other), "--id", "other", "--name", "Other")
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        # R2-J21: scenario show --project falls back to built-in template.
        shown = self.cli("scenario", "show", "review", "--project", "service")
        self.assertEqual(shown["scope"], "builtin")

        # R2-J20: scenario runs --mine without chat ID fails clearly; --mine --chat rejected by parser.
        err_mine = self.cli("scenario", "runs", "--mine", chat=None, ok=False)
        self.assertEqual(err_mine.get("code"), "usage_error")
        self.cli("scenario", "runs", "--mine", "--chat", "claude:chat-1", ok=False)

        # R2-J10 & R2-J07 & R2-J04: subdir and file --project-path resolve to repo root;
        # >256 KB report succeeds; mismatched --project-path is rejected!
        subdir = self.repo / "pkg"
        subdir.mkdir()
        (subdir / "mod.py").write_text("x = 1\n", encoding="utf-8")
        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "sub-check", "title": "Sub check",
            "steps": [{
                "id": "s1", "type": "instruction",
                "params": {"text": "Root={{project.path}}"},
                "checks": [{"kind": "file_exists", "path": "app.py"}, {"kind": "evidence_git"}],
            }],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "service", "definition": defn}))
        started = self.cli("--project-path", str(subdir), "scenario", "run", "sub-check")
        rid = started["run_id"]
        # Cross-project --project-path rejected on next/status/report (R2-J04).
        mismatch = self.cli("--project-path", str(other), "scenario", "next", rid, "--claim", ok=False)
        self.assertEqual(mismatch.get("code"), "project_mismatch")
        # File path inside repo resolves to repo root (R2-J10).
        nxt = self.cli("--project-path", str(subdir / "mod.py"), "scenario", "next", rid, "--claim")
        self.assertEqual(nxt["step"]["text"], "Root=" + str(self.repo.resolve()))
        # >256 KB report (300 KB) accepted with preflight file_exists + evidence_git from file --project-path!
        big_report = {
            "status": "done", "summary": "big ok",
            "data": {"blob": "z" * 300_000},
            "evidence": [{"type": "git", "revision": head_sha}],
        }
        acc = self.cli("--project-path", str(subdir / "mod.py"), "scenario", "report", rid, "s1",
                       "--json", "-", stdin_text=json.dumps(big_report))
        self.assertEqual(acc["status"], "accepted")
        self.assertEqual(acc["run_status"], "done")
        snapshot_args = ("scenario", "status", rid, "--step", "s1")
        mismatch = self.cli("--project-path", str(other), *snapshot_args, ok=False)
        self.assertEqual(mismatch.get("code"), "project_mismatch")
        self.assertEqual(self.cli("--project-path", str(self.repo), *snapshot_args)["data"], big_report["data"])
        self.assertNotIn("data", self.cli("scenario", "status", rid)["steps"][0])

    def test_preflight_agent_id_file_exists_and_monorepo_subfolder_containment_r3_i2_i4(self):
        # R3-I2: CLI report preflight renders {{agent.id}} accurately in file_exists!
        reports_dir = self.repo / "reports"
        reports_dir.mkdir()
        (reports_dir / "claude.md").write_text("ok\n", encoding="utf-8")
        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "agent-file", "title": "Agent file",
            "steps": [{
                "id": "s1", "type": "instruction", "params": {"text": "write report"},
                "checks": [{"kind": "file_exists", "path": "reports/{{agent.id}}.md"}],
            }],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "service", "definition": defn}))
        started = self.cli("--project-path", str(self.repo), "scenario", "run", "agent-file", chat="claude:chat-a")
        rid = started["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim", chat="claude:chat-a")
        rep = self.cli("--project-path", str(self.repo), "scenario", "report", rid, "s1", "--json", "-",
                       stdin_text=json.dumps({"status": "done", "summary": "done"}), chat="claude:chat-a")
        self.assertEqual(rep["status"], "accepted")
        self.assertEqual(rep["run_status"], "done")

        # R3-I4 / R3-A4: Monorepo subfolder project keeps {{project.path}} and file_exists inside the subfolder!
        mono = self.root / "monorepo"
        pkg_a = mono / "packages" / "svc-a"
        pkg_b = mono / "packages" / "svc-b"
        pkg_a.mkdir(parents=True)
        pkg_b.mkdir(parents=True)
        (pkg_a / "a.txt").write_text("a\n", encoding="utf-8")
        (pkg_b / "secret.txt").write_text("b\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=mono, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=mono, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=mono, check=True)
        subprocess.run(["git", "add", "."], cwd=mono, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "mono"], cwd=mono, check=True)
        self.cli("project", "add", str(pkg_a), "--id", "svc-a", "--name", "Svc A")
        mono_def = {
            "format": "richi-scenario", "format_version": 1, "id": "mono-check", "title": "Mono",
            "steps": [{
                "id": "s1", "type": "instruction", "params": {"text": "Root={{project.path}}"},
                "checks": [{"kind": "file_exists", "path": "a.txt"}],
            }],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc-a", "definition": mono_def}))
        r_mono = self.cli("--project-path", str(pkg_a), "scenario", "run", "mono-check")
        nxt_mono = self.cli("--project-path", str(pkg_a), "scenario", "next", r_mono["run_id"], "--claim")
        self.assertEqual(nxt_mono["step"]["text"], "Root=" + str(pkg_a.resolve()))
        acc_mono = self.cli("--project-path", str(pkg_a), "scenario", "report", r_mono["run_id"], "s1", "--json", "-",
                            stdin_text=json.dumps({"status": "done", "summary": "in pkg_a"}))
        self.assertEqual(acc_mono["status"], "accepted")

    def test_secret_env_cli_end_to_end_run_and_next(self):
        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "sec-e2e", "title": "Secret E2E",
            "inputs": {"tok": {"type": "secret", "required": True}},
            "steps": [{
                "id": "s1", "type": "instruction",
                "if": "inputs.tok != null",
                "params": {"text": "Token={{inputs.tok}}"},
            }],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "service", "definition": defn}))
        sec_env = {"RICHI_E2E_SEC": "super-secret-value-42"}
        started = self.cli("--project-path", str(self.repo), "scenario", "run", "sec-e2e",
                           "--secret-env", "tok=RICHI_E2E_SEC", extra_env=sec_env)
        rid = started["run_id"]
        st = self.cli("--project-path", str(self.repo), "scenario", "status", rid)
        self.assertEqual(st["inputs"]["tok"], "<secret>")
        self.assertNotIn("super-secret-value-42", json.dumps(st))
        nxt = self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim",
                       "--secret-env", "tok=RICHI_E2E_SEC", extra_env=sec_env)
        self.assertEqual(nxt["step"]["text"], "Token=super-secret-value-42")
        log_res = self.cli("scenario", "log", "--run", rid)
        self.assertNotIn("super-secret-value-42", json.dumps(log_res))


if __name__ == "__main__":
    unittest.main()
