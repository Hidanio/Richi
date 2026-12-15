"""Tests for Package 8: Task-to-Scenario-Run linking across CLI, Backlog (/tracker), and Scenarios UI."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import http.client
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlencode

from artifact_legacy_fixture import previous_artifact_layout
from cli_environment import cli_environment
from richi import map_access, memory, scenario_artifacts, scenario_findings, scenario_tasks, serve, tracker

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIOS_JS = serve.BASE / "map_assets" / "scenarios.js"
SCENARIO_TASKS_JS = serve.BASE / "map_assets" / "scenario_tasks.js"
TRACKER_HTML = serve.BASE / "tracker.html"


def _extract_pure_js(path: Path, begin_marker: str, end_marker: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(begin_marker)
    end = text.index(end_marker)
    return text[start:end]


class ScenarioTaskLinkingCLITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="richi-scn-task-link-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.db = self.root / "store.sqlite"
        self.repo = self.root / "svc-repo"
        self.other_repo = self.root / "other-repo"
        self.repo.mkdir()
        self.other_repo.mkdir()
        for rdir in (self.repo, self.other_repo):
            subprocess.run(["git", "init", "-q"], cwd=str(rdir), check=True)
            subprocess.run(["git", "config", "user.email", "dev@example.test"], cwd=str(rdir), check=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(rdir), check=True)
            (rdir / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(rdir), check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=str(rdir), check=True)

        self.cli("init", chat=None)
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Service")
        self.cli("project", "add", str(self.other_repo), "--id", "other", "--name", "Other")

    def run_cli_raw(self, *args, stdin_text=None, chat="antigravity:task-link-chat"):
        argv = ["--compact-json", "--db", str(self.db)]
        if chat:
            argv.extend(["--chat", chat])
        argv.extend(args)
        env = cli_environment(self.root)
        if chat:
            env["ANTIGRAVITY_AGENT"] = "1"
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(stdin_text or "")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            rc = memory.main(argv)
        return subprocess.CompletedProcess(argv, rc, out.getvalue(), err.getvalue())

    def cli(self, *args, stdin_text=None, chat="antigravity:task-link-chat"):
        res = self.run_cli_raw(*args, stdin_text=stdin_text, chat=chat)
        self.assertEqual(res.returncode, 0, f"CLI failed ({args}): {res.stderr}\n{res.stdout}")
        return json.loads(res.stdout)

    def _add_review_and_record_scenario(self):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "audit-and-record",
            "title": "Audit & Record",
            "steps": [
                {
                    "id": "audit",
                    "type": "instruction",
                    "title": "Audit diff",
                    "params": {"text": "Inspect code changes"},
                    "outputs": {"data": {"findings": {"type": "list"}}},
                },
                {
                    "id": "approve",
                    "type": "gate",
                    "title": "Human signoff",
                    "needs": ["audit"],
                    "params": {"question": "Ship changes?", "options": ["yes", "no"]},
                },
                {
                    "id": "rec_linked",
                    "type": "memory.record",
                    "title": "Save architecture note",
                    "needs": ["approve"],
                    "params": {
                        "kind": "decision",
                        "title": "Decision for {{run.id}}",
                        "summary": "Verified: {{steps.audit.summary}}",
                        "knowledge_state": "confirmed",
                        "verified_by": "approve",
                        "link_task": True,
                    },
                },
                {
                    "id": "rec_unlinked",
                    "type": "memory.record",
                    "title": "Save internal scratch note",
                    "needs": ["rec_linked"],
                    "params": {
                        "kind": "note",
                        "title": "Scratch {{run.id}}",
                        "summary": "Unlinked note",
                        "knowledge_state": "hypothesis",
                        "link_task": False,
                    },
                },
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}),
        )

    def test_research_checkpoint_guidance_requires_a_linked_production_run(self):
        run = dict(project_id="svc", task_entry_id="task:scenario-1", user_task_id="task:trial one",
                   run_kind="prod", scope="builtin", scenario_id="engineering-research")
        for step, command in (("formulate_hypotheses", "checkpoint check"),
                              ("run_experiment", "checkpoint resume"), ("finalize_and_cleanup", "checkpoint put")):
            rendered = {"id": step}
            scenario_tasks.attach_task_hints(rendered, run, "richi ")
            self.assertEqual(rendered["checkpoint_hint"], "richi checkpoint list 'task:trial one' --project svc")
            self.assertIn(command, rendered["checkpoint_guidance"])
        custom = {"id": "run_experiment"}
        scenario_tasks.attach_task_hints(custom, dict(run, scope="project"), "richi ")
        self.assertIn("checkpoint_hint", custom)
        self.assertNotIn("checkpoint_guidance", custom)
        for override in (dict(project_id=None), dict(user_task_id=None), dict(run_kind="eval"), dict(run_kind="fork")):
            rendered = {"id": "run_experiment"}
            scenario_tasks.attach_task_hints(rendered, dict(run, **override), "richi ")
            self.assertNotIn("checkpoint_hint", rendered)
            self.assertNotIn("checkpoint_guidance", rendered)

    def test_brief_for_a_different_task_forwards_scope_and_rejection_without_becoming_a_link(self):
        scope = ("--project", "svc")
        task = "task:DEMO-17"
        record = dict(id=task, kind="task", title="Batching", summary="Try larger batches.",
                      project_ids=["svc"], knowledge_state="confirmed", sources=[{"reference": "trace.log"}])
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(record))
        trial = dict(id="reject-2", topic="batch", stage="trial", base=None, status="rejected", by="owner",
                     conditions={"workers": "2"}, summary="Reject two workers.", why="230 ms exceeds 200 ms",
                     sources=[{"reference": "trace.log"}])
        self.cli("checkpoint", "put", task, *scope, "--json", "-", stdin_text=json.dumps(trial))
        start = ("scenario", "run", "engineering-research", *scope, "--input", "question=workers=2")
        other = self.cli("tracker", "add", "Another study", *scope, "--outcome", "Check cost",
                         "--request-id", "second-study")["task_id"]
        for extra in ((), ("--task", other)):
            run = self.cli(*start, *extra)["run_id"]
            step = self.cli("scenario", "next", run)["step"]
            self.assertIn("reject-2", step["text"])
            self.assertIn("230 ms exceeds 200 ms", step["text"])
            self.assertNotIn("Try larger batches.", step["text"])
            self.assertNotIn("checkpoint_context", step)
            self.assertNotEqual(step.get("user_task_id"), task)

    def test_prior_brief_is_a_snapshot_when_an_accepted_trial_changes_before_claim(self):
        scope = ("--project", "svc")
        task = "task:review-latency"
        record = dict(id=task, kind="task", title="Batching", summary="Compare throughput",
                      project_ids=["svc"], knowledge_state="confirmed", sources=[{"reference": "trace.log"}])
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(record))
        trial = dict(id="old", topic="batch", stage="trial", base=None, status="accepted", by="owner",
                     conditions={"workers": "2"}, summary="Accept two workers.", why="140 ms",
                     sources=[{"reference": "trace.log"}])
        put = ("checkpoint", "put", task, *scope, "--json", "-")
        self.cli(*put, stdin_text=json.dumps(trial))
        run = self.cli("scenario", "run", "engineering-research", *scope, "--task", task,
                       "--input", "question=workers=2")["run_id"]
        first = self.cli("scenario", "next", run)["step"]
        self.cli(*put, stdin_text=json.dumps(dict(trial, id="new", base="old", status="rejected",
                                                  summary="Reject two workers.", why="Corrected p95 240 ms")))
        step = self.cli("scenario", "claim", run, first["key"])["step"]
        self.assertIn("140 ms", step["text"])
        self.assertIn("snapshot only", step["text"])
        self.assertEqual(step["checkpoint_context"]["items"][0]["why"], "Corrected p95 240 ms")
        self.assertIn("fresh topic heads", step["checkpoint_guidance"])

    def test_reclassified_task_does_not_block_claim_or_offer_a_dead_link(self):
        self._add_review_and_record_scenario()
        task = "task:review-target"
        record = dict(id=task, kind="task", title="Review", summary="Test",
                      project_ids=["svc"], knowledge_state="hypothesis")
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(record))
        run = self.cli("scenario", "run", "audit-and-record", "--project", "svc", "--task", task)["run_id"]
        stamp = self.cli("entry", "get", task)["updated_at"]
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(
            dict(record, tags=["scenario-run"], expected_updated_at=stamp)))
        self.assertNotIn("checkpoint_capture", self.cli("scenario", "next", run)["step"])
        stamp = self.cli("entry", "get", task)["updated_at"]
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(
            dict(record, kind="note", expected_updated_at=stamp)))
        for args in (("next", run), ("claim", run, "audit")):
            step = self.cli("scenario", *args)["step"]
            self.assertNotIn("checkpoint_hint", step)
            self.assertNotIn("checkpoint_context", step)
            self.assertIn("artifact_task_id", step)

    def test_linked_research_refreshes_rejections_across_chats_claims_and_gate(self):
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Latency", *scope, "--outcome", "Pick worker count",
                        "--request-id", "work")["task_id"]
        trial = dict(id="reject-2", topic="batch", stage="trial", base=None, status="rejected", by="owner",
                     conditions={"workers": "2"}, summary="Reject two workers.", why="230 ms exceeds 200 ms",
                     revisit_when="Change worker count", sources=[{"reference": "trace.log", "locator": "line 17"}])
        self.cli("checkpoint", "put", task, *scope, "--json", "-", stdin_text=json.dumps(trial))
        start = ("scenario", "run", "engineering-research", *scope, "--input", "question=Queue latency")
        other = self.cli(*start)["run_id"]
        self.assertNotIn("checkpoint_context", self.cli("scenario", "next", other)["step"])
        chat = "antigravity:new-chat"
        run = self.cli(*start, "--task", task, chat=chat)["run_id"]
        def step(*args):
            return self.cli("scenario", *args, chat=chat)["step"]
        first = step("next", run)
        ctx = first["checkpoint_context"]
        self.assertEqual(ctx["task_state"], "hypothesis")
        self.assertEqual(ctx["items"][0]["why"], trial["why"])
        self.assertIn("avoid repeating", first["checkpoint_guidance"])
        self.assertEqual(first["artifact_task_id"], "task:scenario-" + run)
        next_trial = dict(trial, id="accept-4", base="reject-2", conditions={"workers": "4"},
                          status="accepted", summary="Use four workers", why="145 ms")
        self.cli("checkpoint", "put", task, *scope, "--json", "-", stdin_text=json.dumps(next_trial))
        fresh = step("claim", run, first["key"])["checkpoint_context"]
        self.assertEqual(fresh["items"][0]["id"], "accept-4")
        self.assertFalse(fresh["past_attempts"][0]["current"])
        self.assertEqual(fresh["past_attempts"][0]["source"]["locator"], "line 17")
        result = dict(status="done", summary="Check worker count",
                      data=dict(hypotheses=["improved latency"], kill_criteria=["p95 over 200 ms"]))
        self.cli("scenario", "report", run, first["key"], "--json", "-", stdin_text=json.dumps(result), chat=chat)
        gate = step("next", run)
        self.assertEqual(gate["checkpoint_context"], fresh)
        self.assertEqual(gate["id"], "approve_experiment")
        self.assertNotIn("report_command", gate)
        self.assertNotIn("artifact_task_id", gate)

    def test_outcome_prompts_distinguish_failed_tests_from_routine_progress(self):
        run = dict(user_task_id="task:demo", project_id="svc", scope="project")
        step = dict(id="test")
        for data, required in (({"tests_passed": False}, True), ({"tests_passed": True}, False),
                               ({"disproved": ["timeout"]}, True), ({"decision": False}, True),
                               ({"verified": False}, True), ({"fix_verified": False}, True),
                               ({"verified": True, "residual_risks": []}, False), ({"residual_risks": ["risk"]}, True),
                               ({"root_cause": "missing input"}, True), ({"mitigation_result": "fixed"}, True),
                               ({"findings": []}, False), ({"changed_files": ["app.py"]}, False)):
            prompt = scenario_tasks.capture_prompt(run, step, dict(status="done", data=data))
            self.assertEqual(prompt["required"], required, data)

    def test_inline_measurements_preserve_only_the_selected_evidence(self):
        uri = "richi://artifact/fixture/trace/versions/one/result.csv"
        row = dict(metric="p95", value="230", unit="ms", sample="cold")
        citation = dict(reference=uri, type="artifact", sha256="1" * 64, measurements=[row])
        extra = dict(reference="https://example.test/other")
        report = {"artifacts": [uri]}
        with mock.patch.object(scenario_artifacts, "report_sources", return_value=[citation, extra]):
            def sources(**point):
                choice = scenario_artifacts.checkpoint_choice(None, report, "svc", {"point": point})
                return choice["point"]["sources"]
            self.assertEqual(sources(), [citation, extra])
            self.assertEqual(sources(sources=[{"reference": uri}]), [citation])
            opaque = dict(reference="ra:note-7")
            self.assertEqual(sources(sources=[opaque]), [opaque])
            self.assertEqual(sources(sources=[dict(reference=uri, measurements=[])]), [dict(citation, measurements=[])])

    def test_recall_instructions_point_to_the_matching_journal_without_reprinting_the_claim(self):
        preview = dict(project="svc", items=[dict(id="r1", status="rejected", why="old trial", summary="obsolete")])
        card = dict(ref="entry:task:demo", title="Other title", checkpoints=preview)
        text = scenario_findings.memory_evidence([card], include_summary=False)
        self.assertIn("Checkpoint r1 (rejected) in svc", text)
        self.assertIn("checkpoint list", text)
        self.assertNotIn("obsolete", text)

    def _submit(self, run, key, report, *, rejected=False):
        result = self.cli("--project-path", str(self.repo), "scenario", "report", run, key,
                          "--json", "-", stdin_text=json.dumps(report))
        self.assertEqual(result["status"], "rejected" if rejected else "accepted", result)
        if rejected:
            self.assertEqual(result["step_status"], "claimed")
            self.assertTrue(result["lease_until"])
        return result

    def test_delegated_review_captures_nested_grounded_findings_without_prompting_the_reviewer(self):
        step = dict(id="audit", type="instruction", params={"text": "Audit the diff"},
                    hints=dict(subagent=True), checks=[dict(kind="findings_grounded", path="audit.bugs")])
        definition = dict(format="richi-scenario", format_version=1, id="nested", title="Review", steps=[step])
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            dict(action="add", scope="project", project="svc", definition=definition)))
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Audit", *scope, "--outcome", "Review", "--request-id", "r")["task_id"]
        point = dict(id="prior", topic="review", base=None, stage="review", status="done", by="author",
                     summary="Prior finding", why="Constant value", sources=[{"reference": "app.py"}])
        self.cli("checkpoint", "put", task, *scope, "--json", "-", stdin_text=json.dumps(point))
        finding = dict(file="app.py", line=1, severity="P2", title="Constant", evidence="Line one sets x = 1")
        for bugs in ([], [finding]):
            run = self.cli("scenario", "run", "nested", *scope, "--task", task)["run_id"]
            claim = self.cli("scenario", "next", run, "--claim")["step"]
            self.assertIn("audit.bugs", claim["checkpoint_capture"]["required_on_nonempty_data"])
            self.assertEqual(claim["text"], "Audit the diff")
            self.assertIn("Parent only", claim["checkpoint_guidance"])
            self.assertEqual(claim["checkpoint_context"]["items"][0]["id"], "prior")
            report = dict(status="done", summary="Reviewed", data={"audit": {"bugs": bugs}})
            if bugs:
                rejected = self._submit(run, "audit", report, rejected=True)
                self.assertEqual(rejected["checkpoint_capture"]["trigger"], "data.audit.bugs")
                report["checkpoint"] = dict(task=task, id="prior")
            self._submit(run, "audit", report)

    def test_linked_experiment_captures_once_at_submission_and_reaches_the_critic(self):
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Latency", *scope, "--outcome", "Check target",
                        "--request-id", "trial")["task_id"]
        run = self.cli("scenario", "run", "engineering-research", *scope, "--task", task,
                       "--input", "question=Can two workers meet the target?")["run_id"]
        first = self.cli("scenario", "next", run, "--claim")["step"]
        self.assertEqual(first["checkpoint_capture"]["task"], task)
        self.assertEqual(first["checkpoint_capture"]["project"], "svc")
        self.assertFalse(first["checkpoint_capture"]["required"])
        self.assertTrue(first["checkpoint_capture"]["required_on_failure"])
        plan = dict(status="done", summary="Compare p95 with 200 ms",
                    data=dict(hypotheses=["Two workers suffice"], kill_criteria=["p95 > 200 ms"]))
        self.assertNotIn("checkpoint", self._submit(run, first["key"], plan))
        self.cli("scenario", "answer", run, "approve_experiment", "run_experiments")
        key = "run_experiment"
        claim = self.cli("scenario", "claim", run, key)["step"]
        self.assertEqual(claim["checkpoint_capture"]["task"], task)
        self.assertTrue(claim["checkpoint_capture"]["required"])
        self.assertEqual(claim["checkpoint_capture"]["trigger"], "measurement_evidence")
        trace = self.root / "trace.csv"
        trace.write_text("workers,p95_ms\n2,230\n", encoding="utf-8")
        source = self.cli("artifact", "put", str(trace), *scope, "--id", "trace", "--base", "0",
                          "--title", "Latency", "--type", "report", "--request-id", "trace", chat=None)["files"][0]
        link = self.cli("artifact", "shorten", source["uri"], chat=None)["short_uri"]
        row = dict(metric="p95", value="230", unit="ms", sample="cold", artifact=link)
        report = dict(status="done", summary="Exceeded target", data=dict(measurements=[row]), artifacts=[link])
        empty = dict(report, data=dict(measurements=[], no_measurements_reason="No sample"))
        for attempt in (report, empty):
            result = self._submit(run, key, attempt, rejected=True)
            self.assertIn("checkpoint", str(result["reasons"]))
            self.assertEqual(result["checkpoint_capture"]["task"], task)
        point = dict(id="reject-2", topic="batch", stage="trial", base=None, status="rejected", by="owner",
                     conditions={"workers": "2"}, summary="Reject two workers.", why="230 ms exceeds 200 ms",
                     sources=[dict(type="artifact", reference=source["uri"], sha256=source["sha256"])])
        ready = dict(report, checkpoint=dict(task=task, point=point))
        self._submit(run, key, dict(ready, artifacts=[]), rejected=True)
        bad_source = dict(point["sources"][0], sha256="0" * 64)
        git_source = {"reference": "app.py", "git": {}}
        conflict = dict(reference=link, measurements=[dict(metric="p95", value="100", unit="ms", sample="cold")])
        self._submit(run, key, dict(report, status="failed", checkpoint=dict(
            task=task, point=dict(point, sources=[conflict]))), rejected=True)
        for invalid in (dict(point, status="in_progress"), dict(point, sources=[bad_source]),
                        dict(point, sources=[conflict]),
                        dict(point, sources=[git_source])):
            self._submit(run, key, dict(report, checkpoint=dict(task=task, point=invalid)), rejected=True)
        history = ("checkpoint", "list", task, *scope, "--history")
        self.assertEqual(self.cli(*history)["items"], [])
        # Omit sources on the corrected attempt. The step has already checked the exact file and rows.
        del point["sources"]
        receipt = self._submit(run, key, ready)["checkpoint"]
        self.assertEqual((receipt["task"], receipt["id"]), (task, point["id"]))
        saved = self.cli(*history)["items"][0]
        observation = {k: v for k, v in row.items() if k != "artifact"}
        self.assertEqual(saved["sources"][0]["measurements"], [observation])
        self.assertEqual(saved["sources"][0]["sha256"], source["sha256"])
        self.assertEqual(saved["sources"][0]["reference"], source["uri"])
        self.assertEqual(self.cli("checkpoint", "report", task, *scope)["counts"]["measurements"], 1)
        critic = self.cli("scenario", "next", run, "--claim")["step"]
        self.assertEqual(critic["key"], "evidence_critic")
        self.assertEqual(critic["checkpoint_context"]["items"][0]["why"], point["why"])
        review = dict(status="done", summary="Check cold sample",
                      data=dict(verified_observations=["230 ms"], options=["record"], conclusion=point["why"]))
        self._submit(run, critic["key"], review, rejected=True)
        self._submit(run, critic["key"], dict(review, checkpoint=dict(task=task, id=point["id"])))
        self.cli("scenario", "answer", run, "decision_gate", "record_experiment_only", "--comment", "Keep the trace")
        final = self.cli("scenario", "next", run, "--claim")["step"]
        finish = dict(status="done", summary="Stored trace", data=dict(finalized_items=["trace"]))
        self._submit(run, final["key"], finish, rejected=True)
        reason = "The existing observation is unchanged. Only the trace was archived."
        self._submit(run, final["key"], dict(finish, checkpoint=dict(task=task, skip=reason)))
        steps = {s["key"]: s for s in self.cli("scenario", "status", run)["steps"]}
        self.assertEqual(steps[key]["checkpoint"], receipt)
        self.assertEqual(self.cli("scenario", "status", run, "--step", key)["checkpoint"], receipt)
        self.assertEqual(steps[final["key"]]["checkpoint"]["skip"], reason)
        self.assertEqual([p["id"] for p in self.cli(*history)["items"]], [point["id"]])

    def test_failed_measurement_captures_timeout_with_partial_results(self):
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Trial", *scope, "--outcome", "Check target", "--request-id", "t")["task_id"]
        run = self.cli("scenario", "run", "engineering-research", *scope, "--task", task,
                       "--input", "question=Does this improve p95?")["run_id"]
        first = self.cli("scenario", "next", run, "--claim")["step"]
        self._submit(run, first["key"], dict(status="done", summary="Compare",
                     data=dict(hypotheses=["p95 drops"], kill_criteria=["p95 grows"])))
        self.cli("scenario", "answer", run, "approve_experiment", "run_experiments")
        key = self.cli("scenario", "next", run, "--claim")["step"]["key"]
        trace = self.root / "trial.log"
        trace.write_text("Timeout before first sample", encoding="utf-8")
        source = self.cli("artifact", "put", str(trace), *scope, "--id", "trace", "--base", "0",
                          "--title", "Log", "--type", "report", "--request-id", "trace", chat=None)["files"][0]
        report = dict(status="failed", summary="Timeout", data=dict(measurements=[{"error": "Timeout"}]),
                      artifacts=[source["uri"]])
        point = dict(id="timeout", topic="latency", stage="trial", base=None, status="inconclusive",
                     by="author", summary="Timeout", why="No readings")
        outcome = dict(report, checkpoint=dict(task=task, point=point))
        self._submit(run, key, outcome, rejected=True)
        point["sources"] = [dict(reference=source["uri"])]
        self.assertEqual(self._submit(run, key, outcome)["step_status"], "failed")
        saved = self.cli("checkpoint", "list", task, *scope, "--history")["items"][0]
        self.assertEqual(saved["sources"][0]["sha256"], source["sha256"])
        self.assertNotIn("measurements", saved["sources"][0])

    def test_stopping_research_reminds_the_agent_without_inventing_a_decision(self):
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Trial", *scope, "--outcome", "Check target", "--request-id", "t")["task_id"]
        run = self.cli("scenario", "run", "engineering-research", *scope, "--task", task,
                       "--input", "question=Does this improve p95?")["run_id"]
        first = self.cli("scenario", "next", run, "--claim")["step"]
        self._submit(run, first["key"], dict(status="done", summary="Compare",
                     data=dict(hypotheses=["p95 drops"], kill_criteria=["p95 grows"])))
        result = self.cli("scenario", "answer", run, "approve_experiment", "stop")
        self.assertEqual(result["run_status"], "done")
        self.assertIn(task, result["checkpoint_hint"])
        self.assertIn("checkpoint put", result["checkpoint_guidance"])
        self.assertEqual(self.cli("checkpoint", "list", task, *scope)["items"], [])

    def test_failed_step_requires_a_current_checkpoint_or_a_specific_reason(self):
        self._add_review_and_record_scenario()
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Audit", *scope, "--outcome", "Verify", "--request-id", "a")["task_id"]
        run = self.cli("scenario", "run", "audit-and-record", *scope, "--task", task)["run_id"]
        self.cli("scenario", "claim", run, "audit")
        point = dict(id="old", topic="trial", stage="audit", base=None, status="rejected", by="owner",
                     summary="Stop", why="Missing sample", sources=[{"reference": "trace.log"}])
        dependent = dict(point, id="dependent", topic="decision", depends_on=["old"])
        latest = dict(point, id="new", base="old", why="Sample was truncated")
        self.cli("checkpoint", "put", task, *scope, "--json", "-", stdin_text=json.dumps([point, dependent, latest]))
        report = dict(status="failed", reason="No sample to review")
        rejected = self._submit(run, "audit", report, rejected=True)
        self.assertEqual(rejected["checkpoint_capture"]["trigger"], "failed")
        for choice in (dict(id="missing"), dict(id="old"), dict(id="dependent"), dict(id="new", skip="both"),
                       dict(skip=" "), dict(skip="two\nlines"), dict(skip="x" * 301), dict(task="task:other", id="new")):
            with self.subTest(choice=choice):
                self._submit(run, "audit", dict(report, checkpoint={"task": task, **choice}), rejected=True)
        result = self._submit(run, "audit", dict(report, checkpoint=dict(task=task, id="new")))
        self.assertEqual(result["step_status"], "failed")
        self.assertEqual(result["checkpoint"]["id"], "new")

    def test_forks_unlinked_runs_and_outdated_claims_cannot_write_into_a_task(self):
        self._add_review_and_record_scenario()
        scope = ("--project", "svc")
        task = self.cli("tracker", "add", "Audit", *scope, "--outcome", "Verify", "--request-id", "a")["task_id"]
        start = ("scenario", "run", "audit-and-record", *scope)
        parent = self.cli(*start, "--task", task)["run_id"]
        fork = self.cli("scenario", "fork", parent, "--from", "audit")["run_id"]
        point = dict(id="trial", topic="batch", stage="audit", base=None, status="done", by="agent",
                     summary="Inspected", why="Reviewed the trace", sources=[{"reference": "trace.log"}])
        report = dict(status="done", summary="Inspected", data=dict(findings=[]))
        for run in (fork, self.cli(*start)["run_id"]):
            step = self.cli("scenario", "next", run, "--claim")["step"]
            self.assertNotIn("checkpoint_capture", step)
            self._submit(run, "audit", dict(report, checkpoint=dict(task=task, point=point)), rejected=True)
            self._submit(run, "audit", report)
        self.cli("scenario", "claim", parent, "audit")
        finding = dict(report, data=dict(findings=["Unverified result"]))
        rejected = self._submit(parent, "audit", finding, rejected=True)
        self.assertEqual(rejected["checkpoint_capture"]["trigger"], "data.findings")
        linked = self.cli("scenario", "link-task", parent, "--new-task", "Another study")
        self._submit(parent, "audit", dict(report, checkpoint=dict(task=task, point=point)), rejected=True)
        for target in (task, linked["user_task_id"]):
            self.assertEqual(self.cli("checkpoint", "list", target, *scope)["items"], [])
        revised = dict(report, checkpoint=dict(task=linked["user_task_id"], point=point))
        self.assertEqual(self._submit(parent, "audit", revised)["checkpoint"]["id"], point["id"])

    def test_backlog_excludes_synthetic_scenario_run_entries_and_blocks_todo_promotion_to_them(self):
        self._add_review_and_record_scenario()
        added = self.cli("tracker", "add", "Real backlog task", "--project", "svc", "--outcome", "Clean UI", "--request-id", "req-add-1")
        real_task_id = added["task_id"]
        started = self.cli("--project-path", str(self.repo), "scenario", "run", "audit-and-record", "--project", "svc")
        run_id = started["run_id"]
        synthetic_id = started["task_entry_id"]
        self.assertEqual(synthetic_id, f"task:scenario-{run_id}")

        # Synthetic task entry STILL exists in `entries` for artifact/recall/graph provenance:
        fetched_syn = self.cli("entry", "get", synthetic_id)
        self.assertEqual(fetched_syn["id"], synthetic_id)
        self.assertIn("scenario-run", fetched_syn["tags"])

        # Every tracker view excludes synthetic scenario-run entries while keeping real tasks:
        for view in ("backlog", "tasks", "all"):
            listed = self.cli("tracker", "list", "--project", "svc", "--view", view)
            ids = [item["id"] for item in listed["items"]]
            self.assertIn(real_task_id, ids, f"Real task missing in view={view}")
            self.assertNotIn(synthetic_id, ids, f"Synthetic scenario-run leaked into view={view}")

        # Promoting a to-do onto a synthetic scenario-run entry is rejected:
        todo = self.cli("tracker", "capture", "Follow-up idea", "--project", "svc", "--request-id", "req-cap-1")["todo_id"]
        bad_prom = self.run_cli_raw("tracker", "promote", todo, "--project", "svc", "--task-id", synthetic_id, "--request-id", "req-prom-1")
        self.assertNotEqual(bad_prom.returncode, 0)
        self.assertEqual(json.loads(bad_prom.stderr)["code"], "not_found")

    def test_link_task_lifecycle_lease_safety_edge_backfill_and_runs_filters(self):
        self._add_review_and_record_scenario()
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "task:confirmed-1", "kind": "task", "title": "Confirmed Task 1", "summary": "Goal 1",
                "project_ids": ["svc"], "work_state": "in_progress", "knowledge_state": "confirmed",
                "verified_at": today_iso, "sources": [{"reference": "https://example.test/1"}],
            },
            {
                "id": "task:confirmed-2", "kind": "task", "title": "Confirmed Task 2", "summary": "Goal 2",
                "project_ids": ["svc"], "work_state": "planned", "knowledge_state": "confirmed",
                "verified_at": today_iso, "sources": [{"reference": "https://example.test/2"}],
            },
            {
                "id": "note:not-a-task", "kind": "note", "title": "Just a note", "summary": "Note",
                "project_ids": ["svc"], "knowledge_state": "hypothesis",
            },
            {
                "id": "task:other-proj", "kind": "task", "title": "Other Project Task", "summary": "Other",
                "project_ids": ["other"], "knowledge_state": "hypothesis",
            },
            {"id": "task:unscoped", "kind": "task", "title": "Workspace task", "summary": "Unscoped"},
        ]))

        # Validation on `scenario run --task`: rejects non-task and synthetic scenario-run entries
        r_unlinked = self.cli("--project-path", str(self.repo), "scenario", "run", "audit-and-record", "--project", "svc")
        run_id = r_unlinked["run_id"]
        syn_id = r_unlinked["task_entry_id"]

        for bad_target, exp_code in (
            ("note:not-a-task", "invalid_input"),
            (syn_id, "invalid_input"),
            ("task:other-proj", "project_mismatch"),
            ("task:unscoped", "project_mismatch"),
            ("task:does-not-exist", "not_found"),
        ):
            bad_run = self.run_cli_raw(
                "--project-path", str(self.repo), "scenario", "run", "audit-and-record",
                "--project", "svc", "--task", bad_target,
            )
            self.assertNotEqual(bad_run.returncode, 0, bad_target)
            self.assertEqual(json.loads(bad_run.stderr)["code"], exp_code, bad_target)

        # Claim step 1 and capture revision; linking task MUST NOT bump revision or break `--expected-revision`!
        self.cli("--project-path", str(self.repo), "scenario", "next", run_id, "--claim")
        observed_rev = self.cli("scenario", "status", run_id)["revision"]

        # Unlinked filter finds run_id before linking
        unlinked_list = self.cli("scenario", "runs", "--unlinked")
        self.assertIn(run_id, [r["run_id"] for r in unlinked_list["runs"]])

        linked = self.cli("scenario", "link-task", run_id, "--task", "task:confirmed-1")
        self.assertEqual(linked["status"], "linked")
        self.assertEqual(linked["user_task_id"], "task:confirmed-1")
        self.assertEqual(linked["task"]["title"], "Confirmed Task 1")

        # Idempotent repeat returns unchanged
        linked_again = self.cli("scenario", "link-task", run_id, "--task", "task:confirmed-1")
        self.assertEqual(linked_again["status"], "unchanged")

        # Agent holding lease at `observed_rev` still reports cleanly without revision conflict!
        rep = self.cli(
            "--project-path", str(self.repo), "scenario", "report", run_id, "audit",
            "--expected-revision", str(observed_rev), "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Found 1 issue",
                "checkpoint": {"task": "task:confirmed-1", "skip": "Duplicate of an open audit finding."},
                "data": {"findings": [{"severity": "high", "title": "SQL injection", "file": "app.py", "line": 1}]},
            }),
        )
        self.assertEqual(rep["status"], "accepted")

        # Complete gate -> triggers `rec_linked` (`link_task=True`) and `rec_unlinked` (`link_task=False`)
        ans = self.cli("--project-path", str(self.repo), "scenario", "answer", run_id, "approve", "yes")
        self.assertEqual(ans["run_status"], "done")

        # Unlink (`--clear`) MUST immediately mark BOTH scn-task-* and scn-utask-* edges superseded (MUT-04, MUT-05)!
        unlinked_res = self.cli("scenario", "link-task", run_id, "--clear")
        self.assertEqual(unlinked_res["status"], "unlinked")
        self.assertEqual(unlinked_res["previous_task_id"], "task:confirmed-1")
        self.assertIsNone(unlinked_res["user_task_id"])
        self.assertEqual(self.cli("scenario", "link-task", run_id, "--clear")["status"], "unchanged")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            cleared_main = conn.execute("SELECT knowledge_state FROM graph_edges WHERE id = ?", (f"scn-task-{run_id}",)).fetchone()
            cleared_rec = conn.execute("SELECT knowledge_state FROM graph_edges WHERE id = ?", (f"scn-utask-{run_id}-rec_linked",)).fetchone()
            self.assertEqual(cleared_main["knowledge_state"], "superseded")
            self.assertEqual(cleared_rec["knowledge_state"], "superseded")

        relinked = self.cli("scenario", "link-task", run_id, "--task", "task:confirmed-2")
        self.assertEqual(relinked["status"], "linked")
        self.assertEqual(relinked["user_task_id"], "task:confirmed-2")

        with closing(sqlite3.connect(self.db)) as conn:
            conn.row_factory = sqlite3.Row
            main_edge = conn.execute("SELECT to_ref, knowledge_state FROM graph_edges WHERE id = ?", (f"scn-task-{run_id}",)).fetchone()
            self.assertEqual((main_edge["to_ref"], main_edge["knowledge_state"]), ("entry:task:confirmed-2", "hypothesis"))
            rec_edge = conn.execute(
                "SELECT from_ref, knowledge_state FROM graph_edges WHERE id = ?",
                (f"scn-utask-{run_id}-rec_linked",),
            ).fetchone()
            # Both task:confirmed-2 and rec_linked (verified_by=approve) are confirmed -> edge is confirmed!
            self.assertEqual((rec_edge["from_ref"], rec_edge["knowledge_state"]), ("entry:task:confirmed-2", "confirmed"))
            unlinked_step_edge = conn.execute(
                "SELECT 1 FROM graph_edges WHERE id = ?",
                (f"scn-utask-{run_id}-rec_unlinked",),
            ).fetchone()
            self.assertIsNone(unlinked_step_edge)

        # DB-03: Whitespace-padded `--task` on `scenario run` and `scenario runs --task` is canonicalized cleanly
        padded_run = self.cli(
            "--project-path", str(self.repo), "scenario", "run", "audit-and-record",
            "--project", "svc", "--task", "  task:confirmed-1  ",
        )
        self.assertEqual(padded_run["user_task_id"], "task:confirmed-1")
        linked_step = self.cli("--project-path", str(self.repo), "scenario", "next", padded_run["run_id"])["step"]
        self.assertEqual(linked_step["user_task_id"], "task:confirmed-1")
        self.assertIn("checkpoint list task:confirmed-1 --project svc", linked_step["checkpoint_hint"])
        self.assertEqual(linked_step["artifact_task_id"], padded_run["task_entry_id"])
        fork = self.cli("--project-path", str(self.repo), "scenario", "fork", padded_run["run_id"], "--from", "audit")
        fork_step = self.cli("--project-path", str(self.repo), "scenario", "next", fork["run_id"])["step"]
        self.assertNotIn("checkpoint_hint", fork_step)
        with closing(sqlite3.connect(self.db)) as conn:
            padded_edge = conn.execute(
                "SELECT to_ref FROM graph_edges WHERE id = ?", (f"scn-task-{padded_run['run_id']}",)
            ).fetchone()
            self.assertEqual(padded_edge[0], "entry:task:confirmed-1")
        by_padded = self.cli("scenario", "runs", "--task", "  task:confirmed-1  ")
        self.assertIn(padded_run["run_id"], [r["run_id"] for r in by_padded["runs"]])
        bad_empty_task = self.run_cli_raw("scenario", "runs", "--task", "   ")
        self.assertNotEqual(bad_empty_task.returncode, 0)
        self.assertEqual(json.loads(bad_empty_task.stderr)["code"], "invalid_input")

        # `scenario runs --task` and `--unlinked`
        by_task = self.cli("scenario", "runs", "--task", "task:confirmed-2")
        self.assertEqual([r["run_id"] for r in by_task["runs"]], [run_id])
        self.assertEqual(by_task["runs"][0]["user_task_id"], "task:confirmed-2")
        self.assertNotIn(run_id, [r["run_id"] for r in self.cli("scenario", "runs", "--unlinked")["runs"]])

        # DB-04: Forking `run_id` inherits `user_task_id` (`task:confirmed-2`), NEVER writes confirmed edges on relink!
        forked_from_rec = self.cli("--project-path", str(self.repo), "scenario", "fork", run_id, "--from", "rec_unlinked")
        fork_frozen_id = forked_from_rec["run_id"]
        self.cli("scenario", "link-task", fork_frozen_id, "--task", "task:confirmed-1")
        with closing(sqlite3.connect(self.db)) as conn:
            leaked_frozen_edge = conn.execute(
                "SELECT 1 FROM graph_edges WHERE id = ?",
                (f"scn-utask-{fork_frozen_id}-rec_linked",),
            ).fetchone()
            self.assertIsNone(leaked_frozen_edge, "Fork run must not create produces edges to parent prod frozen entries")

        forked = self.cli("--project-path", str(self.repo), "scenario", "fork", run_id, "--from", "approve")
        fork_id = forked["run_id"]
        self.assertEqual(forked["user_task_id"], "task:confirmed-2")
        self.cli("--project-path", str(self.repo), "scenario", "answer", fork_id, "approve", "yes")
        self.cli("scenario", "link-task", fork_id, "--task", "task:confirmed-1")
        with closing(sqlite3.connect(self.db)) as conn:
            fork_own_edge = conn.execute(
                "SELECT knowledge_state FROM graph_edges WHERE id = ?",
                (f"scn-utask-{fork_id}-rec_linked",),
            ).fetchone()
            self.assertEqual(fork_own_edge[0], "hypothesis", "Fork run produces edge must stay hypothesis")

        created_link = self.cli(
            "scenario", "link-task", fork_id,
            "--new-task", "Follow-up fork task",
            "--outcome", "Verify forked approval",
        )
        self.assertEqual(created_link["status"], "created_and_linked")
        new_tid = created_link["user_task_id"]
        self.assertTrue(new_tid.startswith("task:"))
        backlog_ids = [item["id"] for item in self.cli("tracker", "list", "--project", "svc", "--view", "backlog")["items"]]
        self.assertIn(new_tid, backlog_ids)

        # Journal records task_linked & task_unlinked
        log_entries = self.cli("scenario", "log", "--run", run_id, "--entries", "20")["entries"]
        actions = [e["action"] for e in log_entries]
        self.assertIn("task_linked", actions)
        self.assertIn("task_unlinked", actions)

    def test_eval_runs_and_invalid_link_arguments_rejected(self):
        self._add_review_and_record_scenario()
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.repo), text=True).strip()
        case = {
            "id": "case-1",
            "title": "Eval case",
            "base_rev": head_sha,
            "head_rev": head_sha,
            "commit_time": "2026-12-01T00:00:00Z",
            "expected_bugs": [{"id": "b1", "file": "app.py", "line_range": [1, 1], "keywords": ["injection"]}],
        }
        self.cli("scenario", "golden", "add", "--project", "svc", "--json", "-", stdin_text=json.dumps(case))
        ev = self.cli("--project-path", str(self.repo), "scenario", "eval", "audit-and-record", "--case", "case-1", "--project", "svc")
        eval_run_id = ev["run_id"]
        # MUT-12: `scenario runs --unlinked` must exclude isolated `eval` runs!
        self.assertNotIn(eval_run_id, [r["run_id"] for r in self.cli("scenario", "runs", "--unlinked")["runs"]])

        t = self.cli("tracker", "add", "Some task", "--project", "svc", "--outcome", "Goal", "--request-id", "req-add-2")["task_id"]
        bad_eval = self.run_cli_raw("scenario", "link-task", eval_run_id, "--task", t)
        self.assertNotEqual(bad_eval.returncode, 0)
        self.assertEqual(json.loads(bad_eval.stderr)["code"], "invalid_state")

        # --outcome without --new-task rejected
        prod = self.cli("--project-path", str(self.repo), "scenario", "run", "audit-and-record", "--project", "svc")["run_id"]
        bad_out = self.run_cli_raw("scenario", "link-task", prod, "--task", t, "--outcome", "Extra")
        self.assertNotEqual(bad_out.returncode, 0)
        self.assertEqual(json.loads(bad_out.stderr)["code"], "usage_error")

        # Workspace-wide run with --new-task requires --project
        glob_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "global-quick",
            "title": "Global Quick",
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "Hello"}}],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": glob_def}))
        glob_run = self.cli("scenario", "run", "global-quick")["run_id"]
        scoped_link = self.cli("scenario", "run", "global-quick", "--task", t)
        self.assertEqual(self.cli("scenario", "status", scoped_link["run_id"])["user_task_id"], t)
        no_proj = self.run_cli_raw("scenario", "link-task", glob_run, "--new-task", "Needs project")
        self.assertNotEqual(no_proj.returncode, 0)
        self.assertEqual(json.loads(no_proj.stderr)["code"], "invalid_input")
        with_proj = self.cli("scenario", "link-task", glob_run, "--new-task", "Has project", "--project", "svc")
        self.assertEqual(with_proj["status"], "created_and_linked")

    def test_schema_guards_template_redaction_and_finding_triage_counts(self):
        from richi import scenario_review, scenario_runs

        # MUT-02: `create_backlog_task` rejects schema < 4 and `is_artifact_draft` stores with `migration_required`
        v3_db = self.root / "v3.sqlite"
        with closing(memory.connect(v3_db, create=True)) as conn:
            memory.initialize(conn, v3_db)
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "p1", "name": "P1"})
                conn.execute("PRAGMA user_version = 3")
                with self.assertRaises(memory.MemoryError) as ctx_v3:
                    scenario_tasks.create_backlog_task(conn, memory, "p1", "Title")
                self.assertEqual(ctx_v3.exception.code, "migration_required")

        draft_db = self.root / "draft.sqlite"
        with closing(memory.connect(draft_db, create=True)) as conn:
            memory.initialize(conn, draft_db)
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "p1", "name": "P1"})
                previous_artifact_layout(conn, 4)
                with self.assertRaises(memory.MemoryError) as ctx_dr:
                    scenario_tasks.create_backlog_task(conn, memory, "p1", "Title")
                self.assertEqual(ctx_dr.exception.code, "migration_required")

        # MUT-08 & MUT-07: template token redaction (`{{...}}`) in step titles / gate questions & finding triage counts
        tpl_defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "tpl-redact-review",
            "title": "Template Redaction",
            "inputs": {"target": {"type": "string", "default": "main"}},
            "steps": [
                {
                    "id": "scan_code",
                    "type": "instruction",
                    "title": "Scan {{inputs.target}}",
                    "params": {"text": "Check {{inputs.target}}"},
                    "outputs": {"data": {"findings": {"type": "list"}}},
                },
                {
                    "id": "ask_human",
                    "type": "gate",
                    "title": "Approve {{inputs.target}}",
                    "needs": ["scan_code"],
                    "params": {"question": "Ship {{inputs.target}} now?", "options": ["yes", "no"]},
                },
            ],
        }
        self.cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": tpl_defn}),
        )
        tid = self.cli("tracker", "add", "Triage task", "--project", "svc", "--outcome", "Zero open", "--request-id", "req-tr-1")["task_id"]
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "tpl-redact-review", "--project", "svc", "--task", tid)["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", rid, "--claim")
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", rid, "scan_code", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "2 findings",
                "checkpoint": {"task": tid, "skip": "Raw findings still need triage."},
                "data": {
                    "findings": [
                        {"severity": "P0", "title": "Critical auth bypass", "file": "app.py", "line": 1},
                        {"severity": "P2", "title": "Minor style nit", "file": "app.py", "line": 1},
                    ]
                },
            }),
        )
        st_full = self.cli("scenario", "status", rid, "--findings")
        fids = {f["severity"]: f["finding_id"] for f in st_full["findings"]}

        with closing(memory.connect(self.db, readonly=True)) as conn:
            bundle1 = scenario_tasks.runs_for_task(conn, tid, project_id="svc")
        r_sum1 = bundle1["runs"][0]
        # MUT-08: unrendered `{{...}}` MUST NOT leak into `steps_preview` titles or `waiting_gates` questions!
        self.assertEqual(r_sum1["steps_preview"][0]["title"], "scan_code")
        self.assertEqual(r_sum1["steps_preview"][1]["title"], "ask_human")
        self.assertEqual(r_sum1["waiting_gates"][0]["title"], "ask_human")
        self.assertEqual(r_sum1["waiting_gates"][0]["question"], "")
        self.assertEqual(r_sum1["findings"], {"total": 2, "open": 2, "high": 1})

        # MUT-07: marking P0 as false_positive drops `open` to 1 and `high` to 0; marking P2 as fixed drops `open` to 0!
        self.cli("scenario", "feedback", rid, "--finding", fids["P0"], "--verdict", "false_positive")
        with closing(memory.connect(self.db, readonly=True)) as conn:
            r_sum2 = scenario_tasks.runs_for_task(conn, tid, project_id="svc")["runs"][0]
        self.assertEqual(r_sum2["findings"], {"total": 2, "open": 1, "high": 0})

        self.cli("scenario", "feedback", rid, "--finding", fids["P2"], "--verdict", "valid_nit", "--resolution", "fixed")
        with closing(memory.connect(self.db, readonly=True)) as conn:
            r_sum3 = scenario_tasks.runs_for_task(conn, tid, project_id="svc")["runs"][0]
        self.assertEqual(r_sum3["findings"], {"total": 2, "open": 0, "high": 0})


class ScenarioTaskMapHTTPTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="richi-scn-task-http-")
        self.addCleanup(root.cleanup)
        self.database = Path(root.name).resolve() / "store.db"
        with closing(memory.connect(self.database, create=True)) as conn:
            memory.initialize(conn, self.database)
            with memory.transaction(conn):
                for pid in ("alpha", "beta"):
                    memory.project_put(conn, {"id": pid, "name": pid.title()})
                self.alpha_task = tracker.command(
                    conn, "add", {"project": "alpha", "text": "Alpha Feature", "outcome": "Shipped", "request_id": "r-a1"}
                )["task_id"]
                self.beta_task = tracker.command(
                    conn, "add", {"project": "beta", "text": "Beta Feature", "outcome": "Shipped", "request_id": "r-b1"}
                )["task_id"]
                memory.entry_put(conn, {
                    "id": "task:shared", "kind": "task", "title": "Shared Epic", "summary": "Cross-project",
                    "project_ids": ["alpha", "beta"], "knowledge_state": "confirmed",
                    "sources": [{"reference": "https://example.test/shared"}],
                })
                conn.execute("INSERT INTO tracker_items(project_id, entry_id, role, state) VALUES ('alpha', 'task:shared', 'task', 'backlog')")
                conn.execute("INSERT INTO tracker_items(project_id, entry_id, role, state) VALUES ('beta', 'task:shared', 'task', 'backlog')")
        self.server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.database, workspace="sandbox"))
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        _, sess, _ = self.fetch("POST", "/api/session", {"ticket": map_access.issue_ticket(self.database)})
        self.key = sess["secret"]

    def fetch(self, method, path, body=None, key=None, origin=None):
        headers = {"Origin": origin if origin is not None else self.origin}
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

    def test_http_link_task_boundaries_and_tracker_enrichment_with_project_isolation(self):
        from richi import scenario_runs

        # Serve asset check + CSP check
        st_js, js_body, js_hdrs = self.fetch("GET", "/assets/scenario_tasks.js")
        self.assertEqual(st_js, 200)
        self.assertIn("scenarioGroupRunsByTask", js_body)
        self.assertIn("script-src 'self'", js_hdrs.get("Content-Security-Policy", ""))

        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            r_alpha = scenario_runs.start_run(
                conn, memory, self.database, "review", project_id="alpha", task_id="task:shared"
            )["run_id"]
            r_beta = scenario_runs.start_run(
                conn, memory, self.database, "review", project_id="beta", task_id="task:shared"
            )["run_id"]
            r_unlinked = scenario_runs.start_run(
                conn, memory, self.database, "review", project_id="alpha"
            )["run_id"]

        # Security & input validation boundaries on POST /api/scenarios action=link_task (DB-05: 400, never 503!)
        valid_body = {"action": "link_task", "run_id": r_unlinked, "task_id": self.alpha_task}
        self.assertEqual(self.fetch("POST", "/api/scenarios", valid_body, key=None)[0], 403)
        self.assertEqual(self.fetch("POST", "/api/scenarios", valid_body, key=self.key, origin="http://evil.invalid")[0], 403)
        self.assertEqual(self.fetch("POST", "/api/scenarios", {**valid_body, "unexpected": 1}, key=self.key)[0], 400)
        self.assertEqual(self.fetch("POST", "/api/scenarios", {"action": "link_task", "run_id": r_unlinked, "task_id": self.beta_task}, key=self.key)[0], 400)
        st_ws, err_ws, _ = self.fetch("POST", "/api/scenarios", {"action": "link_task", "run_id": r_unlinked, "new_task_title": "   ", "project": "alpha"}, key=self.key)
        self.assertEqual((st_ws, err_ws["code"]), (400, "invalid_input"))
        st_nul, err_nul, _ = self.fetch("POST", "/api/scenarios", {"action": "link_task", "run_id": r_unlinked, "new_task_title": "Bad\x00title", "project": "alpha"}, key=self.key)
        self.assertEqual((st_nul, err_nul["code"]), (400, "invalid_input"))
        st_long, err_long, _ = self.fetch("POST", "/api/scenarios", {"action": "link_task", "run_id": r_unlinked, "task_id": "t" * 205}, key=self.key)
        self.assertEqual((st_long, err_long["code"]), (400, "invalid_input"))

        # Live link succeeds
        st, res, _ = self.fetch("POST", "/api/scenarios", valid_body, key=self.key)
        self.assertEqual(st, 200, res)
        self.assertEqual((res["status"], res["user_task_id"]), ("linked", self.alpha_task))

        # Live create-and-link with idempotent request_id replay & conflict checks (MUT-03 + DB-06)
        create_body = {
            "action": "link_task",
            "run_id": r_unlinked,
            "new_task_title": "Created from Scenarios UI",
            "new_task_outcome": "Clean integration",
            "project": "alpha",
            "request_id": "ui-req-001",
        }
        st2, res2, _ = self.fetch("POST", "/api/scenarios", create_body, key=self.key)
        self.assertEqual(st2, 200, res2)
        created_tid = res2["user_task_id"]
        self.assertEqual(res2["status"], "created_and_linked")

        # Exact replay returns `unchanged` without duplicating events!
        st_rep, res_rep, _ = self.fetch("POST", "/api/scenarios", create_body, key=self.key)
        self.assertEqual(st_rep, 200, res_rep)
        self.assertEqual((res_rep["status"], res_rep["user_task_id"]), ("unchanged", created_tid))
        # Different title or different run_id with same request_id -> 409 conflict!
        st_conf1, err_conf1, _ = self.fetch("POST", "/api/scenarios", {**create_body, "new_task_title": "Edited Title"}, key=self.key)
        self.assertEqual((st_conf1, err_conf1["code"]), (409, "conflict"))
        st_conf2, err_conf2, _ = self.fetch("POST", "/api/scenarios", {**create_body, "run_id": r_alpha}, key=self.key)
        self.assertEqual((st_conf2, err_conf2["code"]), (409, "conflict"))

        # MUT-11 + DB-07: `/api/project` excludes `task:scenario-*` and `/api/tracker/card` on synthetic card omits `scenario_runs`
        st_proj, proj_ov, _ = self.fetch("GET", "/api/project?project=alpha")
        self.assertEqual(st_proj, 200)
        self.assertTrue(all(not it["ref"].startswith("entry:task:scenario-") for it in proj_ov["items"]))
        _, proj_know, _ = self.fetch("GET", "/api/project?project=alpha&view=knowledge&kind=task")
        self.assertTrue(all(not it["ref"].startswith("entry:task:scenario-") for it in proj_know["items"]))
        st_syn_card, syn_card, _ = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": f"entry:task:scenario-{r_alpha}"}))
        self.assertEqual(st_syn_card, 200)
        self.assertNotIn("scenario_runs", syn_card)
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            synthetic = "task:scenario-" + r_alpha
            conn.execute("INSERT INTO tracker_items(project_id, entry_id, role, state) VALUES ('alpha', ?, 'task', 'backlog')",
                         (synthetic,))
            with self.assertRaises(memory.NotFoundError):
                tracker.command(conn, "plan", {"project": "alpha", "task_id": synthetic, "request_id": "synthetic-plan"})

        # `/api/scenarios` snapshot exposes linkable tasks (without `task:scenario-*`) and enriched run fields
        st_map, snap, _ = self.fetch("GET", "/api/scenarios")
        self.assertEqual(st_map, 200)
        snap_task_ids = {t["id"] for t in snap["tasks"]}
        self.assertIn(created_tid, snap_task_ids)
        self.assertTrue(all(not tid.startswith("task:scenario-") for tid in snap_task_ids))
        snap_run = next(r for r in snap["runs"] if r["run_id"] == r_unlinked)
        self.assertEqual(snap_run["user_task_id"], created_tid)
        self.assertEqual(snap_run["user_task_title"], "Created from Scenarios UI")

        # DB-01: Superseding `created_tid` must NOT crash `/api/scenarios` (`KeyError: 'tracker_state'`) or leak into `snap["tasks"]`!
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            cur_t = memory.entry_get(conn, created_tid, history=False)
            upd_t = {k: v for k, v in cur_t.items() if k not in ("created_at", "updated_at", "history")}
            upd_t["knowledge_state"] = "superseded"
            upd_t["expected_updated_at"] = cur_t["updated_at"]
            memory.entry_put(conn, upd_t)
        st_sup, snap_sup, _ = self.fetch("GET", "/api/scenarios")
        self.assertEqual(st_sup, 200, snap_sup)
        self.assertNotIn(created_tid, {t["id"] for t in snap_sup["tasks"]})
        sup_run = next(r for r in snap_sup["runs"] if r["run_id"] == r_unlinked)
        self.assertEqual(sup_run["user_task_stage"], "backlog")

        # `/api/scenarios/run` detail exposes `user_task`
        st_det, det, _ = self.fetch("GET", "/api/scenarios/run?" + urlencode({"id": r_unlinked}))
        self.assertEqual(st_det, 200)
        self.assertEqual(det["run"]["user_task"]["id"], created_tid)

        # `/api/tracker`, `/api/tracker/board`, and `/api/tracker/card` enforce project scope isolation on `task:shared`!
        _, tr_alpha, _ = self.fetch("GET", "/api/tracker?" + urlencode({"project": "alpha", "view": "backlog"}))
        shared_in_alpha = next(item for item in tr_alpha["items"] if item["id"] == "task:shared")
        self.assertEqual([r["run_id"] for r in shared_in_alpha["scenario_runs"]], [r_alpha])

        board_path = "/api/tracker/board?" + urlencode({"project": "alpha", "query": "Shared Epic"})
        _, brd_alpha, _ = self.fetch("GET", board_path)
        queued_ids = {item["id"]: item for item in brd_alpha["queue"]["items"]}
        self.assertEqual([r["run_id"] for r in queued_ids["task:shared"]["scenario_runs"]], [r_alpha])
        values = {"project": "alpha", "task_id": "task:shared"}
        for action, stage in (("plan", "planned"), ("claim", "in_progress"), ("finish", "done")):
            with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
                change = tracker.command(conn, action, dict(values, request_id="move-" + action))
            st, board, _ = self.fetch("GET", board_path)
            self.assertEqual(st, 200)
            [card] = board["columns"][stage]["items"]
            self.assertEqual([r["run_id"] for r in card["scenario_runs"]], [r_alpha])
            values.update(actor="chat:owner", revision=change["revision"])
            if action == "claim":
                values.update(claim_id=change["claim_id"], result="Completed")

        _, card_beta, _ = self.fetch("GET", "/api/tracker/card?" + urlencode({"project": "beta", "ref": "entry:task:shared"}))
        self.assertEqual([r["run_id"] for r in card_beta["scenario_runs"]], [r_beta])

        _, card_all, _ = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": "entry:task:shared"}))
        self.assertEqual({r["run_id"] for r in card_all["scenario_runs"]}, {r_alpha, r_beta})

        # Unlink via HTTP
        st_un, res_un, _ = self.fetch("POST", "/api/scenarios", {"action": "link_task", "run_id": r_unlinked, "clear": True}, key=self.key)
        self.assertEqual(st_un, 200, res_un)
        self.assertEqual(res_un["status"], "unlinked")

        events_query = "SELECT COUNT(*) FROM scenario_events WHERE run_id=?"
        task_query = "SELECT user_task_id FROM scenario_runs WHERE id=?"
        for current in (None, self.alpha_task):
            with self.subTest(current=current):
                if current is not None:
                    self.assertEqual(self.fetch("POST", "/api/scenarios", valid_body, key=self.key)[0], 200)
                with closing(memory.connect(self.database)) as conn:
                    events = conn.execute(events_query, (r_unlinked,)).fetchone()[0]
                code, error, _ = self.fetch("POST", "/api/scenarios", create_body, key=self.key)
                self.assertEqual(code, 409, error)
                self.assertEqual(error["code"], "conflict")
                with closing(memory.connect(self.database)) as conn:
                    self.assertEqual(conn.execute(task_query, (r_unlinked,)).fetchone()[0], current)
                    self.assertEqual(conn.execute(events_query, (r_unlinked,)).fetchone()[0], events)

    def test_no_unsafe_dom_sinks_in_html_and_js_assets(self):
        forbidden = re.compile(r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b|\beval\s*\(")
        for path in (
            TRACKER_HTML,
            serve.BASE / "map.html",
            SCENARIOS_JS,
            serve.BASE / "map_assets" / "scenario_blocks.js",
            SCENARIO_TASKS_JS,
        ):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(forbidden.search(text), f"Forbidden DOM sink in {path.name}")


@unittest.skipUnless(shutil.which("node"), "Node.js required for JS unit tests")
class ScenarioTaskUILogicTests(unittest.TestCase):
    def test_pure_js_grouping_filtering_and_cli_commands(self):
        scn_pure = _extract_pure_js(SCENARIOS_JS, "// scenarios-pure: begin", "// scenarios-pure: end")
        tasks_pure = _extract_pure_js(SCENARIO_TASKS_JS, "// scenario-tasks-pure: begin", "// scenario-tasks-pure: end")
        script = (
            scn_pure
            + "\n"
            + tasks_pure
            + r"""
