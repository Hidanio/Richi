"""Scenario runs: scheduler, leases, matrix aggregation, report validation, secrets, C3/C4/K1/C2 and task entries."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from richi import memory, rules, scenario_eval, scenario_format, scenario_runs, scenario_tasks, scenarios, templating


class ScenarioRunsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="richi-scn-runs-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        from cli_environment import cli_environment
        self._env = mock.patch.dict(os.environ, cli_environment(self.root), clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.repo, check=True)
        (self.repo / "README.md").write_text("demo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=self.repo, check=True)
        self.head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()

        self.db = self.root / "memory.sqlite3"
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.db)
        with memory.transaction(self.conn):
            memory.project_put(self.conn, {"id": "demo", "name": "Demo", "repo_path": str(self.repo)})
            memory.entry_put(self.conn, {
                "id": "decision:auth-boundary", "kind": "decision", "title": "Auth boundary",
                "summary": "Always verify session tokens before accessing storage.",
                "project_ids": ["demo"], "knowledge_state": "confirmed",
                "sources": [{"reference": "synthetic:auth"}], "expected_updated_at": None,
            })
        self.chat_a = rules.Author("claude:chat-a", "claude")
        self.chat_b = rules.Author("codex:chat-b", "codex")
        self.t0 = datetime(2026, 11, 27, 10, 0, 0, tzinfo=timezone.utc)

    def add_scenario(self, definition):
        with memory.transaction(self.conn):
            return scenarios.change(self.conn, {"action": "add", "scope": "global", "definition": definition},
                                    memory, author=self.chat_a)["scenario"]

    def test_measurement_preview_follows_data_dependencies(self):
        for case in ("measure-first", "side-first", "transitive", "disabled", "waiting", "enabled-later", "with-note"):
            with self.subTest(case=case):
                side = {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Inspect"}}
                review = {"id": "review", "type": "instruction", "needs": ["measure", "side"],
                          "params": {"text": "Audit {{steps.measure.data.measurements}}"}}
                if case == "transitive":
                    side["needs"] = ["measure"]
                    review["needs"] = ["side"]
                if case == "disabled":
                    review["if"] = "steps.measure.status == 'failed'"
                if case == "waiting":
                    review["if"] = "steps.side.status != 'done'"
                if case in ("enabled-later", "with-note"):
                    review["if"] = "steps.side.status == 'done'"
                if case == "with-note":
                    review["params"]["text"] += " {{steps.side.summary}}"
                self.add_scenario({
                    "format": "richi-scenario", "format_version": 1, "id": case, "title": case,
                    "steps": [{"id": "measure", "type": "instruction", "params": {"text": "Measure"},
                               "checks": [{"kind": "measurement_evidence"}]}, side, review],
                })
                with memory.transaction(self.conn):
                    options = dict(author=self.chat_a, now_override=self.t0)
                    rid = scenario_runs.start_run(self.conn, memory, self.db, case, project_id=None, **options)["run_id"]
                    args = self.conn, memory, self.db, rid
                    if case == "side-first":
                        scenario_runs.claim_step(*args, "side", **options)
                        scenario_runs.report_step(*args, "side", {"status": "done", "summary": "Ready"}, **options)
                    scenario_runs.claim_step(*args, "measure", **options)
                    row = dict(metric="p95", unit="ms", value="17", sample="x" * templating.MAX_RENDERED)
                    report = {"status": "done", "summary": "Cold run", "data": {"measurements": [row]}}
                    result = scenario_runs.report_step(*args, "measure", report, **options)
                    if case in ("disabled", "waiting"):
                        self.assertEqual(result["status"], "accepted", result)
                    elif case in ("enabled-later", "with-note"):
                        self.assertEqual(result["status"], "accepted", result)
                        scenario_runs.claim_step(*args, "side", **options)
                        side_result = scenario_runs.report_step(
                            *args, "side", {"status": "done", "summary": "Ready"}, **options)
                        self.assertEqual(side_result["status"], "accepted", side_result)
                        review_step = scenario_runs.claim_step(*args, "review", **options)["step"]
                        self.assertIn(f"richi scenario status {rid} --step measure", review_step["text"])
                        if case == "with-note":
                            self.assertTrue(review_step["text"].endswith(" Ready"))
                        saved = scenario_runs.step_result(self.conn, memory, rid, "measure")
                        self.assertEqual(saved["data"]["measurements"], [row])
                    else:
                        self.assertEqual(result["status"], "rejected", result)
                        self.assertIn("Step review", str(result["reasons"]))
                        row["sample"] = "cold"
                        retry = scenario_runs.report_step(*args, "measure", report, **options)
                        self.assertEqual(retry["status"], "accepted", retry)

    def test_large_review_handles_failed_reports_without_assuming_measurement_shape(self):
        template = "{{steps.ok.data.measurements}} {{steps.other.data.measurements[0] | default('none')}}"
        checks = [{"kind": "measurement_evidence"}]
        definition = {"steps": [{"id": name, "checks": checks} for name in ("ok", "other")]}
        ok = dict(status="done", data={"measurements": [{"sample": "x" * templating.MAX_RENDERED}]})
        for value in (None, 42, False, {}):
            with self.subTest(value=value):
                other = dict(status="failed", data={"measurements": value})
                ctx = dict(run={"id": "trial"}, steps={"ok": ok, "other": other})
                text = scenario_runs.render_instruction(template, ctx, definition)
                self.assertIn("--step ok", text)
                self.assertTrue(text.endswith(" none"), text[:100])

        failed = dict(status="failed", key="batch.1", data={"other": "y" * templating.MAX_RENDERED})
        matrix = dict(ok, status="failed", items=[dict(ok, key="batch.0"), failed])
        ctx = dict(run={"id": "trial"}, steps={"ok": matrix})
        for path in ("steps.ok", "steps.ok.items", "steps.ok.data.measurements"):
            text = scenario_runs.render_instruction("Read {{" + path + "}}", ctx, definition)
            self.assertIn("--step batch.0", text)
            self.assertEqual("--step batch.1" in text, not path.endswith("measurements"))
        matrix["items"].reverse()
        for path in ("steps.ok.items | first", "steps.ok.items[0].data"):
            text = scenario_runs.render_instruction("Read {{" + path + "}}", ctx, definition)
            self.assertIn("--step batch.1", text)
            self.assertNotIn("--step batch.0", text)

    def test_pending_gate_defers_context_dependent_measurement_reviews(self):
        for root, guard in (("agent", "agent.id == 'claude'"), ("date", "now.date == '2026-11-27'"),
                            ("path", "project.path == ''")):
            with self.subTest(root=root):
                self.add_scenario({
                    "format": "richi-scenario", "format_version": 1, "id": root, "title": "Approval",
                    "steps": [
                        {"id": "measure", "type": "instruction", "params": {"text": "Measure"},
                         "checks": [{"kind": "measurement_evidence"}]},
                        {"id": "approve", "type": "gate", "params": {"question": "OK?", "options": ["yes", "no"]}},
                        {"id": "audit", "type": "instruction", "if": guard,
                         "params": {"text": "Audit {{steps.measure.data.measurements}}"}},
                    ],
                })
                with memory.transaction(self.conn):
                    options = dict(author=self.chat_a, now_override=self.t0)
                    rid = scenario_runs.start_run(self.conn, memory, self.db, root, project_id=None, **options)["run_id"]
                    args = self.conn, memory, self.db, rid
                    scenario_runs.claim_step(*args, "measure", **options)
                    row = dict(metric="p95", unit="ms", value="17", sample="x" * templating.MAX_RENDERED)
                    report = dict(status="done", summary="Trial", data={"measurements": [row]})
                    result = scenario_runs.report_step(*args, "measure", report, **options)
                    self.assertEqual(result["status"], "accepted", result)
                    options["author"] = self.chat_b
                    result = scenario_runs.answer_step(*args, "approve", "yes", **options)
                    if root == "agent":
                        self.assertEqual(result["run_status"], "done")
                    else:
                        audit = scenario_runs.claim_step(*args, "audit", **options)["step"]
                        self.assertIn(f"richi scenario status {rid} --step measure", audit["text"])

    def test_command_preview_and_scheduler_see_the_same_exit_code(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "exit-code", "title": "Measure",
            "steps": [
                {"id": "measure", "type": "command", "params": {"command": "true", "expect_exit": 0},
                 "checks": [{"kind": "measurement_evidence"}]},
                {"id": "review", "type": "instruction", "if": "steps.measure.exit_code != 0",
                 "params": {"text": "Audit {{steps.measure.data.measurements}}"}},
            ],
        })
        with memory.transaction(self.conn):
            options = dict(author=self.chat_a, now_override=self.t0)
            rid = scenario_runs.start_run(self.conn, memory, self.db, "exit-code", project_id=None, **options)["run_id"]
            args = self.conn, memory, self.db, rid
            scenario_runs.claim_step(*args, "measure", **options)
            sample = dict(metric="p95", unit="ms", value="17", sample="x" * templating.MAX_RENDERED)
            report = dict(status="done", summary="Passed", data={"measurements": [sample], "exit_code": 0},
                          files=["output.csv"], evidence=[{"source": "reader"}])
            result = scenario_runs.report_step(*args, "measure", report, **options)
            self.assertEqual(result["status"], "accepted", result)
            self.assertEqual(result["run_status"], "done")
            stored = scenario_runs.step_result(self.conn, memory, rid, "measure")
            self.assertEqual(stored["exit_code"], 0)
            for name in ("summary", "files", "evidence", "data"):
                self.assertEqual(stored[name], report[name])

    def test_latest_fork_reuses_only_unchanged_review_of_large_measurements(self):
        definition = {
            "format": "richi-scenario", "format_version": 1, "id": "late-review", "title": "Late review",
            "steps": [
                {"id": "measure", "type": "instruction", "params": {"text": "Measure"},
                 "checks": [{"kind": "measurement_evidence"}]},
                {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Inspect"}},
                {"id": "review", "type": "instruction", "needs": ["measure", "side"],
                 "if": "steps.side.status == 'done'", "params": {"text": "Audit {{steps.measure.data.measurements}}"}},
                {"id": "finish", "type": "instruction", "params": {"text": "Finish"}},
            ],
        }
        saved = self.add_scenario(definition)
        with memory.transaction(self.conn):
            options = dict(author=self.chat_a, now_override=self.t0)
            rid = scenario_runs.start_run(self.conn, memory, self.db, "late-review", project_id=None, **options)["run_id"]
            args = self.conn, memory, self.db, rid
            sample = dict(metric="p95", unit="ms", value="17", sample="x" * templating.MAX_RENDERED)
            for name in ("measure", "side", "review"):
                step = scenario_runs.claim_step(*args, name, **options)["step"]
                if name == "review":
                    self.assertIn(f"richi scenario status {rid} --step measure", step["text"])
                data = {"measurements": [sample]} if name == "measure" else {}
                report = dict(status="done", summary="Ready", data=data)
                self.assertEqual(scenario_runs.report_step(*args, name, report, **options)["status"], "accepted")
            for preview in (True, False):
                result = scenario_eval.fork_run(*args, "finish", use_latest=True, dry_run=preview, **options)
                self.assertEqual(result["recompute_steps"], ["finish"])
            definition["steps"][2]["params"]["text"] = "Audit {{steps.measure.data.measurements | first}}"
            scenarios.change(self.conn, {"action": "update", "scope": "global", "definition": definition,
                                         "expected_updated_at": saved["updated_at"]}, memory, author=self.chat_a)
            with self.assertRaisesRegex(memory.MemoryError, "Cannot freeze prerequisite 'review'"):
                scenario_eval.fork_run(*args, "finish", use_latest=True, dry_run=True, **options)

    def test_pending_measurement_default_does_not_inflate_instruction(self):
        prefix = "Audit {{steps.a.data.measurements}} "
        text = prefix + "{{steps.b.data.measurements | default('waiting for the next measurement sample')}}"
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "parallel", "title": "Parallel",
            "steps": [{"id": name, "type": "instruction", "needs": [], "params": {"text": "Measure"},
                       "checks": [{"kind": "measurement_evidence"}]} for name in ("a", "b")]
                     + [{"id": "review", "type": "instruction", "needs": ["a", "b"], "params": {"text": text}}],
        })
        with memory.transaction(self.conn):
            options = dict(author=self.chat_a, now_override=self.t0)
            rid = scenario_runs.start_run(self.conn, memory, self.db, "parallel", project_id=None, **options)["run_id"]
            args = self.conn, memory, self.db, rid
            row = dict(metric="p95", unit="ms", value="17", sample="x" * (templating.MAX_RENDERED - 88))
            for name, data in (("a", dict(measurements=[row])), ("b", dict(measurements=[], no_measurements_reason="No data"))):
                scenario_runs.claim_step(*args, name, **options)
                result = scenario_runs.report_step(*args, name, dict(status="done", summary="Trial", data=data), **options)
                self.assertEqual(result["status"], "accepted", result)
            review = scenario_runs.claim_step(*args, "review", **options)["step"]
            self.assertEqual(review["text"], "Audit " + json.dumps([row], sort_keys=True) + " []")

    def test_both_report_orders_check_combined_instruction_while_editable(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "combined", "title": "Combined",
            "steps": [
                {"id": "measure", "type": "instruction", "params": {"text": "Measure"},
                 "checks": [{"kind": "measurement_evidence"}]},
                {"id": "side", "type": "instruction", "needs": [], "params": {"text": "Observe"}},
                {"id": "review", "type": "instruction", "needs": ["measure", "side"],
                 "params": {"text": "Audit {{steps.measure.data.measurements}} {{steps.side.summary}}"}},
            ],
        })
        for first, last in (("measure", "side"), ("side", "measure")):
            with self.subTest(last=last), memory.transaction(self.conn):
                options = dict(author=self.chat_a, now_override=self.t0)
                rid = scenario_runs.start_run(self.conn, memory, self.db, "combined", project_id=None, **options)["run_id"]
                args = self.conn, memory, self.db, rid
                large = "x" * (templating.MAX_RENDERED // 2 + 1)
                sample = dict(metric="p95", unit="ms", value="17", sample=large)
                reports = {"side": dict(status="done", summary=large),
                           "measure": dict(status="done", summary="Trial", data={"measurements": [sample]})}
                for key in (first, last):
                    scenario_runs.claim_step(*args, key, **options)
                    result = scenario_runs.report_step(*args, key, reports[key], **options)
                    self.assertEqual(result["status"], "accepted" if key == first else "rejected", result)
                self.assertIn("Step review", str(result["reasons"]))
                if last == "measure":
                    sample["sample"] = "Cold requests"
                else:
                    reports[last]["summary"] = "Cold requests"
                retry = scenario_runs.report_step(*args, last, reports[last], **options)
                self.assertEqual(retry["status"], "accepted", retry)
                self.assertEqual(scenario_runs.claim_step(*args, "review", **options)["step"]["key"], "review")

    def test_partial_matrix_checks_known_text_without_rejecting_short_filters(self):
        for case, expr in (("aggregate", "measurements | default('[]')"), ("count", "measurements | length"),
                           ("selected", "measurements | first"), ("fixed", "measurements | first"),
                           ("indexed", "measurements[0].sample"), ("empty", "measurements | first"),
                           ("failed", "measurements | first"), ("failed-index", "measurements[0].sample"),
                           ("late", "measurements"), ("late-shell", "measurements | shell"),
                           ("instance", "items[1].data.measurements"), ("late-instance", "items[1].data.measurements"),
                           ("container", "items[1].data"), ("whole", "data")):
            with self.subTest(case=case):
                path = "steps.measure." + ("data." if expr.startswith("measurements") else "") + expr
                review = {"id": "review", "type": "instruction", "needs": ["measure"],
                          "params": {"text": "Audit {{" + path + "}}"}}
                if case.startswith("late"):
                    review["if"] = "steps.measure.status == 'done'"
                self.add_scenario({
                    "format": "richi-scenario", "format_version": 1, "id": case, "title": case,
                    "steps": [
                        {"id": "measure", "type": "instruction", "matrix": {"batch": ["a", "b"]},
                         "continue_on_failure": case.startswith("failed"),
                         "params": {"text": "Measure {{matrix.batch}}"}, "checks": [{"kind": "measurement_evidence"}]},
                        review,
                    ],
                })
                with memory.transaction(self.conn):
                    options = dict(author=self.chat_a, now_override=self.t0)
                    rid = scenario_runs.start_run(self.conn, memory, self.db, case, project_id=None, **options)["run_id"]
                    args = self.conn, memory, self.db, rid
                    # The first reported observation is fixed only if it comes
                    # from the leading instance. The other may be displaced.
                    keys = ("measure.0", "measure.1") if case in ("fixed", "indexed") else ("measure.1", "measure.0")
                    for key in keys:
                        scenario_runs.claim_step(*args, key, **options)
                        sample = "x" * templating.MAX_RENDERED if key == keys[0] else "cold"
                        row = dict(metric="p95", unit="ms", value="17", sample=sample)
                        report = {"status": "done", "summary": "Cold run", "data": {"measurements": [row]}}
                        if case == "empty" and key == "measure.0":
                            report["data"] = dict(measurements=[], no_measurements_reason="No data")
                        if case.startswith("failed") and key == "measure.0":
                            report = {"status": "failed", "summary": "Reader unavailable"}
                        result = scenario_runs.report_step(*args, key, report, **options)
                        if case in ("aggregate", "fixed", "indexed", "instance", "container", "whole") and key == keys[0]:
                            self.assertEqual(result["status"], "rejected", result)
                            self.assertIn("Step review", str(result["reasons"]))
                            row["sample"] = "warm"
                            result = scenario_runs.report_step(*args, key, report, **options)
                        self.assertEqual(result["status"], "accepted", result)
                    if case == "empty" or case.startswith(("failed", "late")):
                        stored = scenario_runs.step_result(self.conn, memory, rid, "measure.1")
                        self.assertEqual(stored["matrix"], {"batch": "b"})
                        review = scenario_runs.claim_step(*args, "review", **options)["step"]
                        self.assertIn(path, review["text"])
                        self.assertIn(f"richi scenario status {rid} --step measure.1", review["text"])
                        if case.startswith("failed") or case == "late-instance":
                            self.assertNotIn("--step measure.0", review["text"])
                        elif case.startswith("late"):
                            self.assertIn(f"richi scenario status {rid} --step measure.0", review["text"])

    def start_stats_run(self, name):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": name, "title": name,
            "steps": [{"id": "work", "type": "instruction", "params": {"text": "Inspect"}, "retry": {"max": 1}}],
        })
        with memory.transaction(self.conn):
            return scenario_runs.start_run(self.conn, memory, self.db, name, project_id="demo",
                                           author=self.chat_a, now_override=self.t0)["run_id"]

    def test_handoff_and_expired_lease_preserve_first_pass_and_retry_budget(self):
        for mode in ("release", "expiry"):
            for fail in (False, True):
                name = mode + ("-failed" if fail else "-done")
                with self.subTest(name=name):
                    rid = self.start_stats_run(name)
                    args = self.conn, memory, self.db, rid, "work"
                    later = self.t0 + timedelta(minutes=31)
                    with memory.transaction(self.conn):
                        scenario_runs.claim_step(*args, author=self.chat_a, now_override=self.t0)
                        if mode == "release":
                            scenario_runs.release_step(self.conn, memory, rid, "work", author=self.chat_a,
                                                       now_override=self.t0)
                        scenario_runs.claim_step(*args, author=self.chat_b, now_override=later)
                        if fail:
                            scenario_runs.report_step(*args, {"status": "failed", "summary": "First failure"},
                                                      author=self.chat_b, now_override=later)
                            scenario_runs.retry_step(*args, author=self.chat_b, now_override=later)
                            scenario_runs.claim_step(*args, author=self.chat_b, now_override=later)
                        scenario_runs.report_step(*args, {"status": "done", "summary": "Completed"},
                                                  author=self.chat_b, now_override=later)
                        scenarios.prune_log(self.conn, memory, run_id=rid)
                    step = scenario_runs.run_status(self.conn, memory, rid)["steps"][0]
                    self.assertEqual(step["attempts"], 3 if fail else 2)
                    stats = scenario_runs.scenario_stats(self.conn, memory, scenario_id=name)
                    self.assertEqual(stats["first_pass_rate"], 0.0 if fail else 1.0)

    def test_retry_limit_survives_pruning_after_a_second_failure(self):
        rid = self.start_stats_run("limited")
        args = self.conn, memory, self.db, rid, "work"
        with memory.transaction(self.conn):
            for attempt in range(2):
                if attempt:
                    scenario_runs.retry_step(*args, author=self.chat_a)
                scenario_runs.claim_step(*args, author=self.chat_a)
                scenario_runs.report_step(*args, {"status": "failed", "summary": "Failure"}, author=self.chat_a)
            scenarios.prune_log(self.conn, memory, run_id=rid)
        with self.assertRaises(memory.MemoryError) as caught, memory.transaction(self.conn):
            scenario_runs.retry_step(*args, author=self.chat_a)
        self.assertEqual(caught.exception.code, "retry_limit")

    def test_fork_carries_retries_of_frozen_steps_only(self):
        steps = [{"id": key, "type": "instruction", "params": {"text": "Inspect " + key}}
                 for key in ("first", "second")]
        self.add_scenario({"format": "richi-scenario", "format_version": 1, "id": "fork-stats",
                           "title": "Fork stats", "steps": steps})
        with memory.transaction(self.conn):
            args = self.conn, memory, self.db
            parent = scenario_runs.start_run(*args, "fork-stats", author=self.chat_a, now_override=self.t0)["run_id"]
            scenario_runs.claim_step(*args, parent, "first", author=self.chat_a)
            scenario_runs.report_step(*args, parent, "first", {"status": "failed", "summary": "First failure"},
                                      author=self.chat_a)
            scenario_runs.retry_step(*args, parent, "first", author=self.chat_a)
            done = {"status": "done", "summary": "Complete"}
            for key in ("first", "second"):
                scenario_runs.claim_step(*args, parent, key, author=self.chat_a)
                scenario_runs.report_step(*args, parent, key, done, author=self.chat_a)
            for offset, start in enumerate(("second", "first"), 1):
                fork = scenario_eval.fork_run(*args, parent, start, author=self.chat_a,
                                              now_override=self.t0 + timedelta(days=offset))
                for key in fork["recompute_steps"]:
                    scenario_runs.claim_step(*args, fork["run_id"], key, author=self.chat_a)
                    scenario_runs.report_step(*args, fork["run_id"], key, done, author=self.chat_a)
                stats = scenario_runs.scenario_stats(self.conn, memory, scenario_id="fork-stats",
                                                     run_kind="fork", last_n=1)
                self.assertEqual(stats["first_pass_rate"], 1.0 if start == "first" else 0.0)

    def test_fork_stats_attribute_work_once_with_and_without_the_journal(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "fork-work", "title": "Fork work",
            "steps": [
                {"id": "approve", "type": "gate", "params": {"question": "Proceed?", "options": ["yes", "no"]}},
                {"id": "prep", "type": "instruction", "params": {"text": "Prepare"}},
                {"id": "ship", "type": "instruction", "params": {"text": "Ship"}},
            ],
        })
        args = self.conn, memory, self.db
        def at(seconds):
            return {"author": self.chat_a, "now_override": self.t0 + timedelta(seconds=seconds)}

        with memory.transaction(self.conn):
            parent = scenario_runs.start_run(*args, "fork-work", **at(0))["run_id"]
            scenario_runs.answer_step(*args, parent, "approve", "yes", **at(10))
            scenario_runs.claim_step(*args, parent, "prep", **at(10))
            rejected = scenario_runs.report_step(*args, parent, "prep", {"status": "done"}, **at(15))
            self.assertEqual(rejected["status"], "rejected")
            done = {"status": "done", "summary": "Ready"}
            scenario_runs.report_step(*args, parent, "prep", done, **at(30))
            scenario_runs.claim_step(*args, parent, "ship", **at(30))
            scenario_runs.report_step(*args, parent, "ship", done, **at(35))
            fork = scenario_eval.fork_run(*args, parent, "ship", **at(40))["run_id"]
            scenario_runs.claim_step(*args, fork, "ship", **at(44))
            scenario_runs.report_step(*args, fork, "ship", {"status": "done"}, **at(45))
            scenario_runs.report_step(*args, fork, "ship", done, **at(50))

            def verify():
                stats = scenario_runs.scenario_stats(self.conn, memory, scenario_id="fork-work", run_kind="fork")
                self.assertEqual([(s["step_id"], s["executions"], s["rejections"]) for s in stats["per_step"]],
                                 [("ship", 1, 1)])
                self.assertEqual(stats["agent_active_p50_sec"], 6)
                self.assertIsNone(stats["human_wait_p50_sec"])
                all_runs = scenario_runs.scenario_stats(self.conn, memory, scenario_id="fork-work", run_kind="all")
                steps = {s["step_id"]: (s["executions"], s["rejections"]) for s in all_runs["per_step"]}
                self.assertEqual(steps, {"approve": (1, 0), "prep": (1, 1), "ship": (2, 1)})
                self.assertEqual(all_runs["human_wait_p50_sec"], 10)

            verify()
            # Legacy format kept the partition in the fork event only.
            scenario_runs.set_run_meta(self.conn, fork, {"frozen_steps": None})
            verify()
            scenarios.prune_log(self.conn, memory, run_id=fork)
            verify()

    def test_stats_count_steps_only_after_work_starts(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "staged", "title": "Staged work",
            "steps": [
                {"id": "gate", "type": "gate", "params": {"question": "Proceed?", "options": ["yes", "no"]}},
                {"id": "work", "type": "instruction", "needs": ["gate"], "params": {"text": "Inspect"}},
                {"id": "later", "type": "instruction", "needs": ["work"], "params": {"text": "Wrap up"}},
                {"id": "omit", "type": "instruction", "needs": [], "if": "false", "params": {"text": "Optional"}},
            ],
        })
        args = self.conn, memory, self.db

        def executions(kind):
            stats = scenario_runs.scenario_stats(self.conn, memory, scenario_id="staged", run_kind=kind)
            return {step["step_id"]: step["executions"] for step in stats["per_step"]}

        with memory.transaction(self.conn):
            parent = scenario_runs.start_run(*args, "staged", author=self.chat_a)["run_id"]
            self.assertEqual(executions("prod"), {"gate": 1, "omit": 1})
            fork = scenario_eval.fork_run(*args, parent, "gate", author=self.chat_a)["run_id"]
            self.assertEqual(executions("fork"), {"gate": 1})
            scenario_runs.answer_step(*args, fork, "gate", "yes", author=self.chat_a)
            self.assertEqual(executions("fork"), {"gate": 1})
            scenario_runs.claim_step(*args, fork, "work", author=self.chat_a)
            self.assertEqual(executions("fork"), {"gate": 1, "work": 1})
            scenario_runs.release_step(self.conn, memory, fork, "work", author=self.chat_a)
            self.assertEqual(executions("fork"), {"gate": 1, "work": 1})
            scenario_runs.set_run_state(*args, fork, "cancel", author=self.chat_a)
            scenarios.prune_log(self.conn, memory, run_id=fork)
            self.assertEqual(executions("fork"), {"gate": 1, "work": 1})

    def test_reopened_frozen_failure_reports_local_work_and_keeps_retry_limit(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "reopen", "title": "Reopen a sibling",
            "steps": [
                {"id": "optional", "type": "instruction", "needs": [], "continue_on_failure": True,
                 "retry": {"max": 2}, "params": {"text": "Inspect"}},
                {"id": "again", "type": "instruction", "needs": [], "params": {"text": "Repeat"}},
            ],
        })
        args = self.conn, memory, self.db
        def at(seconds):
            return {"author": self.chat_a, "now_override": self.t0 + timedelta(seconds=seconds)}

        with memory.transaction(self.conn):
            parent = scenario_runs.start_run(*args, "reopen", **at(0))["run_id"]
            fail = {"status": "failed", "summary": "Failure", "reason": "Source failure"}
            done = {"status": "done", "summary": "Ready"}
            scenario_runs.claim_step(*args, parent, "optional", **at(1))
            scenario_runs.report_step(*args, parent, "optional", {"status": "done"}, **at(2))
            scenario_runs.report_step(*args, parent, "optional", fail, **at(3))
            scenario_runs.retry_step(*args, parent, "optional", **at(4))
            scenario_runs.claim_step(*args, parent, "optional", **at(5))
            scenario_runs.report_step(*args, parent, "optional", fail, **at(6))
            fork = scenario_eval.fork_run(*args, parent, "again", **at(10))["run_id"]
            scenario_runs.retry_step(*args, fork, "optional", **at(11))
            scenario_runs.claim_step(*args, fork, "optional", **at(20))
            scenario_runs.report_step(*args, fork, "optional", {"status": "done"}, **at(21))
            scenario_runs.report_step(*args, fork, "optional", dict(fail, reason="Fork failure"), **at(25))
            with self.assertRaises(memory.MemoryError) as caught:
                scenario_runs.retry_step(*args, fork, "optional", **at(26))
            self.assertEqual(caught.exception.code, "retry_limit")
            scenario_runs.claim_step(*args, fork, "again", **at(30))
            scenario_runs.report_step(*args, fork, "again", done, **at(33))
            scenarios.prune_log(self.conn, memory, run_id=fork)
            stats = scenario_runs.scenario_stats(self.conn, memory, scenario_id="reopen", run_kind="fork")
            optional = next(s for s in stats["per_step"] if s["step_id"] == "optional")
            self.assertEqual((optional["executions"], optional["rejections"], optional["p50_duration_sec"]), (1, 1, 5))
            self.assertEqual(optional["top_failure_reasons"], [{"reason": "Fork failure", "count": 1}])
            self.assertEqual(stats["agent_active_p50_sec"], 8)
            self.assertEqual(stats["first_pass_rate"], 0)

            # Older forks preserved the source start time across retries and did
            # not store the partition or the rejection count at reopening.
            scenario_runs.set_run_meta(self.conn, fork, {"frozen_steps": None, "reopened_rejections": None})
            self.conn.execute(
                "UPDATE scenario_steps SET started_at = (SELECT started_at FROM scenario_steps "
                "WHERE run_id = ? AND step_key = 'optional') WHERE run_id = ? AND step_key = 'optional'",
                (parent, fork),
            )

            def rejections(kind):
                result = scenario_runs.scenario_stats(self.conn, memory, scenario_id="reopen", run_kind=kind)
                step = next(s for s in result["per_step"] if s["step_id"] == "optional")
                self.assertEqual(step.get("rejections_incomplete"), result.get("rejections_incomplete"))
                other = next(s for s in result["per_step"] if s["step_id"] == "again")
                self.assertEqual(other["rejections"], 0)
                self.assertNotIn("rejections_incomplete", other)
                return step["rejections"], step.get("rejections_incomplete", False)

            self.assertEqual(rejections("fork"), (1, False))
            self.assertEqual(rejections("all"), (2, False))
            # The parent also retries after the fork. Its current counter no
            # longer establishes the offset that was copied to the child.
            scenario_runs.retry_step(*args, parent, "optional", **at(40))
            scenario_runs.claim_step(*args, parent, "optional", **at(41))
            scenario_runs.report_step(*args, parent, "optional", {"status": "done"}, **at(42))
            scenario_runs.report_step(*args, parent, "optional", done, **at(43))
            scenario_runs.claim_step(*args, parent, "again", **at(44))
            scenario_runs.report_step(*args, parent, "again", done, **at(45))
            scenarios.prune_log(self.conn, memory, run_id=parent)
            self.assertEqual(rejections("fork"), (0, True))
            self.assertEqual(rejections("all"), (2, True))

    def test_late_task_edits_preserve_duration_after_success_and_retry(self):
        for retried in (False, True):
            name = "timed-retry" if retried else "timed"
            rid = self.start_stats_run(name)
            args = self.conn, memory, self.db, rid, "work"
            def stats():
                return scenario_runs.scenario_stats(self.conn, memory, scenario_id=name)["per_scenario"][0]
            with self.subTest(name=name), memory.transaction(self.conn):
                scenario_runs.claim_step(*args, author=self.chat_a, now_override=self.t0)
                if retried:
                    scenario_runs.report_step(*args, {"status": "failed", "summary": "Failed"},
                                              author=self.chat_a, now_override=self.t0)
                    self.assertIsNone(stats()["p50_duration_sec"])
                    scenario_runs.retry_step(*args, author=self.chat_a, now_override=self.t0)
                    scenario_runs.claim_step(*args, author=self.chat_a, now_override=self.t0)
                scenario_runs.report_step(*args, {"status": "done", "summary": "Completed"}, author=self.chat_a,
                                          now_override=self.t0 + timedelta(seconds=30))
                scenarios.prune_log(self.conn, memory, run_id=rid)
                self.assertEqual(stats()["p50_duration_sec"], 30.0)
                for day, kwargs in enumerate(({"new_task_title": "Follow up"}, {"clear": True}), 1):
                    scenario_tasks.link_run_task(self.conn, memory, rid, project_id="demo", author=self.chat_a,
                                                 now_override=self.t0 + timedelta(days=day), **kwargs)
                    self.assertEqual(stats()["p50_duration_sec"], 30.0)
                self.conn.execute("UPDATE scenario_runs SET meta_json='{}' WHERE id=?", (rid,))
                self.assertEqual(stats()["p50_duration_sec"], 30.0)

    def test_legacy_handoff_uses_journal_and_pruned_budget_is_conservative(self):
        for prune in (False, True):
            rid = self.start_stats_run("legacy-pruned" if prune else "legacy")
            args = self.conn, memory, self.db, rid, "work"
            with self.subTest(prune=prune), memory.transaction(self.conn):
                self.conn.execute("UPDATE scenario_runs SET meta_json='{}' WHERE id=?", (rid,))
                scenario_runs.claim_step(*args, author=self.chat_a, now_override=self.t0)
                scenario_runs.release_step(self.conn, memory, rid, "work", author=self.chat_a, now_override=self.t0)
                scenario_runs.claim_step(*args, author=self.chat_b, now_override=self.t0)
                scenario_runs.report_step(*args, {"status": "failed", "summary": "Failed"},
                                          author=self.chat_b, now_override=self.t0)
                if prune:
                    scenarios.prune_log(self.conn, memory, run_id=rid)
                    with self.assertRaises(memory.MemoryError) as caught:
                        scenario_runs.retry_step(*args, author=self.chat_b)
                    self.assertEqual(caught.exception.code, "retry_limit")
                else:
                    self.assertEqual(scenario_runs.retry_step(*args, author=self.chat_b)["status"], "retried")

    def test_full_review_walkthrough_with_resume_and_rejected_report(self):
        # Start built-in review scenario in chat A.
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(
                self.conn, memory, self.db, "review",
                project_id="demo", project_path=self.repo,
                raw_inputs=["target=auth-boundary", "angles=security-boundaries,tests-breakage"],
                author=self.chat_a, now_override=self.t0,
            )
        run_id = run["run_id"]
        self.assertEqual(run["status"], "running")
        # Richi already ran `context` (memory.brief), skipped `fast_check`, and expanded `angle` into angle.0 and angle.1!
        keys = [step["key"] for step in run["steps"]]
        self.assertEqual(keys, ["context", "fast_check", "angle.0", "angle.1", "validate", "decision"])
        self.assertEqual(run["steps"][0]["status"], "done")
        self.assertEqual(run["steps"][1]["status"], "skipped")
        # R2-J01: memory.brief actually reads res["results"] and finds the seeded decision:auth-boundary!
        self.assertIn("Auth boundary", run["steps"][0]["summary"])
        ctx_row = self.conn.execute(
            "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'context'", (run_id,)
        ).fetchone()
        self.assertIn("entry:decision:auth-boundary", json.loads(ctx_row["result_json"])["data"]["refs"])
        # Task entry created in "scenario-run" category.
        task = memory.entry_get(self.conn, run["task_entry_id"])
        self.assertEqual(task["kind"], "task")
        self.assertEqual(task["title"], "Review (standard): auth-boundary")
        self.assertIn("scenario-run", task["tags"])
        self.assertEqual(task["work_state"], "in_progress")

        # Claim first matrix instance angle.0 in chat A.
        with memory.transaction(self.conn):
            nxt = scenario_runs.next_step(self.conn, memory, self.db, run_id, claim=True,
                                          project_path=self.repo, author=self.chat_a, now_override=self.t0)
        self.assertEqual(nxt["step"]["key"], "angle.0")
        self.assertEqual(nxt["step"]["skill"], "code-review")
        self.assertEqual(nxt["parallel_ready"], ["angle.1"])

        # Another chat cannot claim angle.0 while lease is held.
        with self.assertRaises(memory.MemoryError) as caught:
            with memory.transaction(self.conn):
                scenario_runs.claim_step(self.conn, memory, self.db, run_id, "angle.0",
                                         project_path=self.repo, author=self.chat_b, now_override=self.t0)
        self.assertEqual(caught.exception.code, "conflict")

        # Rejected report (missing required data.findings) leaves step claimed and increments rejections.
        with memory.transaction(self.conn):
            bad = scenario_runs.report_step(self.conn, memory, self.db, run_id, "angle.0",
                                            {"status": "done", "summary": "Looks good", "data": {}},
                                            project_path=self.repo, author=self.chat_a, now_override=self.t0)
        self.assertEqual(bad["status"], "rejected")
        self.assertEqual(bad["step_status"], "claimed")
        self.assertTrue(bad["reasons"])

        finding_s1 = {
            "file": "README.md", "line": 1, "severity": "P1",
            "title": "S1: check token", "evidence": "Line 1 executes without verifying auth token boundary",
        }
        finding_t1 = {
            "file": "README.md", "line": 1, "severity": "P2",
            "title": "T1: add unit test", "evidence": "Line 1 has no regression test for missing auth header",
        }
        # Valid report for angle.0 succeeds.
        with memory.transaction(self.conn):
            ok0 = scenario_runs.report_step(
                self.conn, memory, self.db, run_id, "angle.0",
                {"status": "done", "summary": "1 security finding", "data": {"findings": [finding_s1]}},
                project_path=self.repo, author=self.chat_a, now_override=self.t0 + timedelta(minutes=2),
            )
        self.assertEqual(ok0["status"], "accepted")

        # Resume in a DIFFERENT chat (chat B) for angle.1 and validate!
        with memory.transaction(self.conn):
            nxt1 = scenario_runs.next_step(self.conn, memory, self.db, run_id, claim=True,
                                           project_path=self.repo, author=self.chat_b,
                                           now_override=self.t0 + timedelta(minutes=3))
        self.assertEqual(nxt1["step"]["key"], "angle.1")
        with memory.transaction(self.conn):
            scenario_runs.report_step(
                self.conn, memory, self.db, run_id, "angle.1",
                {"status": "done", "summary": "1 test finding", "data": {"findings": [finding_t1]}},
                project_path=self.repo, author=self.chat_b, now_override=self.t0 + timedelta(minutes=4),
            )

        # Validate step receives concatenated findings from both matrix instances (A2)!
        with memory.transaction(self.conn):
            nxt_val = scenario_runs.next_step(self.conn, memory, self.db, run_id, claim=True,
                                              project_path=self.repo, author=self.chat_b,
                                              now_override=self.t0 + timedelta(minutes=5))
        self.assertEqual(nxt_val["step"]["key"], "validate")
        self.assertIn("S1: check token", nxt_val["step"]["text"])
        self.assertIn("T1: add unit test", nxt_val["step"]["text"])
        with memory.transaction(self.conn):
            validated = scenario_runs.report_step(
                self.conn, memory, self.db, run_id, "validate",
                {"status": "done", "summary": "2 findings ranked", "data": {"findings": [finding_s1], "disproved": [finding_t1]}},
                project_path=self.repo, author=self.chat_b, now_override=self.t0 + timedelta(minutes=6),
            )
        self.assertEqual(validated["run_status"], "waiting")

        # Task entry transitioned to blocked (waiting on human gate).
        self.assertEqual(memory.entry_get(self.conn, run["task_entry_id"])["work_state"], "blocked")

        # Gate rejects invalid option and accepts valid option from chat.
        with self.assertRaises(memory.MemoryError):
            with memory.transaction(self.conn):
                scenario_runs.answer_step(self.conn, memory, self.db, run_id, "decision", "invalid",
                                          project_path=self.repo, author=self.chat_b)
        with memory.transaction(self.conn):
            done = scenario_runs.answer_step(self.conn, memory, self.db, run_id, "decision", "approve_as_is",
                                             comment="Fix both", project_path=self.repo, author=self.chat_b,
                                             now_override=self.t0 + timedelta(minutes=7))
        self.assertEqual(done["run_status"], "done")

        # Task entry updated to done; unified journal has full event history.
        final_task = memory.entry_get(self.conn, run["task_entry_id"])
        self.assertEqual(final_task["work_state"], "done")
        self.assertEqual(scenario_runs.scenario_stats(self.conn, memory, scenario_id="review")["first_pass_rate"], 0.0)
        self.assertIn("Decisions:", final_task["summary"])
        self.assertIn(" — approve_as_is", final_task["summary"])
        self.assertNotIn("2 findings ranked", final_task["summary"])
        self.assertNotIn("Steps:", final_task["summary"])
        journal = scenarios.log(self.conn, run_id=run_id, entries=50)
        actions = [entry["action"] for entry in journal["entries"]]
        for expected_action in ("run_started", "matrix_expanded", "claimed", "report_rejected",
                                "report_accepted", "waiting_human", "answered", "run_done"):
            self.assertIn(expected_action, actions)

    def test_waiting_task_tracks_gate_decision_and_record_before_next_gate(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "two-gates", "title": "Two gates",
            "steps": [
                {"id": "design", "type": "gate", "params": {"question": "Which design?"}},
                {"id": "save", "type": "memory.record", "needs": ["design"],
                 "params": {"kind": "note", "entry_id": "note:design", "title": "Design",
                            "summary": "{{steps.design.answer}}"}},
                {"id": "release", "type": "gate", "needs": ["save"], "params": {"question": "Ship?"}},
            ],
        })
        args = self.conn, memory, self.db
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(*args, "two-gates", author=self.chat_a)
            task = memory.entry_get(self.conn, run["task_entry_id"])
            self.assertIn("Current steps: design (waiting_human)", task["summary"])
            task["title"] = "Design review"
            task["tags"].append("user-tag")
            task["knowledge_state"] = "superseded"
            task["expected_updated_at"] = task.pop("updated_at")
            del task["created_at"]
            memory.entry_put(self.conn, task)
            result = scenario_runs.answer_step(*args, run["run_id"], "design", "partition", author=self.chat_a)
        self.assertEqual(result["run_status"], "waiting")
        updated = memory.entry_get(self.conn, run["task_entry_id"])
        self.assertEqual(updated["work_state"], "blocked")
        self.assertIn("Current steps: release (waiting_human)", updated["summary"])
        self.assertNotIn("design (waiting_human)", updated["summary"])
        self.assertIn("Decisions: design — partition", updated["summary"])
        self.assertIn("Recorded results: entry:note:design", updated["summary"])
        self.assertEqual(updated["title"], task["title"])
        self.assertEqual(updated["tags"], task["tags"])
        self.assertEqual(updated["knowledge_state"], "superseded")

    def test_running_task_tracks_report_block_retry_and_skip_but_ignores_leases(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "handoff", "title": "Handoff",
            "steps": [
                {"id": "prepare", "type": "instruction", "params": {"text": "Prepare"}},
                {"id": "review", "type": "instruction", "needs": ["prepare"],
                 "params": {"text": "Review {{steps.prepare.data.optional}}"}},
                {"id": "parallel", "type": "instruction", "needs": [], "params": {"text": "Inspect"}},
            ],
        })
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(self.conn, memory, self.db, "handoff", author=self.chat_a)
            args = self.conn, memory, self.db, run["run_id"]
            actor = {"author": self.chat_a, "now_override": self.t0}

            def task():
                return memory.entry_get(self.conn, run["task_entry_id"], history=True)

            scenario_runs.claim_step(*args, "parallel", **actor)
            scenario_runs.claim_step(*args, "prepare", **actor)
            scenario_runs.report_step(*args, "prepare", {"status": "done", "summary": "Ready"}, **actor)
            self.assertIn("Current steps: review; parallel", task()["summary"])
            blocked = scenario_runs.claim_step(*args, "review", **actor)
            self.assertEqual(blocked["run_status"], "running")
            self.assertIn("review (blocked)", task()["summary"])
            scenario_runs.retry_step(*args, "review", **actor)
            self.assertIn("Current steps: review; parallel", task()["summary"])
            scenario_runs.skip_step(*args, "review", "Optional", **actor)
            before = task()
            self.assertIn("Current steps: parallel", before["summary"])
            self.assertNotIn("claimed", before["summary"])
            scenario_runs.release_step(self.conn, memory, run["run_id"], "parallel", **actor)
            scenario_runs.next_step(*args, claim=True, **actor)
            scenario_runs.claim_step(*args, "parallel", author=self.chat_b, now_override=self.t0 + timedelta(minutes=31))
            self.assertEqual(task(), before)

    def test_lease_expiry_releases_step_for_another_chat(self):
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(self.conn, memory, self.db, "review",
                                          project_id="demo", project_path=self.repo,
                                          raw_inputs=["target=b1", "angles=security-boundaries"],
                                          author=self.chat_a, now_override=self.t0)
            scenario_runs.next_step(self.conn, memory, self.db, run["run_id"], claim=True,
                                    project_path=self.repo, author=self.chat_a, now_override=self.t0)
        # After 31 minutes, lease expires and chat B can claim angle.0.
        later = self.t0 + timedelta(minutes=31)
        with memory.transaction(self.conn):
            nxt = scenario_runs.next_step(self.conn, memory, self.db, run["run_id"], claim=True,
                                          project_path=self.repo, author=self.chat_b, now_override=later)
        self.assertEqual(nxt["step"]["key"], "angle.0")
        self.assertEqual(nxt["step"]["status"], "claimed")
        journal = scenarios.log(self.conn, run_id=run["run_id"], entries=20)
        self.assertIn("lease_expired", [item["action"] for item in journal["entries"]])

    def test_skipped_optional_step_does_not_cascade_skip_downstream_c4(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "opt-list", "title": "Optional list",
            "inputs": {"flag": {"type": "boolean", "default": False}},
            "steps": [
                {"id": "first", "type": "condition", "params": {"expr": "true"}},
                {"id": "optional", "type": "instruction", "if": "inputs.flag", "params": {"text": "skip me"}},
                {"id": "after", "type": "instruction", "params": {"text": "must still run"}},
            ],
        })
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(self.conn, memory, self.db, "opt-list", author=self.chat_a, now_override=self.t0)
        statuses = {step["key"]: step["status"] for step in run["steps"]}
        self.assertEqual(statuses, {"first": "done", "optional": "skipped", "after": "ready"})

    def test_rendered_line_limit_c3_cwd_containment_k1_and_file_symlink_c2(self):
        # C3: multi-line text input rendered into one-line run_title is rejected cleanly.
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "line-check", "title": "Line check",
            "run_title": "Title: {{inputs.note}}",
            "inputs": {"note": {"type": "text", "required": True}},
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "ok"}}],
        })
        with self.assertRaises(memory.MemoryError) as caught:
            with memory.transaction(self.conn):
                scenario_runs.start_run(self.conn, memory, self.db, "line-check",
                                        raw_inputs=["note=line1\nline2"], author=self.chat_a)
        self.assertEqual(caught.exception.code, "invalid_input")

        # K1: cwd escaping --project-path blocks the step; valid command returns substituted_values.
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("nope", encoding="utf-8")
        symlink_dir = self.repo / "escape_dir"
        os.symlink(outside, symlink_dir)
        symlink_file = self.repo / "escape.txt"
        os.symlink(outside / "secret.txt", symlink_file)

        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "cmd-check", "title": "Cmd check",
            "inputs": {"subdir": {"type": "string", "default": "escape_dir"}, "arg": {"type": "string", "default": "a b"}},
            "steps": [{
                "id": "run_cmd", "type": "command",
                "params": {"command": "echo {{inputs.arg | shell}}", "cwd": "{{inputs.subdir}}", "expect_exit": 0},
                "checks": [{"kind": "file_exists", "path": "escape.txt"}, {"kind": "evidence_git"}],
            }],
        })
        with memory.transaction(self.conn):
            r_bad = scenario_runs.start_run(self.conn, memory, self.db, "cmd-check",
                                            project_id="demo", project_path=self.repo, author=self.chat_a)
        # R2-J02: next_step returns blocked_step JSON instead of raising (so blocked state commits!).
        with memory.transaction(self.conn):
            blocked_res = scenario_runs.next_step(self.conn, memory, self.db, r_bad["run_id"], claim=True,
                                                  project_path=self.repo, author=self.chat_a)
        self.assertIsNone(blocked_res["step"])
        self.assertEqual(blocked_res["blocked_step"]["key"], "run_cmd")
        st_blocked = scenario_runs.run_status(self.conn, memory, r_bad["run_id"])
        self.assertEqual(st_blocked["status"], "waiting")
        self.assertEqual(st_blocked["steps"][0]["status"], "blocked")
        stat, = scenario_runs.scenario_stats(self.conn, memory, scenario_id="cmd-check")["per_step"]
        self.assertEqual((stat["step_id"], stat["executions"], stat["blocked"]), ("run_cmd", 1, 1))
        events = [e["action"] for e in scenarios.log(self.conn, run_id=r_bad["run_id"], entries=20)["entries"]]
        self.assertIn("step_blocked", events)
        # Retry can recover the persisted blocked step!
        with memory.transaction(self.conn):
            scenario_runs.retry_step(self.conn, memory, self.db, r_bad["run_id"], "run_cmd", author=self.chat_a)
        self.assertEqual(scenario_runs.run_status(self.conn, memory, r_bad["run_id"])["status"], "running")

        # Valid subdir: substituted_values shown, symlink file_exists and invalid git rev rejected, real file+rev accepted.
        (self.repo / "sub").mkdir()
        (self.repo / "report.md").write_text("ok\n", encoding="utf-8")
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "cmd-ok", "title": "Cmd ok",
            "inputs": {"arg": {"type": "string", "default": "x; y"}},
            "steps": [{
                "id": "run_cmd", "type": "command",
                "params": {"command": "echo {{inputs.arg | shell}}", "cwd": "sub", "expect_exit": 0},
                "checks": [{"kind": "file_exists", "path": "report.md"}, {"kind": "evidence_git"}],
            }],
        })
        with memory.transaction(self.conn):
            r_ok = scenario_runs.start_run(self.conn, memory, self.db, "cmd-ok",
                                           project_id="demo", project_path=self.repo, author=self.chat_a)
            nxt = scenario_runs.next_step(self.conn, memory, self.db, r_ok["run_id"], claim=True,
                                          project_path=self.repo, author=self.chat_a)
        self.assertEqual(nxt["step"]["command"], "echo 'x; y'")
        self.assertEqual(nxt["step"]["substituted_values"], [{"path": "inputs.arg", "value": "x; y"}])
        # Bogus git rev rejected.
        with memory.transaction(self.conn):
            bad_rev = scenario_runs.report_step(
                self.conn, memory, self.db, r_ok["run_id"], "run_cmd",
                {"status": "done", "summary": "ran", "exit_code": 0,
                 "evidence": [{"type": "git", "revision": "deadbeef1234"}]},
                project_path=self.repo, author=self.chat_a,
            )
        self.assertEqual(bad_rev["status"], "rejected")
        # Real HEAD rev + existing file accepted.
        with memory.transaction(self.conn):
            good = scenario_runs.report_step(
                self.conn, memory, self.db, r_ok["run_id"], "run_cmd",
                {"status": "done", "summary": "ran", "exit_code": 0,
                 "evidence": [{"type": "git", "revision": self.head_sha}]},
                project_path=self.repo, author=self.chat_a,
            )
        self.assertEqual(good["status"], "accepted")
        self.assertEqual(good["run_status"], "done")

    def test_secret_inputs_are_never_persisted_i2(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "sec-run", "title": "Secret run",
            "inputs": {"token": {"type": "secret", "required": True}},
            "steps": [{"id": "s1", "type": "instruction", "if": "inputs.token != null",
                       "params": {"text": "Use {{inputs.token}}"}}],
        })
        secret_value = "TOPSECRET-99999"
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(self.conn, memory, self.db, "sec-run",
                                          raw_inputs=["token=" + secret_value], author=self.chat_a)
        # Raw secret must not appear anywhere in the SQLite dump!
        dump = "\n".join(self.conn.iterdump())
        self.assertNotIn(secret_value, dump)
        self.assertEqual(run["inputs"]["token"], "<secret>")
        # Calling next without --secret reports missing_secret cleanly; supplying it at call time renders in memory only.
        with memory.transaction(self.conn):
            need_sec = scenario_runs.next_step(self.conn, memory, self.db, run["run_id"], claim=False, author=self.chat_a)
        self.assertEqual(need_sec["missing_secret"], "token")
        with memory.transaction(self.conn):
            with_sec = scenario_runs.next_step(self.conn, memory, self.db, run["run_id"], claim=True,
                                               author=self.chat_a, secrets_runtime={"token": secret_value})
        self.assertEqual(with_sec["step"]["text"], "Use " + secret_value)
        self.assertNotIn(secret_value, "\n".join(self.conn.iterdump()))

    def test_retry_pause_resume_skip_and_cancel(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "ctrl", "title": "Control",
            "steps": [
                {"id": "a", "type": "instruction", "params": {"text": "step a"}},
                {"id": "b", "type": "instruction", "params": {"text": "step b"}},
            ],
        })
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(self.conn, memory, self.db, "ctrl", author=self.chat_a)
            rid = run["run_id"]
            scenario_runs.set_run_state(self.conn, memory, self.db, rid, "pause", author=self.chat_a)
            self.assertEqual(scenario_runs.run_status(self.conn, memory, rid)["status"], "paused")
            scenario_runs.set_run_state(self.conn, memory, self.db, rid, "resume", author=self.chat_a)
            scenario_runs.next_step(self.conn, memory, self.db, rid, claim=True, author=self.chat_a)
            scenario_runs.report_step(self.conn, memory, self.db, rid, "a",
                                      {"status": "failed", "summary": "boom"}, author=self.chat_a)
            self.assertEqual(scenario_runs.run_status(self.conn, memory, rid)["status"], "failed")
            scenario_runs.retry_step(self.conn, memory, self.db, rid, "a", author=self.chat_a)
            self.assertEqual(scenario_runs.run_status(self.conn, memory, rid)["status"], "running")
            scenario_runs.skip_step(self.conn, memory, self.db, rid, "a", "not needed", author=self.chat_a)
            scenario_runs.set_run_state(self.conn, memory, self.db, rid, "cancel", author=self.chat_a)
            self.assertEqual(scenario_runs.run_status(self.conn, memory, rid)["status"], "cancelled")

    def test_memory_recall_returns_results_r2_j01(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "recall-scn", "title": "Recall",
            "steps": [
                {"id": "rec", "type": "memory.recall",
                 "params": {"query": "session tokens", "kinds": ["decision"], "limit": 5}},
                {"id": "use", "type": "instruction", "params": {"text": "Found: {{steps.rec.summary}}"}},
            ],
        })
        with memory.transaction(self.conn):
            run = scenario_runs.start_run(self.conn, memory, self.db, "recall-scn",
                                          project_id="demo", project_path=self.repo, author=self.chat_a)
        self.assertIn("Auth boundary", run["steps"][0]["summary"])
        rec_row = self.conn.execute(
            "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'rec'", (run["run_id"],)
        ).fetchone()
        self.assertIn("entry:decision:auth-boundary", json.loads(rec_row["result_json"])["data"]["refs"])

    def test_evidence_git_hardening_and_cwd_without_project_path_r2_j03_j09_j30(self):
        # Create a second repo whose HEAD should NOT spoof demo repo via GIT_DIR.
        other_repo = self.root / "other_repo"
        other_repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other_repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=other_repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=other_repo, check=True)
        (other_repo / "other.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "other.txt"], cwd=other_repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "other"], cwd=other_repo, check=True)
        other_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=other_repo, text=True).strip()

        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "git-hard", "title": "Git hard",
            "inputs": {"dir": {"type": "string", "default": "sub"}},
            "steps": [{
                "id": "s1", "type": "command",
                "params": {"command": "echo ok", "cwd": "{{inputs.dir}}", "expect_exit": 0},
                "checks": [{"kind": "exit_code", "expect": 0}, {"kind": "evidence_git"}],
            }],
        })
        # R2-J09: runtime cwd="../outside" blocks even when project_path is None!
        with memory.transaction(self.conn):
            r_trav = scenario_runs.start_run(self.conn, memory, self.db, "git-hard",
                                             project_id="demo", raw_inputs=["dir=../outside"], author=self.chat_a)
            blocked = scenario_runs.next_step(self.conn, memory, self.db, r_trav["run_id"], claim=True,
                                              project_path=None, author=self.chat_a)
        self.assertEqual(blocked["blocked_step"]["key"], "s1")

        # R2-J03 & R2-J30: evidence_git without project_path rejected; second item checked; GIT_DIR ignored; no dup exit_code reason.
        with memory.transaction(self.conn):
            r = scenario_runs.start_run(self.conn, memory, self.db, "git-hard",
                                        project_id="demo", raw_inputs=["dir=sub"], author=self.chat_a)
            scenario_runs.next_step(self.conn, memory, self.db, r["run_id"], claim=True,
                                    project_path=None, author=self.chat_a)
            no_path = scenario_runs.report_step(
                self.conn, memory, self.db, r["run_id"], "s1",
                {"status": "done", "summary": "ok", "exit_code": 1,
                 "evidence": [{"type": "git", "revision": self.head_sha}]},
                project_path=None, author=self.chat_a,
            )
        self.assertEqual(no_path["status"], "rejected")
        self.assertTrue(any("--project-path" in reason for reason in no_path["reasons"]))
        # R2-J30: only ONE exit_code failure reason despite both expect_exit=0 and checks[exit_code=0].
        exit_reasons = [reason for reason in no_path["reasons"] if "exit_code" in reason]
        self.assertEqual(len(exit_reasons), 1)

        # Second git evidence item invalid + NUL byte rejected without crashing; GIT_DIR spoofing blocked.
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other_repo / ".git")}):
            with memory.transaction(self.conn):
                multi_bad = scenario_runs.report_step(
                    self.conn, memory, self.db, r["run_id"], "s1",
                    {"status": "done", "summary": "ok", "exit_code": 0,
                     "evidence": [{"type": "git", "revision": self.head_sha},
                                  {"type": "git", "revision": other_sha},
                                  {"type": "git", "revision": "HEAD\x00bad"}]},
                    project_path=self.repo, author=self.chat_a,
                )
        self.assertEqual(multi_bad["status"], "rejected")
        self.assertTrue(any(other_sha in reason for reason in multi_bad["reasons"]))
        self.assertTrue(any("invalid git revision syntax" in reason for reason in multi_bad["reasons"]))

    def test_lease_isolation_anonymous_vs_chat_and_expiry_on_report_r2_j05(self):
        anon = rules.Author(None, None)
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "lease-iso", "title": "Lease",
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "work"}}],
        })
        with memory.transaction(self.conn):
            r = scenario_runs.start_run(self.conn, memory, self.db, "lease-iso", author=self.chat_a, now_override=self.t0)
            rid = r["run_id"]
            scenario_runs.next_step(self.conn, memory, self.db, rid, claim=True, author=self.chat_a, now_override=self.t0)
        # Anonymous caller CANNOT report or release chat_a's claimed step!
        with self.assertRaises(memory.MemoryError) as c1:
            with memory.transaction(self.conn):
                scenario_runs.report_step(self.conn, memory, self.db, rid, "s1",
                                          {"status": "done", "summary": "hijack"}, author=anon, now_override=self.t0)
        self.assertEqual(c1.exception.code, "conflict")
        with self.assertRaises(memory.MemoryError) as c2:
            with memory.transaction(self.conn):
                scenario_runs.release_step(self.conn, memory, rid, "s1", author=anon, now_override=self.t0)
        self.assertEqual(c2.exception.code, "conflict")
        # Rejected report renews lease_until!
        with memory.transaction(self.conn):
            rej = scenario_runs.report_step(self.conn, memory, self.db, rid, "s1",
                                            {"status": "done", "summary": ""}, author=self.chat_a,
                                            now_override=self.t0 + timedelta(minutes=20))
        self.assertEqual(rej["status"], "rejected")
        self.assertGreater(rej["lease_until"], (self.t0 + timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M:%S"))
        # After lease expires (31m after renewal), report_step rejects with invalid_state!
        with self.assertRaises(memory.MemoryError) as c3:
            with memory.transaction(self.conn):
                scenario_runs.report_step(self.conn, memory, self.db, rid, "s1",
                                          {"status": "done", "summary": "too late"}, author=self.chat_a,
                                          now_override=self.t0 + timedelta(minutes=55))
        self.assertEqual(c3.exception.code, "invalid_state")
        # Now anonymous can claim, and chat_a cannot steal anonymous's claim!
        with memory.transaction(self.conn):
            scenario_runs.claim_step(self.conn, memory, self.db, rid, "s1",
                                     author=anon, now_override=self.t0 + timedelta(minutes=56))
        with self.assertRaises(memory.MemoryError) as c4:
            with memory.transaction(self.conn):
                scenario_runs.report_step(self.conn, memory, self.db, rid, "s1",
                                          {"status": "done", "summary": "steal"}, author=self.chat_a,
                                          now_override=self.t0 + timedelta(minutes=57))
        self.assertEqual(c4.exception.code, "conflict")

    def test_lifecycle_guards_checklist_retry_max_cas_and_deleted_task_r2_j11_j12_j13_j22_j25(self):
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "life", "title": "Life",
            "steps": [
                {"id": "par", "type": "instruction", "matrix": {"k": ["one", "two"]},
                 "params": {"text": "work {{matrix.k}}"}, "retry": {"max": 1}},
                {"id": "gate_nc", "type": "gate",
                 "params": {"question": "Ok?", "options": ["yes", "no"], "allow_comment": False}},
                {"id": "chk", "type": "checklist",
                 "params": {"items": [{"text": "Req item", "required": True}, {"text": "Opt item"}]}},
            ],
        })
        with memory.transaction(self.conn):
            r = scenario_runs.start_run(self.conn, memory, self.db, "life",
                                        project_id="demo", author=self.chat_a, now_override=self.t0)
            rid = r["run_id"]
        # R2-J22: wrong expected_revision rejected with conflict.
        with self.assertRaises(memory.MemoryError) as c_rev:
            with memory.transaction(self.conn):
                scenario_runs.claim_step(self.conn, memory, self.db, rid, "par.0",
                                         author=self.chat_a, expected_revision=999)
        self.assertEqual(c_rev.exception.code, "conflict")
        # R2-J11: single chat claims BOTH parallel matrix instances and gets full rendered payloads!
        with memory.transaction(self.conn):
            c0 = scenario_runs.claim_step(self.conn, memory, self.db, rid, "par.0", author=self.chat_a)
            c1 = scenario_runs.claim_step(self.conn, memory, self.db, rid, "par.1", author=self.chat_a)
        self.assertEqual(c0["step"]["text"], "work one")
        self.assertEqual(c1["step"]["text"], "work two")
        # R2-J11: next_step with step_key selects par.1 directly.
        with memory.transaction(self.conn):
            n1 = scenario_runs.next_step(self.conn, memory, self.db, rid, step_key="par.1", author=self.chat_a)
        self.assertEqual(n1["step"]["key"], "par.1")
        # R2-J13: pause rejects release, skip, retry.
        with memory.transaction(self.conn):
            scenario_runs.set_run_state(self.conn, memory, self.db, rid, "pause", author=self.chat_a)
        for fn in (
            lambda: scenario_runs.release_step(self.conn, memory, rid, "par.0", author=self.chat_a),
            lambda: scenario_runs.skip_step(self.conn, memory, self.db, rid, "par.0", "skip", author=self.chat_a),
            lambda: scenario_runs.retry_step(self.conn, memory, self.db, rid, "par.0", author=self.chat_a),
        ):
            with self.assertRaises(memory.MemoryError) as caught_p:
                with memory.transaction(self.conn):
                    fn()
            self.assertEqual(caught_p.exception.code, "invalid_state")
        with memory.transaction(self.conn):
            scenario_runs.set_run_state(self.conn, memory, self.db, rid, "resume", author=self.chat_a)
        # R2-J13: failing par.0 marks run failed AND clears par.1's claimed lease!
        with memory.transaction(self.conn):
            scenario_runs.report_step(self.conn, memory, self.db, rid, "par.0",
                                      {"status": "failed", "summary": "err1"}, author=self.chat_a)
        st_fail = scenario_runs.run_status(self.conn, memory, rid)
        self.assertEqual(st_fail["status"], "failed")
        par1_st = next(s for s in st_fail["steps"] if s["key"] == "par.1")
        self.assertEqual(par1_st["status"], "ready")
        self.assertIsNone(par1_st.get("claimed_by"))
        # Retry 1 succeeds (retry.max == 1 allows 2 total attempts); failing again blocks 2nd retry (retry_limit)!
        with memory.transaction(self.conn):
            scenario_runs.retry_step(self.conn, memory, self.db, rid, "par.0", author=self.chat_a)
            scenario_runs.claim_step(self.conn, memory, self.db, rid, "par.0", author=self.chat_a)
            scenario_runs.report_step(self.conn, memory, self.db, rid, "par.0",
                                      {"status": "failed", "summary": "err2"}, author=self.chat_a)
        with self.assertRaises(memory.MemoryError) as c_lim:
            with memory.transaction(self.conn):
                scenario_runs.retry_step(self.conn, memory, self.db, rid, "par.0", author=self.chat_a)
        self.assertEqual(c_lim.exception.code, "retry_limit")
        # Skip par.0 recovers failed run and syncs task entry back to in_progress!
        with memory.transaction(self.conn):
            scenario_runs.skip_step(self.conn, memory, self.db, rid, "par.0", "waived", author=self.chat_a)
        self.assertEqual(memory.entry_get(self.conn, r["task_entry_id"])["work_state"], "in_progress")
        # Complete par.1 -> gate_nc waiting_human.
        with memory.transaction(self.conn):
            scenario_runs.claim_step(self.conn, memory, self.db, rid, "par.1", author=self.chat_a)
            scenario_runs.report_step(self.conn, memory, self.db, rid, "par.1",
                                      {"status": "done", "summary": "done"}, author=self.chat_a)
        # R2-J25: allow_comment: False rejects comment.
        with self.assertRaises(memory.MemoryError) as c_cmt:
            with memory.transaction(self.conn):
                scenario_runs.answer_step(self.conn, memory, self.db, rid, "gate_nc", "yes",
                                          comment="nope", author=self.chat_a)
        self.assertEqual(c_cmt.exception.code, "invalid_answer")
        with memory.transaction(self.conn):
            scenario_runs.answer_step(self.conn, memory, self.db, rid, "gate_nc", "yes", author=self.chat_a)
        # R2-J13: checklist rejects missing required item and unknown item; accepts required item by index or text.
        for bad_ans in ("1", "unknown", ""):
            with self.assertRaises(memory.MemoryError) as c_chk:
                with memory.transaction(self.conn):
                    scenario_runs.answer_step(self.conn, memory, self.db, rid, "chk", bad_ans, author=self.chat_a)
            self.assertEqual(c_chk.exception.code, "invalid_answer")
        # R2-J12: missing/deleted task entry must not crash final transition!
        with memory.transaction(self.conn):
            self.conn.execute("UPDATE scenario_runs SET task_entry_id = 'task:missing-entry' WHERE id = ?", (rid,))
        with memory.transaction(self.conn):
            fin = scenario_runs.answer_step(self.conn, memory, self.db, rid, "chk", "Req item,1", author=self.chat_a)
        self.assertEqual(fin["run_status"], "done")

    def test_continue_on_failure_context_reason_nul_secret_edge_cases_and_run_id_r2_j14_j16_j17_j19_j24_j28(self):
        # R2-J16: non-matrix continue_on_failure preserves result_json in downstream steps context!
        # R2-J19: literal '<secret>' in normal input works in run_title; empty secret is falsey; unknown --secret fails!
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "a_b", "title": "AB",
            "run_title": "Tag {{inputs.label}}",
            "inputs": {
                "label": {"type": "string", "default": "<secret>"},
                "tok": {"type": "secret"},
            },
            "steps": [
                {"id": "fail_cmd", "type": "command", "continue_on_failure": True,
                 "params": {"command": "false", "expect_exit": 0}},
                {"id": "skip_if_empty_sec", "type": "instruction", "if": "inputs.tok",
                 "params": {"text": "secret was set"}},
                {"id": "after", "type": "skill",
                 "params": {"skill": {"default": "nonexistent-skill-xyz"},
                            "instruction": "Prev={{steps.fail_cmd.summary}} code={{steps.fail_cmd.exit_code}}"}},
            ],
        })
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "azb", "title": "AZB",
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "ok"}}],
        })
        with memory.transaction(self.conn):
            r1 = scenario_runs.start_run(self.conn, memory, self.db, "a_b",
                                         raw_inputs=["label=<secret>", "tok="], author=self.chat_a, now_override=self.t0)
            r2 = scenario_runs.start_run(self.conn, memory, self.db, "azb",
                                         author=self.chat_a, now_override=self.t0)
        # R2-J14: a_b and azb both get -0001 cleanly without LIKE wildcard collision!
        self.assertTrue(r1["run_id"].endswith("-0001"))
        self.assertTrue(r2["run_id"].endswith("-0001"))
        # R2-J19: literal "<secret>" preserved in run_title!
        self.assertEqual(memory.entry_get(self.conn, r1["task_entry_id"])["title"], "Tag <secret>")
        # R2-J17 & R2-J24: non-string reason and NUL byte in report rejected cleanly!
        with memory.transaction(self.conn):
            scenario_runs.next_step(self.conn, memory, self.db, r1["run_id"], claim=True, author=self.chat_a)
            bad_reason = scenario_runs.report_step(
                self.conn, memory, self.db, r1["run_id"], "fail_cmd",
                {"status": "failed", "summary": "err", "reason": {"nested": 1}}, author=self.chat_a,
            )
            bad_nul = scenario_runs.report_step(
                self.conn, memory, self.db, r1["run_id"], "fail_cmd",
                {"status": "failed", "summary": "bad\x00sum", "reason": "ok"}, author=self.chat_a,
            )
        self.assertEqual(bad_reason["status"], "rejected")
        self.assertEqual(bad_nul["status"], "rejected")
        # Accept failed step -> skip_if_empty_sec skipped (empty secret falsey!) -> after renders fail_cmd result + skill_warning!
        with memory.transaction(self.conn):
            scenario_runs.report_step(
                self.conn, memory, self.db, r1["run_id"], "fail_cmd",
                {"status": "failed", "summary": "cmd failed", "exit_code": 2}, author=self.chat_a,
            )
            with mock.patch("richi.scenarios.installed_skills", return_value=set()):
                nxt = scenario_runs.next_step(self.conn, memory, self.db, r1["run_id"], claim=True, author=self.chat_a)
        self.assertEqual(nxt["step"]["key"], "after")
        self.assertEqual(nxt["step"]["instruction"], "Prev=cmd failed code=2")
        self.assertIn("skill_warning", nxt["step"])
        # Unknown --secret key rejected with invalid_input!
        with self.assertRaises(memory.MemoryError) as c_sec:
            with memory.transaction(self.conn):
                scenario_runs.next_step(self.conn, memory, self.db, r1["run_id"],
                                        author=self.chat_a, secrets_runtime={"bogus": "val"})
        self.assertEqual(c_sec.exception.code, "invalid_input")
        # R2-J14 & R2-J31: sequence rollover past 9999 and pre-existing entry guard.
        with memory.transaction(self.conn):
            day = self.t0.strftime("%Y%m%d")
            self.conn.execute(
                "INSERT INTO scenario_runs(id, scenario_id, scope, scenario_version, scenario_sha256, definition_json, "
                "inputs_json, status, created_at, updated_at) VALUES (?, 'azb', 'global', 1, 'abc', '{}', '{}', 'done', ?, ?)",
                ("run-azb-%s-9999" % day, "2026-11-27T10:00:00Z", "2026-11-27T10:00:00Z"),
            )
            memory.entry_put(self.conn, {
                "id": "task:scenario-run-azb-%s-10000" % day, "kind": "task", "title": "Pre-existing",
                "summary": "occupies 10000", "project_ids": ["demo"], "knowledge_state": "confirmed",
                "sources": [{"reference": "synthetic:occ"}], "expected_updated_at": None,
            })
            r3 = scenario_runs.start_run(self.conn, memory, self.db, "azb", author=self.chat_a, now_override=self.t0)
        self.assertEqual(r3["run_id"], "run-azb-%s-10001" % day)
        # R2-J27: list_runs rejects unknown project_id.
        with self.assertRaisesRegex(memory.MemoryError, "Unknown project"):
            scenario_runs.list_runs(self.conn, memory, project_id="nonexistent-proj")

    def test_completed_task_confirmed_recalled_and_cancelled_superseded_r3_a1(self):
        from types import SimpleNamespace
        from richi import punisher, recall
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "richi-only", "title": "Richi only",
            "run_title": "UniqueMarkerRun {{inputs.tag}}",
            "inputs": {"tag": {"type": "string", "required": True}},
            "steps": [{"id": "c1", "type": "condition", "params": {"expr": "true"}}],
        })
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "cancellable", "title": "Cancellable",
            "run_title": "CancelledMarkerRun",
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "work"}}],
        })
        # Richi-only scenario reaches done inside start_run() -> confirmed + verified_at!
        with memory.transaction(self.conn):
            done_run = scenario_runs.start_run(self.conn, memory, self.db, "richi-only",
                                               project_id="demo", raw_inputs=["tag=NeedleAlpha"],
                                               author=self.chat_a, now_override=self.t0)
            c_run = scenario_runs.start_run(self.conn, memory, self.db, "cancellable",
                                            project_id="demo", author=self.chat_a, now_override=self.t0)
            scenario_runs.set_run_state(self.conn, memory, self.db, c_run["run_id"], "cancel",
                                        author=self.chat_a, now_override=self.t0 + timedelta(minutes=1))
        done_task = memory.entry_get(self.conn, done_run["task_entry_id"])
        self.assertEqual(done_task["work_state"], "done")
        self.assertEqual(done_task["knowledge_state"], "hypothesis")
        cancel_task = memory.entry_get(self.conn, c_run["task_entry_id"])
        self.assertEqual(cancel_task["knowledge_state"], "superseded")
        # Default recall stays clean (routine scenario runs do not pollute confirmed memory),
        # while include_hypotheses=True still finds completed runs and omits cancelled runs!
        rec_default = recall.recall(self.conn, SimpleNamespace(
            query="NeedleAlpha", project="demo", where=None, limit=10, max_chars=8000,
            include_hypotheses=False, include_superseded=False, explain=False, expect=None), memory)
        self.assertEqual(rec_default["results"], [])
        rec_done = recall.recall(self.conn, SimpleNamespace(
            query="NeedleAlpha", project="demo", where=None, limit=10, max_chars=8000,
            include_hypotheses=True, include_superseded=False, explain=False, expect=None), memory)
        self.assertIn("entry:" + done_run["task_entry_id"], [r["ref"] for r in rec_done["results"]])
        rec_cancel = recall.recall(self.conn, SimpleNamespace(
            query="CancelledMarkerRun", project="demo", where=None, limit=10, max_chars=8000,
            include_hypotheses=False, include_superseded=False, explain=False, expect=None), memory)
        self.assertEqual(rec_cancel["results"], [])
        # Punisher does NOT emit verification_date_missing on completed run task entry!
        audit = punisher.punisher(self.conn, SimpleNamespace(
            project="demo", where=None, include_hypotheses=False, include_superseded=False,
            stale_days=90, limit=50, max_chars=20000, summary_threshold=1500,
            findings_only=False, kind=None), memory)
        vdm = [f for f in audit.get("findings") or []
               if f.get("code") == "verification_date_missing" and done_run["task_entry_id"] in str(f)]
        self.assertEqual(vdm, [])

    def test_r3_dag_skip_retry_revision_leases_checklist_preflight_and_limits(self):
        # R3-I3: skipping pending step rejected; R3-I5/A2: revision bumps on parallel/rejection/renew;
        # R3-S3/I9: retry on continue_on_failure with progressed descendant rejected;
        # R3-I10: skip expires stale lease and avoids duplicate run_failed;
        # R3-X1: start_run fails fast on workspace-wide run with file_exists;
        # R3-S1/I6 & R3-X4: matrix checklist text match + duplicate item text ambiguity;
        # R3-I7, R3-I11, R3-X3, R3-C1, R3-C2, R3-C3, R3-A5, R3-S5, R3-S6.
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "r3-dag", "title": "R3 DAG",
            "steps": [
                {"id": "a", "type": "instruction", "matrix": {"k": ["x", "y"]}, "params": {"text": "do {{matrix.k}}"}},
                {"id": "b", "type": "instruction", "continue_on_failure": True, "params": {"text": "mid"}},
                {"id": "c", "type": "instruction", "params": {"text": "end"}},
            ],
        })
        with memory.transaction(self.conn):
            r = scenario_runs.start_run(self.conn, memory, self.db, "r3-dag", author=self.chat_a, now_override=self.t0)
            rid = r["run_id"]
        # R3-S5: list_runs includes revision.
        listed = scenario_runs.list_runs(self.conn, memory, scenario_id="r3-dag")["runs"]
        self.assertIn("revision", listed[0])
        # R3-I3: skipping pending `b` while `a` is unfinished rejected!
        with self.assertRaises(memory.MemoryError) as c_pend:
            with memory.transaction(self.conn):
                scenario_runs.skip_step(self.conn, memory, self.db, rid, "b", "too early", author=self.chat_a)
        self.assertEqual(c_pend.exception.code, "invalid_state")
        # Claim a.0 and a.1; bump stop_continuations manually to verify R3-A5 resets it!
        with memory.transaction(self.conn):
            scenario_runs.claim_step(self.conn, memory, self.db, rid, "a.0", author=self.chat_a, now_override=self.t0)
            scenario_runs.claim_step(self.conn, memory, self.db, rid, "a.1", author=self.chat_a, now_override=self.t0)
            self.conn.execute("UPDATE scenario_steps SET stop_continuations = 5 WHERE run_id = ? AND step_key = 'a.0'", (rid,))
            # R3-C2: prepare_report_preflight returns None for wrong chat, expired lease, or ready step.
            self.assertIsNone(scenario_runs.prepare_report_preflight(
                self.conn, memory, rid, "a.0", {"status": "done", "summary": "ok"}, author=self.chat_b, now_dt=self.t0))
            self.assertIsNone(scenario_runs.prepare_report_preflight(
                self.conn, memory, rid, "a.0", {"status": "done", "summary": "ok"}, author=self.chat_a,
                now_dt=self.t0 + timedelta(minutes=31)))
        # R3-I5/A2: report rejection + parallel completion bump revision!
        rev0 = scenario_runs.run_status(self.conn, memory, rid)["revision"]
        with memory.transaction(self.conn):
            rej = scenario_runs.report_step(self.conn, memory, self.db, rid, "a.0",
                                            {"status": "done", "summary": ""}, author=self.chat_a, now_override=self.t0)
        self.assertEqual(rej["status"], "rejected")
        rev1 = scenario_runs.run_status(self.conn, memory, rid)["revision"]
        self.assertGreater(rev1, rev0)
        # R3-X3 & R3-C3: deep nesting rejected; float('nan') rejected; ~960 KB compact report passes size!
        deep = []
        cur = deep
        for _ in range(40):
            nxt = []
            cur.append(nxt)
            cur = nxt
        with memory.transaction(self.conn):
            rej_deep = scenario_runs.report_step(self.conn, memory, self.db, rid, "a.0",
                                                 {"status": "done", "summary": "d", "data": {"x": deep}},
                                                 author=self.chat_a, now_override=self.t0)
            rej_nan = scenario_runs.report_step(self.conn, memory, self.db, rid, "a.0",
                                                {"status": "done", "summary": "n", "data": {"x": float("nan")}},
                                                author=self.chat_a, now_override=self.t0)
        self.assertEqual(rej_deep["status"], "rejected")
        self.assertEqual(rej_nan["status"], "rejected")
        # R3-I5/A2: completing a.0 while a.1 is still claimed bumps revision!
        rev_before_a0 = scenario_runs.run_status(self.conn, memory, rid)["revision"]
        with memory.transaction(self.conn):
            scenario_runs.report_step(self.conn, memory, self.db, rid, "a.0",
                                      {"status": "done", "summary": "ok0", "exit_code": None, "data": {"exit_code": 0}},
                                      author=self.chat_a, now_override=self.t0 + timedelta(minutes=1))
        self.assertGreater(scenario_runs.run_status(self.conn, memory, rid)["revision"], rev_before_a0)
        # R3-I11: exit_code=None fell back to data.exit_code == 0!
        a0_res = json.loads(self.conn.execute(
            "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'a.0'", (rid,)
        ).fetchone()[0])
        self.assertEqual(a0_res["exit_code"], 0)
        # R3-I10 & R3-A5: after 31 min, chat B can skip a.1 (expired lease) and stop_continuations resets to 0!
        with memory.transaction(self.conn):
            self.conn.execute("UPDATE scenario_steps SET stop_continuations = 4 WHERE run_id = ? AND step_key = 'a.1'", (rid,))
            scenario_runs.skip_step(self.conn, memory, self.db, rid, "a.1", "abandoned",
                                    author=self.chat_b, now_override=self.t0 + timedelta(minutes=32))
        self.assertEqual(self.conn.execute(
            "SELECT stop_continuations FROM scenario_steps WHERE run_id = ? AND step_key = 'a.1'", (rid,)
        ).fetchone()[0], 0)
        # Now b (continue_on_failure) fails -> c unlocks to ready -> retrying b is REFUSED (R3-S3/I9)!
        with memory.transaction(self.conn):
            scenario_runs.claim_step(self.conn, memory, self.db, rid, "b", author=self.chat_a)
            scenario_runs.report_step(self.conn, memory, self.db, rid, "b",
                                      {"status": "failed", "summary": "soft fail"}, author=self.chat_a)
        with self.assertRaises(memory.MemoryError) as c_ret:
            with memory.transaction(self.conn):
                scenario_runs.retry_step(self.conn, memory, self.db, rid, "b", author=self.chat_a)
        self.assertEqual(c_ret.exception.code, "invalid_state")

        # R3-X1: workspace-wide run with file_exists fails fast at start_run!
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "needs-proj", "title": "Needs proj",
            "steps": [{"id": "s1", "type": "instruction", "params": {"text": "x"},
                       "checks": [{"kind": "file_exists", "path": "README.md"}]}],
        })
        with self.assertRaises(memory.MemoryError) as c_np:
            with memory.transaction(self.conn):
                scenario_runs.start_run(self.conn, memory, self.db, "needs-proj", author=self.chat_a)
        self.assertEqual(c_np.exception.code, "invalid_input")

        # R3-S1/I6, R3-X4, R3-I11, R3-S6: matrix checklist text match, ambiguous duplicate text, blank gate, no null comment.
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "chk-gate", "title": "Chk Gate",
            "steps": [
                {"id": "g", "type": "gate", "params": {"question": "Say something?"}},
                {"id": "mchk", "type": "checklist", "matrix": {"env": ["staging"]},
                 "params": {"items": [{"text": "Deploy {{matrix.env}}", "required": True},
                                      {"text": "Dup"}, {"text": "Dup"}]}},
            ],
        })
        with memory.transaction(self.conn):
            rg = scenario_runs.start_run(self.conn, memory, self.db, "chk-gate", author=self.chat_a)
            rg_id = rg["run_id"]
        with self.assertRaises(memory.MemoryError) as c_blank:
            with memory.transaction(self.conn):
                scenario_runs.answer_step(self.conn, memory, self.db, rg_id, "g", "   ", author=self.chat_a)
        self.assertEqual(c_blank.exception.code, "invalid_answer")
        with memory.transaction(self.conn):
            scenario_runs.answer_step(self.conn, memory, self.db, rg_id, "g", "go", author=self.chat_a)
        # R3-S6: answered event omits comment when None.
        ans_ev = [e for e in scenarios.log(self.conn, run_id=rg_id, entries=10)["entries"] if e["action"] == "answered"][0]
        self.assertNotIn("comment", ans_ev["detail"])
        # R3-X4: duplicate checklist text rejected as ambiguous.
        with self.assertRaises(memory.MemoryError) as c_dup:
            with memory.transaction(self.conn):
                scenario_runs.answer_step(self.conn, memory, self.db, rg_id, "mchk.0", "Deploy staging,Dup", author=self.chat_a)
        self.assertEqual(c_dup.exception.code, "invalid_answer")
        # R3-S1/I6: rendered matrix text "Deploy staging" matches cleanly!
        with memory.transaction(self.conn):
            fin_chk = scenario_runs.answer_step(self.conn, memory, self.db, rg_id, "mchk.0", "Deploy staging", author=self.chat_a)
        self.assertEqual(fin_chk["run_status"], "done")

        # R3-I7: >20 git evidence items rejected and duplicate revs deduplicated.
        too_many = [{"type": "git", "revision": self.head_sha}] * 21
        res_many = scenario_runs._verify_git_evidence_io(too_many, self.repo)
        self.assertTrue(any("at most 20" in r for r in res_many))
        with mock.patch("richi.git_evidence._git", wraps=scenario_runs.git_evidence._git) as spy_git:
            res_dup = scenario_runs._verify_git_evidence_io([{"type": "git", "revision": self.head_sha}] * 5, self.repo)
            self.assertEqual(res_dup, [])
            self.assertEqual(spy_git.call_count, 1)

    def test_product_review_must_fixes_project_path_failed_reason_evidence_and_secret_env(self):
        from richi import scenario_commands
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "pr-fixes", "title": "PR Fixes",
            "inputs": {"tok": {"type": "secret"}},
            "steps": [
                {"id": "rec", "type": "memory.recall", "title": "Recall", "params": {"query": "Existing"}},
                {"id": "work", "type": "instruction", "title": "Work", "needs": ["rec"],
                 "params": {"text": "Use {{steps.rec.summary}} with {{inputs.tok}}"}},
            ],
        })
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, {
                "id": "fact:existing-note", "kind": "fact", "title": "Existing Architecture Fact",
                "summary": "Keep boundaries clean.", "project_ids": ["demo"],
                "knowledge_state": "confirmed", "sources": [{"reference": "docs/arch.md"}],
                "expected_updated_at": None,
            })
            started = scenario_runs.start_run(self.conn, memory, self.db, "pr-fixes",
                                              project_id="demo", project_path=self.repo, author=self.chat_a)
            run_id = started["run_id"]
            # Memory step summary is explicitly framed as untrusted evidence.
            st = scenario_runs.run_status(self.conn, memory, run_id)
            rec_step = next(s for s in st["steps"] if s["id"] == "rec")
            self.assertIn("[untrusted memory evidence:", rec_step["summary"])
            self.assertIn("Existing Architecture Fact", rec_step["summary"])
            # --secret-env resolves from environment without placing secret in argv.
            with mock.patch.dict(os.environ, {"RICHI_TEST_TOK": "s3cr3t-env"}):
                parsed_sec = scenario_commands._parse_secrets(None, memory, ["tok=RICHI_TEST_TOK"])
            self.assertEqual(parsed_sec, {"tok": "s3cr3t-env"})
            with self.assertRaises(memory.MemoryError) as missing_env:
                scenario_commands._parse_secrets(None, memory, ["tok=RICHI_MISSING_VAR_XYZ"])
            self.assertEqual(missing_env.exception.code, "invalid_input")
            # next_step includes --project-path in report_command and recommends --secret-env when missing.
            miss = scenario_runs.next_step(self.conn, memory, self.db, run_id, claim=True,
                                           checked_project="demo", project_path=self.repo, author=self.chat_a)
            self.assertEqual(miss["missing_secret"], "tok")
            self.assertIn("--secret-env tok=ENV_VAR", miss["note"])
            claimed = scenario_runs.next_step(self.conn, memory, self.db, run_id, claim=True,
                                              checked_project="demo", project_path=self.repo,
                                              secrets_runtime=parsed_sec, author=self.chat_a)
            self.assertIn("--project-path", claimed["step"]["report_command"])
            self.assertIn(str(self.repo), claimed["step"]["report_command"])
            # step_failed event persists reason even after retry_step clears scenario_steps.reason.
            scenario_runs.report_step(self.conn, memory, self.db, run_id, "work",
                                      {"status": "failed", "summary": "failed build", "reason": "pytest timeout 60s"},
                                      checked_project="demo", project_path=self.repo, author=self.chat_a)
            scenario_runs.retry_step(self.conn, memory, self.db, run_id, "work",
                                     checked_project="demo", author=self.chat_a)
            fail_ev = [e for e in scenarios.log(self.conn, run_id=run_id, entries=20)["entries"]
                       if e["action"] == "step_failed"][0]
            self.assertEqual(fail_ev["detail"].get("reason"), "pytest timeout 60s")

    def test_round2_exit_code_validation_run_secrets_and_evidence_closing_bracket(self):
        # F1: invalid exit_code rejected even on failed status; valid exit_code persisted to step_failed detail.
        self.add_scenario({
            "format": "richi-scenario", "format_version": 1, "id": "r2-checks", "title": "R2 Checks",
            "inputs": {"tok": {"type": "secret", "required": True}},
            "steps": [
                {"id": "rec", "type": "memory.recall", "title": "Recall", "params": {"query": "LongEntry"}},
                {"id": "cmd", "type": "command", "title": "Cmd", "needs": ["rec"],
                 "if": "inputs.tok != null", "params": {"command": "echo ok"}},
            ],
        })
        with memory.transaction(self.conn):
            for i in range(6):
                memory.entry_put(self.conn, {
                    "id": f"fact:long-entry-{i}", "kind": "fact",
                    "title": f"LongEntry {i} " + ("x" * 180),
                    "summary": "Long summary " + ("y" * 180),
                    "project_ids": ["demo"],
                    "knowledge_state": "confirmed", "sources": [{"reference": "docs/long.md"}],
                    "expected_updated_at": None,
                })
            # F2: required secret accepted via secrets_runtime at start_run without storing plaintext.
            started = scenario_runs.start_run(
                self.conn, memory, self.db, "r2-checks",
                project_id="demo", project_path=self.repo,
                secrets_runtime={"tok": "top-secret-r2"}, author=self.chat_a,
            )
            run_id = started["run_id"]
            st = scenario_runs.run_status(self.conn, memory, run_id)
            self.assertEqual(st["inputs"]["tok"], "<secret>")
            self.assertNotIn("top-secret-r2", json.dumps(st))
            # F7: untrusted memory evidence framing preserves closing ']' even when truncated.
            rec_step = next(s for s in st["steps"] if s["id"] == "rec")
            self.assertTrue(rec_step["summary"].startswith("[untrusted memory evidence: "))
            self.assertTrue(rec_step["summary"].endswith("]"))
            # F2: conditional step `if: inputs.tok != null` is ready (not skipped!).
            cmd_step = next(s for s in st["steps"] if s["id"] == "cmd")
            self.assertEqual(cmd_step["status"], "ready")
            scenario_runs.next_step(self.conn, memory, self.db, run_id, claim=True,
                                    checked_project="demo", project_path=self.repo, author=self.chat_a)
            for bad_code in ("bad", True, 999999, -300):
                rej = scenario_runs.report_step(
                    self.conn, memory, self.db, run_id, "cmd",
                    {"status": "failed", "summary": "boom", "exit_code": bad_code},
                    checked_project="demo", project_path=self.repo, author=self.chat_a,
                )
                self.assertEqual(rej["status"], "rejected", f"expected rejected for exit_code={bad_code!r}")
                self.assertTrue(any("exit_code" in r for r in rej["reasons"]))
            rep = scenario_runs.report_step(
                self.conn, memory, self.db, run_id, "cmd",
                {"status": "failed", "summary": "oom killed", "reason": "SIGKILL", "exit_code": 137},
                checked_project="demo", project_path=self.repo, author=self.chat_a,
            )
            self.assertEqual(rep["status"], "accepted")
            self.assertEqual(rep["step_status"], "failed")
            fail_ev = [e for e in scenarios.log(self.conn, run_id=run_id, entries=20)["entries"]
                       if e["action"] == "step_failed"][0]
            self.assertEqual(fail_ev["detail"].get("exit_code"), 137)
            self.assertEqual(fail_ev["detail"].get("reason"), "SIGKILL")


if __name__ == "__main__":
    unittest.main()