const assert = require('node:assert/strict');

// 1. scenarioRunCommand with --task
const runCmd = scenarioRunCommand('review', 'builtin', 'alpha', {target: 'feat_1'}, ['--workspace', 'richi'], '/repo', null, 'task:123');
assert.equal(runCmd, "richi --workspace richi --project-path /repo scenario run review --definition-scope builtin --project alpha --task task:123 --input 'target=feat_1'");

// 2. scenarioLinkTaskCommand modes & quoting
assert.equal(
  scenarioLinkTaskCommand('run-1', {taskId: 'task:abc', project: 'alpha'}, ['--workspace', 'richi']),
  "richi --workspace richi scenario link-task run-1 --task=task:abc --project=alpha"
);
assert.equal(
  scenarioLinkTaskCommand('run-1', {newTaskTitle: "Fix Bob's bug", newTaskOutcome: 'All green', project: 'alpha'}, []),
  "richi scenario link-task run-1 --new-task='Fix Bob'\"'\"'s bug' --outcome='All green' --project=alpha"
);
assert.equal(
  scenarioLinkTaskCommand('run-1', {clear: true}, []),
  "richi scenario link-task run-1 --clear"
);

// 3. scenarioFilterLinkableTasks project & search filtering
const tasks = [
  {id: 'task:a1', title: 'Auth timeout', summary: 'Fix token retry', project_ids: ['alpha'], board_stage: 'in_progress', updated_at: '2026-12-04T10:00:00Z'},
  {id: 'task:a2', title: 'Empty backlog item', summary: 'Docs', project_ids: ['alpha'], board_stage: 'planned', updated_at: '2026-12-05T10:00:00Z'},
  {id: 'task:b1', title: 'Beta billing', summary: 'Invoices', project_ids: ['beta'], board_stage: 'planned', updated_at: '2026-12-05T11:00:00Z'},
];
assert.deepEqual(scenarioFilterLinkableTasks(tasks, 'alpha', '').map(t => t.id), ['task:a1', 'task:a2']);
assert.deepEqual(scenarioFilterLinkableTasks(tasks, 'alpha', 'token retry').map(t => t.id), ['task:a1']);
assert.deepEqual(scenarioFilterLinkableTasks(tasks, '', 'billing').map(t => t.id), ['task:b1']);

const shared = {id:'task:shared', project:'alpha', project_ids:['alpha','beta']};
const unscoped = {id:'task:global',project_ids:[]};
assert.deepEqual(scenarioFilterLinkableTasks([shared,unscoped],'beta'), [shared]);
assert.deepEqual(scenarioFilterLinkableTasks([shared,unscoped],''), [shared,unscoped]);
assert.equal(scenarioLinkTaskCommand('r',{newTaskTitle:'--title',newTaskOutcome:'-done'}),
  'richi scenario link-task r --new-task=--title --outcome=-done');

// 4. scenarioRunIsBlockedOnly & scenarioGroupRunsByTask urgency ordering (MUT-15)
const blockedOnlyRun = {run_id: 'r-blk', scenario_id: 's1', status: 'waiting', run_kind: 'prod', user_task_id: 'task:a2', step_counts: {total: 2, blocked: 1, waiting_human: 0}, updated_at: '2026-12-05T07:00:00Z'};
assert.equal(scenarioRunIsBlockedOnly(blockedOnlyRun), true);
assert.equal(scenarioRunIsBlockedOnly({status: 'waiting', step_counts: {total: 2, blocked: 1, waiting_human: 1}}), false);
assert.equal(scenarioRunIsBlockedOnly({status: 'running', step_counts: {total: 2, blocked: 1, waiting_human: 0}}), false);

const runs = [
  {run_id: 'r-done', scenario_id: 's1', status: 'done', run_kind: 'prod', user_task_id: 'task:b1', step_counts: {total: 3, done: 3}, updated_at: '2026-12-05T12:00:00Z'},
  blockedOnlyRun,
  {run_id: 'r-wait', scenario_id: 's1', status: 'waiting', run_kind: 'prod', user_task_id: 'task:a1', step_counts: {total: 4, done: 2, waiting_human: 1}, updated_at: '2026-12-05T08:00:00Z'},
  {run_id: 'r-unlink', scenario_id: 's2', status: 'running', run_kind: 'prod', user_task_id: null, step_counts: {total: 2, done: 1}, updated_at: '2026-12-05T09:00:00Z'},
  {run_id: 'r-eval', scenario_id: 's1', status: 'done', run_kind: 'eval', user_task_id: null, step_counts: {total: 2, done: 2}, updated_at: '2026-12-05T13:00:00Z'},
];
const g1 = scenarioGroupRunsByTask(runs, tasks, {includeEmptyTasks: false});
// Waiting task:a1 (urgency 4) > blocked-only task:a2 (urgency 3) > done task:b1 (urgency 1)!
assert.deepEqual(g1.taskGroups.map(g => g.taskId), ['task:a1', 'task:a2', 'task:b1']);
assert.equal(g1.taskGroups[0].stats.waiting, 1);
assert.equal(g1.taskGroups[1].stats.failed, 1);
assert.equal(g1.taskGroups[1].stats.waiting, 0);
assert.equal(g1.taskGroups[0].stats.stepsDone, 2);
assert.equal(g1.taskGroups[0].stats.stepsTotal, 4);
assert.deepEqual(g1.unlinkedRuns.map(r => r.run_id), ['r-unlink']);
assert.deepEqual(g1.evalRuns.map(r => r.run_id), ['r-eval']);

// includeEmptyTasks scoped to alpha includes task:a2 (or empty task:a3) at the end
const tasksWithEmpty = [...tasks, {id: 'task:a3', title: 'Untouched', summary: '', project_ids: ['alpha'], board_stage: 'backlog', updated_at: '2026-12-05T14:00:00Z'}];
const g2 = scenarioGroupRunsByTask(runs.filter(r => r.user_task_id !== 'task:b1'), tasksWithEmpty, {includeEmptyTasks: true, projectFilter: 'alpha'});
assert.deepEqual(g2.taskGroups.map(g => g.taskId), ['task:a1', 'task:a2', 'task:a3']);

// taskFilterId isolates one task and hides unrelated unlinked/eval runs
const g3 = scenarioGroupRunsByTask(runs, tasks, {taskFilterId: 'task:b1'});
assert.deepEqual(g3.taskGroups.map(g => g.taskId), ['task:b1']);
assert.equal(g3.unlinkedRuns.length, 0);
assert.equal(g3.evalRuns.length, 0);
"""
        )
        res = subprocess.run([shutil.which("node"), "-"], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_tracker_html_bilingual_task_runs_block_and_toggle_persistence(self):
        source = TRACKER_HTML.read_text(encoding="utf-8")
        words_block = source[source.index("const words={"):source.index("const $=id=>")]
        ver_fn = source[source.index("function verificationDate("):source.index("let agentsPayload=")]
        card_fn = source[source.index("function cardUrl("):source.index("function sourceLink(")]
        scn_block = source[source.index("const expandedTaskRuns=new Set();"):source.index("function renderDetail(){")]
        script = (
            words_block
            + "\n"
            + ver_fn
            + "\n" + card_fn
            + "\n"
            + scn_block
            + """
const assert = require('node:assert/strict');
let language = 'ru';
const project='alpha',view='backlog',originTask=null,$=()=>({value:''});
const location={href:''};
const t = key => words[key]?.[language === 'en' ? 1 : 0] || key;
// Every scn* localization entry must have non-empty RU and EN translations
for (const [k, pair] of Object.entries(words)) {
  if (k.startsWith('scn')) {
    assert.equal(Array.isArray(pair) && pair.length === 2, true, k);
    assert.ok(pair[0] && pair[1], 'Missing translation for ' + k);
  }
}
function node(tag, text, cls) {
  return {
    tagName: tag.toUpperCase(),
    textContent: text ?? '',
    className: cls || '',
    style: {},
    open: false,
    children: [],
    append(...kids) { this.children.push(...kids); },
  };
}
function link(label, href, cls) { const a = node('a', label, cls); a.href = href; return a; }
function collectText(el) {
  if (typeof el === 'string') return el;
  return (el.textContent || '') + ' ' + (el.children || []).map(collectText).join(' ');
}
function collectLinks(el, out = []) {
  if (!el || typeof el === 'string') return out;
  if (el.tagName === 'A' && el.href) out.push(el.href);
  for (const c of el.children || []) collectLinks(c, out);
  return out;
}

// Synthetic scenario-run IDs MUST return null even in detail mode (DB-07)
assert.equal(renderTaskScenarioRuns('task:scenario-run-1', 'alpha', [], 0, true), null);
// Empty runs in list mode -> returns null; in detail mode -> returns open details with + Start scenario link
assert.equal(renderTaskScenarioRuns('task:1', 'alpha', [], 0, false), null);
const emptyDetail = renderTaskScenarioRuns('task:1', 'alpha', [], 0, true);
assert.equal(emptyDetail.open, true);
assert.ok(collectLinks(emptyDetail).includes('/#scenarios?for_task=task%3A1&project=alpha'));

// Populated task runs render waiting gate, block chip, findings pill, and preserve open state across redraws
const sampleRun = {
  run_id: 'run-rev-0001',
  scenario_id: 'review',
  scenario_title: 'Code Review',
  scenario_version: 2,
  run_kind: 'prod',
  status: 'waiting',
  display_status: 'waiting',
  is_baseline: true,
  updated_at: '2026-12-05',
  step_counts: {total: 3, done: 1, waiting_human: 1},
  waiting_gates: [{step_key: 'signoff', title: 'Approve PR', type: 'gate', question: 'Ready?'}],
  steps_preview: [
    {step_key: 'preflight__ctx', step_id: 'preflight__ctx', title: 'Context', status: 'done', block_parent: 'preflight'},
    {step_key: 'preflight', step_id: 'preflight', title: 'Preflight Block', status: 'done', type: 'scenario'},
    {step_key: 'signoff', step_id: 'signoff', title: 'Approve PR', status: 'waiting_human'},
  ],
  findings: {total: 2, open: 1, high: 1},
  reported_artifacts: [{uri: 'richi://artifact/example/art/versions/version', entity_id:'artifact:art', step_key:'scan'}],
};
location.href='http://localhost/tracker?project=alpha';
const detail=renderTaskScenarioRuns('task:1','alpha',[sampleRun],1,true);
const target=collectLinks(detail).map(h=>new URL(h,location.href)).find(u=>u.searchParams.get('ref')==='entity:artifact:art');
assert.equal(target.pathname,'/tracker');
assert.equal(target.searchParams.get('project'),'alpha');
assert.ok(collectText(detail).includes('scan · '));
location.href='';
const listBox1 = renderTaskScenarioRuns('task:1', 'alpha', [sampleRun], 1, false);
assert.equal(listBox1.open, false);
listBox1.open = true;
listBox1.ontoggle();
const listBox2 = renderTaskScenarioRuns('task:1', 'alpha', [sampleRun], 1, false);
assert.equal(listBox2.open, true, 'Expanded state must persist across 5s board polling');
const txtRu = collectText(listBox2);
assert.ok(txtRu.includes('Code Review · v2 ★'));
assert.ok(txtRu.includes('🧩 Context'));
assert.ok(txtRu.includes('🧩 Preflight Block'));
assert.ok(txtRu.includes('Находки: откр. 1/2'));
assert.ok(collectLinks(listBox2).includes('/#scenarios?run=run-rev-0001'));

        language = 'en';
const listBoxEn = renderTaskScenarioRuns('task:1', 'alpha', [sampleRun], 1, false);
assert.ok(collectText(listBoxEn).includes('Findings: open 1/2'));
"""
        )
        res = subprocess.run([shutil.which("node"), "-"], input=script, capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_open_scenario_run_modal_dom_order_and_task_project_sync(self):
        """GD-01 regression: openScenarioRunModal obeys W3C insertBefore/append ordering and syncs --project from --task."""
        script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const scnSrc = fs.readFileSync(process.argv[1], 'utf8');
const taskSrc = fs.readFileSync(process.argv[2], 'utf8');
function mkEl(tag, cls='', txt='') {
  const listeners = {};
  const el = {
    tag, className: cls, textContent: txt, value: '', checked: false, hidden: false, style: {},
    parentNode: null, children: [],
    get options() { return this.children; },
    append(...kids) {
      for (const k of kids) {
        if (k && typeof k === 'object') k.parentNode = this;
        this.children.push(k);
      }
    },
    insertBefore(newNode, refNode) {
      if (refNode !== null && (!refNode || refNode.parentNode !== this)) {
        const err = new Error("NotFoundError: referenceNode is not a child of this node");
        err.name = 'NotFoundError';
        throw err;
      }
      if (newNode && typeof newNode === 'object') newNode.parentNode = this;
      if (refNode === null) { this.children.push(newNode); return newNode; }
      const idx = this.children.indexOf(refNode);
      this.children.splice(idx, 0, newNode);
      return newNode;
    },
    replaceChildren(...kids) {
      for (const c of this.children) if (c && typeof c === 'object') c.parentNode = null;
      this.children.length = 0;
      this.append(...kids);
    },
    add(opt) { if (opt && typeof opt === 'object') opt.parentNode = this; this.children.push(opt); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev) { for (const fn of (listeners[ev] || [])) fn(); },
    setAttribute() {}, showModal() { this.shown = true; }, close() {},
  };
  return el;
}
let shownCmd = '';
let dialogBody = null;
let modalDialog = null;
const selects = [];
const sandbox = {
  state: { mapStore: [], nodes: [], mode: 'scenarios' },
  rulesState: { editing: true },
  window: {},
  location: { hash: '#scenarios' },
  history: { replaceState() {} },
  $: () => null,
  document: { createTextNode: s => ({ textContent: s }) },
  Option: function(label, val) { return { label, value: val }; },
  make: (tag, cls, txt) => { const e = mkEl(tag, cls, txt); if (tag === 'select') selects.push(e); return e; },
  list: x => Array.isArray(x) ? x : [],
  ruleDialog: () => { modalDialog = mkEl('dialog'); dialogBody = mkEl('div'); return { dialog: modalDialog, body: dialogBody, foot: mkEl('div') }; },
  ruleField: (lbl, ctrl) => { const d = mkEl('div', 'field', lbl); d.append(ctrl); return d; },
  ruleCommandBox: () => (cmd => { shownCmd = cmd; }),
  toolButton: (lbl, fn, cls) => mkEl('button', cls, lbl),
  groupFor: () => '', titleFor: () => '',
  console, Object, Array, String, Number, Boolean, Set, Map, RegExp, Math, JSON, Date, URLSearchParams, parseInt, parseFloat, isNaN, isFinite,
};
vm.createContext(sandbox);
vm.runInContext(scnSrc, sandbox);
vm.runInContext(taskSrc, sandbox);
vm.runInContext(`
scenariosState.data = {
  schema_version: 8,
  platform: { capabilities: { scenarios: true }, checks: [] },
  projects: [{ id: 'alpha', name: 'Alpha', repo_path: '/repo/alpha' }],
  tasks: [{ id: 'task:a1', title: 'Ship Auth', board_stage: 'in_progress', project: 'alpha', project_ids: ['alpha'] }],
};
openScenarioRunModal({
  id: 'review', builtin: true, scope: 'builtin',
  definition: { title: 'Code Review', inputs: {}, steps: [] },
});
`, sandbox);
assert.equal(modalDialog.shown, true);
assert.equal(selects.length, 2); // [projSel, taskSel]
const [projSel, taskSel] = selects;
assert.equal(projSel.value, '');
// Selecting project-scoped task auto-selects `--project alpha` so `scenario run` never fails strict_workspace_run!
taskSel.value = 'task:a1';
taskSel.trigger('change');
assert.equal(projSel.value, 'alpha');
assert.ok(shownCmd.includes('--definition-scope builtin'), shownCmd);
assert.ok(shownCmd.includes('--project alpha'), shownCmd);
assert.ok(shownCmd.includes('--task task:a1'), shownCmd);
// Explicitly resetting `--project` to workspace-wide clears project-scoped `--task`!
projSel.value = '';
projSel.trigger('change');
assert.equal(taskSel.value, '');
assert.ok(!shownCmd.includes('--task'), shownCmd);
"""
        res = subprocess.run(
            [shutil.which("node"), "-e", script, str(SCENARIOS_JS), str(SCENARIO_TASKS_JS)],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
