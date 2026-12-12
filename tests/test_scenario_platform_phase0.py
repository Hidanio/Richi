"""Phase 0 tests: platform registry, table-existence guards, artifact URI contract, and SQL-JOIN stats."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from richi import memory, scenario_artifacts, scenario_commands, scenario_registry, scenario_runs, scenarios, templating


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


class ScenarioPlatformPhase0Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-phase0-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "home").mkdir()
        self.db = self.root / "store.sqlite3"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.test"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "T"], cwd=self.repo, check=True)
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True)
        self.cli("init")
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Svc")

    def cli(self, *args, chat="claude:chat-p0", stdin_text=None, ok=True):
        out, err = io.StringIO(), io.StringIO()
        env = _clean_env(self.root)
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

    def test_scenario_catalog_and_artifact_capability_detection(self):
        cat = self.cli("scenario", "catalog")
        self.assertEqual(cat["view"], "scenario-catalog")
        self.assertTrue(cat["capabilities"]["scenarios"])
        self.assertTrue(cat["capabilities"]["review_hub"])
        self.assertTrue(cat["capabilities"]["artifacts"])
        self.assertIn("richi://artifact/", cat["artifact_uri_contract"])

        by_type = {b["type"]: b for b in cat["step_blocks"]}
        self.assertTrue(by_type["instruction"]["available"])
        self.assertFalse(by_type["artifact.fetch"]["available"])
        self.assertEqual(by_type["artifact.fetch"]["status"], "planned")

        check_kinds = {c["kind"] for c in cat["checks"]}
        self.assertIn("no_dirty_git", check_kinds)
        self.assertIn("findings_grounded", check_kinds)
        self.assertTrue(any(v["id"] == "review" for v in cat["domain_views"]))

        # Verify table-existence capability flips False on legacy stores without artifact tables,
        # and True as soon as ARTIFACT_TABLES are present.
        legacy_conn = sqlite3.connect(":memory:")
        try:
            self.assertFalse(scenario_registry.has_artifact_tables(legacy_conn))
            self.assertFalse(scenario_registry.detect_capabilities(legacy_conn)["artifacts"])
            for tbl in scenario_registry.ARTIFACT_TABLES:
                legacy_conn.execute(f"CREATE TABLE {tbl} (id TEXT PRIMARY KEY)")
            self.assertTrue(scenario_registry.has_artifact_tables(legacy_conn))
            self.assertTrue(scenario_registry.detect_capabilities(legacy_conn)["artifacts"])
        finally:
            legacy_conn.close()

    def test_v4_database_without_scenario_tables_degrades_safely(self):
        # Simulate a parallel branch store where user_version=4 belongs to Artifact Storage, not Scenarios.
        conn = sqlite3.connect(str(self.db))
        try:
            for tbl in ("scenario_events", "scenario_steps", "scenario_runs"):
                conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.execute("PRAGMA user_version = 4")
            conn.commit()
            self.assertFalse(scenario_registry.has_scenario_tables(conn))
            snap = scenario_commands.map_snapshot(conn, None, run_limit=10)
            self.assertFalse(snap["platform"]["capabilities"]["scenarios"])
            self.assertEqual(snap["runs"], [])
            stats = scenario_runs.scenario_stats(conn, None)
            self.assertEqual(stats["total_runs"], 0)
            self.assertEqual(scenario_runs.waiting_gates_queue(conn), [])
        finally:
            conn.close()

    def test_measurement_check_validates_unlinked_observations(self):
        spec = {"id": "measure", "type": "instruction", "checks": [{"kind": "measurement_evidence"}]}
        sample = dict(metric="p95", value="17", unit="ms", sample="cold")

        def errors(run, rows):
            report = {"status": "done", "data": {"measurements": rows}}
            return scenario_artifacts.recorded_source_errors(None, report, {"steps": [spec]}, spec, run, {})

        for project, kind in ((None, "prod"), ("svc", "eval"), ("svc", "prod")):
            run = {"project_id": project, "run_kind": kind}
            with self.subTest(run=run):
                self.assertEqual(errors(run, [sample]), [])
                for bad in (None, {}, 42, False, "17 ms", dict(sample, unit=" "), dict(sample, sample=None),
                            dict(sample, metric="x\x00"), dict(sample, value=17), dict(sample, artifact=None)):
                    self.assertTrue(errors(run, [sample, bad]), bad)
                duplicate = dict(reversed(list(sample.items())))
                self.assertIn("Duplicate measurement", str(errors(run, [sample, duplicate])))

    def test_measurement_check_resolves_a_link_once_and_stops_at_first_excess_row(self):
        doc = self.root / "latency.csv"
        doc.write_text("p95_ms\n17\n", encoding="utf-8")
        artifact = self.cli("artifact", "put", str(doc), "--base", "0", "--id", "latency", "--project", "svc",
                            "--title", "Latency", "--type", "report", "--request-id", "latency", chat=None)
        uri = artifact["files"][0]["uri"]
        link = self.cli("artifact", "shorten", uri, chat=None)["short_uri"]
        rows = [dict(metric="p95", unit="ms", value="17", sample=str(i), artifact=link) for i in range(101)]
        # If the validator continues after the first excess row, the unknown link will fail instead.
        rows.append(dict(rows[0], artifact="ra:missing"))
        report = {"artifacts": [uri], "data": {"measurements": rows}}
        conn = memory.connect(self.db, readonly=True)
        self.addCleanup(conn.close)
        links = scenario_artifacts.artifact_shortlinks
        with mock.patch.object(links, "expand", wraps=links.expand) as expand:
            with self.assertRaisesRegex(ValueError, "100 observations"):
                scenario_artifacts.report_sources(conn, report, "svc", checked=True, require_links=True)
            expand.assert_called_once_with(conn, link, project="svc")

    def test_research_checks_calculation_and_conclusion_before_the_gate(self):
        pp = ("--project-path", str(self.repo))
        question = "Queue latency"
        doc = self.root / "queue.csv"
        doc.write_text("batch,p95_ms\ncold,17\n", encoding="utf-8")
        artifact = self.cli("artifact", "put", str(doc), "--base", "0", "--id", "queue",
                            "--project", "svc", "--title", "Queue", "--type", "report", "--request-id", "queue",
                            chat=None)
        uri = artifact["files"][0]["uri"]
        link = self.cli("artifact", "shorten", uri, chat=None)["short_uri"]
        row = dict(metric="p95", value="17", unit="ms", sample="cold", artifact=link)
        run = self.cli(*pp, "scenario", "run", "engineering-research", "--input", "question=" + question)["run_id"]

        def claim(key):
            self.cli(*pp, "scenario", "claim", run, key)

        def submit(key, data, artifacts=None, *, reject=False):
            report = dict(status="done", summary="Step log", data=data, artifacts=artifacts)
            result = self.cli(*pp, "scenario", "report", run, key, "--json", "-", stdin_text=json.dumps(report))
            self.assertEqual(result["status"], "rejected" if reject else "accepted", result)
            if reject:
                self.assertEqual(result["step_status"], "claimed")
            return result

        claim("formulate_hypotheses")
        submit("formulate_hypotheses", {"hypotheses": ["latency drops"], "kill_criteria": ["timeouts"]})
        self.cli(*pp, "scenario", "answer", run, "approve_experiment", "run_experiments")
        claim("run_experiment")
        for rows, artifacts in (([], []), (["17 ms"], []), ([row], []),
                                ([row, {"value": "17"}], [link]), ([row, "17 ms"], [link])):
            submit("run_experiment", {"measurements": rows}, artifacts, reject=True)
        submit("run_experiment", {"measurements": [row], "no_measurements_reason": "None"}, [link], reject=True)
        duplicate = submit("run_experiment", {"measurements": [row, dict(row, artifact=uri)]}, [link], reject=True)
        self.assertIn("Duplicate measurement", str(duplicate["reasons"]))
        # The observations fit by themselves. Adding the critic's instructions and inputs overflows.
        rows = [dict(row, sample=str(i)) for i in range(100)]
        padding = (templating.MAX_RENDERED - len(json.dumps(rows)) - 500) // len(rows)
        for observation in rows:
            observation["sample"] += "x" * padding
        self.assertLess(len(json.dumps(rows)), templating.MAX_RENDERED)
        rejected = submit("run_experiment", {"measurements": rows}, [link], reject=True)
        self.assertIn("evidence_critic", str(rejected["reasons"]))
        self.assertIn(str(templating.MAX_RENDERED), str(rejected["reasons"]))
        submit("run_experiment", {"measurements": [row]}, [{"uri": link, "title": "   "}])
        claim("evidence_critic")
        detail = "Cold requests only. " * 90
        data = {"verified_observations": ["17 ms"], "options": ["record"], "details": detail}
        for invalid in ("x" * 601, "Passed.\n\nFailed on staging.", "Observed.\x00",
                        "P95 dropped 20%. […] 18% timed out. Do not ship."):
            submit("evidence_critic", dict(data, conclusion=invalid), reject=True)
        conclusion = "Cold p95 was 17 ms. Timeouts rose to 18%. Do not ship."
        submit("evidence_critic", dict(data, conclusion=conclusion))
        self.cli(*pp, "scenario", "answer", run, "decision_gate", "record_experiment_only",
                 "--comment", "Check errors. " + "x" * 3900)
        claim("finalize_and_cleanup")
        submit("finalize_and_cleanup", {"finalized_items": ["trace"]})
        eid = "experiment:scenario-" + run + "-record_research"
        saved = self.cli(*pp, "entry", "get", eid)
        self.assertIn(detail, saved["summary"])
        self.assertIn("Check errors.", saved["summary"])
        source, = [s for s in saved["sources"] if s["type"] == "artifact"]
        self.assertNotIn("label", source)
        self.assertEqual(source["reference"], uri)
        self.assertEqual(source["measurements"][0]["value"], "17")
        for limit in ("4000", "16000"):
            brief = self.cli(*pp, "brief", eid, "--project", "svc", "--max-chars", limit)
            card = next(c for c in brief["results"] if c["id"] == eid)
            self.assertEqual(card["summary_excerpt"], saved["summary"].split("\n\n## Details\n", 1)[0])
            self.assertIn(conclusion, card["summary_excerpt"])
            self.assertIn("record_experiment_only", card["summary_excerpt"])

    def test_measured_report_travels_to_the_verified_record_and_brief(self):
        pp = ("--project-path", str(self.repo))
        record = {"kind": "experiment", "title": "Decoder latency", "summary": "Warm reader only.",
                  "entry_id": "trial", "verified_by": "approve", "evidence_from": "measure", "knowledge_state": "confirmed"}
        definition = {"format": "richi-scenario", "format_version": 1, "id": "trial", "title": "Trial", "steps": [
            {"id": "measure", "type": "instruction", "title": "Measure", "params": {"text": "Report latency"}},
            {"id": "approve", "type": "gate", "title": "Approve", "needs": ["measure"],
             "params": {"question": "Save?", "options": ["yes", "no"]}},
            {"id": "save", "type": "memory.record", "title": "Save", "needs": ["approve"], "params": record},
        ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        doc = self.root / "скорость.csv"
        doc.write_text("batch,p95_ms\nfirst,17\nsecond,21\n", encoding="utf-8")
        artifact = self.cli("artifact", "put", str(doc), "--base", "0", "--id", "latency", "--project", "svc",
                            "--title", "Latency calculation", "--type", "report", "--request-id", "latency", chat=None)
        uri = artifact["files"][0]["uri"]
        alternate = uri.replace("%D1", "%d1")
        self.assertNotEqual(alternate, uri)
        short = self.cli("artifact", "shorten", uri, chat=None)["short_uri"]
        subsection = {"type": "artifact", "reference": uri, "sha256": artifact["files"][0]["sha256"], "locator": "header"}
        self.cli(*pp, "entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "trial", "kind": "experiment", "title": "Decoder latency", "summary": "Pilot",
            "project_ids": ["svc"], "sources": [subsection]}))
        samples = []
        for batch, value in (("first", "17"), ("second", "21")):
            run = self.cli(*pp, "scenario", "run", "trial")["run_id"]
            self.cli(*pp, "scenario", "next", run, "--claim")
            sample = {"metric": "p95", "value": value, "unit": "ms", "sample": batch}
            attached = {"uri": alternate if batch == "first" else short, "title": "Latency calculation"}
            body = {"status": "done", "summary": "Measured p95", "artifacts": [attached], "data": {
                "measurements": ["An earlier textual observation", dict(sample, artifact=artifact["version_uri"])]}}
            rejected = self.cli(*pp, "scenario", "report", run, "measure", "--json", "-", stdin_text=json.dumps(body))
            self.assertEqual(rejected["status"], "rejected")
            self.assertIn("exact URI", str(rejected["reasons"]))
            body["data"]["measurements"][-1]["artifact"] = short if batch == "first" else alternate
            # Templates without measurement_evidence keep accepting and merging repeated samples.
            body["data"]["measurements"].append(dict(sample, artifact=uri))
            if batch == "second":
                body["artifacts"].append(uri)
            result = self.cli(*pp, "scenario", "report", run, "measure", "--json", "-", stdin_text=json.dumps(body))
            self.assertEqual(result["status"], "accepted", result)
            self.cli(*pp, "scenario", "answer", run, "approve", "yes")
            state = self.cli(*pp, "scenario", "status", run)
            self.assertEqual(state["status"], "done", state["steps"][-1])
            saved = self.cli(*pp, "entry", "get", "trial")
            sources = [s for s in saved["sources"] if s["type"] == "artifact"]
            samples.append(sample)
            self.assertEqual(sources, [subsection, {"type": "artifact", "reference": uri, "sha256": artifact["files"][0]["sha256"],
                                        "label": "Latency calculation", "measurements": samples}])
            self.assertEqual(saved["knowledge_state"], "confirmed")
        brief = self.cli(*pp, "brief", "Decoder latency", "--project", "svc", "--max-chars", "16000")
        card = next(c for c in brief["results"] if c["ref"] == "entry:trial")
        self.assertEqual({(m["value"], m["unit"], m["sample"], m["source"]["reference"])
                          for m in card["measurements"]}, {("17", "ms", "first", uri), ("21", "ms", "second", uri)})

        # A legacy source can retain lower-case escapes and an authored label.
        original = dict(sources[-1], reference=alternate, label="Pilot", measurements=samples[:1])
        entry = {"sources": [original], "tags": []}
        scenario_artifacts.merge_entry_evidence(entry, sources[1:], [])
        self.assertEqual(entry["sources"], [dict(sources[-1], reference=alternate, label="Pilot")])

    def test_report_checks_the_existing_entry_before_accepting_new_evidence(self):
        pp = ("--project-path", str(self.repo))
        definition = {"format": "richi-scenario", "format_version": 1, "id": "append", "title": "Append",
                      "inputs": {"target": {"type": "string", "required": True}}, "steps": [
            {"id": "measure", "type": "instruction", "params": {"text": "Report latency"},
             "checks": [{"kind": "measurement_evidence"}]},
            {"id": "save", "type": "memory.record", "needs": ["measure"], "if": "steps.measure.data.save == true",
             "params": {"entry_id": "{{inputs.target}}", "kind": "experiment", "title": "Latency",
                        "summary": "Warm reader only.", "evidence_from": "measure"}},
        ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        doc = self.root / "latency.csv"
        doc.write_text("p95_ms\n17\n", encoding="utf-8")
        artifact = self.cli("artifact", "put", str(doc), "--base", "0", "--id", "latency", "--project", "svc",
                            "--title", "Latency calculation", "--type", "report", "--request-id", "latency", chat=None)
        file = artifact["files"][0]
        uri = file["uri"]
        short = self.cli("artifact", "shorten", uri, chat=None)["short_uri"]
        samples = [dict(metric="p95", unit="ms", value="17", sample=str(i)) for i in range(100)]
        sources = [{"type": "artifact", "reference": uri, "sha256": file["sha256"], "measurements": samples}]
        sources.extend({"reference": "trace-%d" % i} for i in range(97))
        self.cli(*pp, "entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "trial", "kind": "experiment", "title": "Latency", "summary": "Pilot",
            "project_ids": ["svc"], "sources": sources}))

        def start():
            run = self.cli(*pp, "scenario", "run", "append", "--input", "target=trial")["run_id"]
            self.cli(*pp, "scenario", "claim", run, "measure")
            return run

        def submit(run, sample, *, extra=False, save=True):
            attached = [uri, artifact["version_uri"]] if extra else [uri]
            body = {"status": "done", "summary": "Measured p95", "artifacts": attached,
                    "data": {"measurements": [dict(samples[0], artifact=short, sample=sample)], "save": save}}
            return self.cli(*pp, "scenario", "report", run, "measure", "--json", "-", stdin_text=json.dumps(body))

        run = start()
        for sample, extra, limit in (("100", False, "100 observations"), ("0", True, "100 sources")):
            result = submit(run, sample, extra=extra)
            self.assertEqual(result["status"], "rejected", result)
            self.assertEqual(result["step_status"], "claimed")
            self.assertIn(limit, str(result["reasons"]))
        self.assertEqual(self.cli(*pp, "entry", "get", "trial")["sources"], sources)
        self.assertEqual(submit(run, "0")["run_status"], "done")
        saved = self.cli(*pp, "entry", "get", "trial")
        self.assertEqual(len(saved["sources"]), 100)
        self.assertEqual(saved["sources"][0]["measurements"], samples)
        self.assertEqual(submit(start(), "100", save=False)["run_status"], "done")
        self.assertEqual(self.cli(*pp, "entry", "get", "trial"), saved)

    def test_existing_source_limit_only_applies_to_records_that_would_be_updated(self):
        run = dict(id="run-1", scenario_id="trial", scenario_version=1, project_id="svc", run_kind="prod")
        measure = dict(id="measure", type="instruction")
        approve = dict(id="approve", type="gate")
        params = dict(entry_id="trial", evidence_from="measure", knowledge_state="confirmed", verified_by="approve")
        save = dict(id="save", type="memory.record", params=params)
        ctx = {"steps": {"measure": {"status": "claimed"}, "approve": {"status": "pending"}}}
        report = {"status": "done", "summary": "Result"}
        api = mock.Mock()
        api.entry_record.side_effect = lambda conn, identity: dict(
            project_ids=["svc"], tags=[], knowledge_state="confirmed",
            sources=[{"reference": "trace-%d" % i} for i in range(100)])

        def errors(**overrides):
            return scenario_artifacts.recorded_source_errors(
                None, report, {"steps": [measure, approve, save]}, measure, dict(run, **overrides), {"items": []},
                api=api, ctx=ctx)

        self.assertIn("100 sources", str(errors()))
        api.entry_record.reset_mock()
        for kind in ("eval", "fork"):
            self.assertEqual(errors(run_kind=kind), [])
        ctx.update(agent={"id": "codex"}, now={"date": "2026-12-01"}, project={"path": "/repo"})
        for field in ("agent.id", "now.date", "project.path | length"):
            params["entry_id"] = "trial-{{" + field + "}}"
            self.assertEqual(errors(), [])
        params["entry_id"] = "{{steps.measure.data.target | first}}"
        ctx["steps"]["measure"] = {"status": "failed", "data": {"target": ["trial"]},
                                   "items": [{"status": "ready"}, {"status": "failed"}, {"status": "done"}]}
        measure.update(matrix={"batch": ["a", "b", "c"]}, continue_on_failure=True)
        self.assertEqual(errors(), [])
        params["entry_id"] = "trial"
        api.entry_record.assert_not_called()
        for project in ("other", None):
            self.assertEqual(errors(project_id=project), [])
        approve["if"] = "false"
        self.assertEqual(errors(), [])
        del approve["if"]
        params["knowledge_state"] = "hypothesis"
        self.assertEqual(errors(), [])

    def test_final_matrix_report_checks_the_resolved_append_target(self):
        pp = ("--project-path", str(self.repo))
        definition = {"format": "richi-scenario", "format_version": 1, "id": "guarded", "title": "Batch", "steps": [
            {"id": "measure", "type": "instruction", "matrix": {"batch": ["a", "b"]},
             "params": {"text": "Measure {{matrix.batch}}"}},
            {"id": "save", "type": "memory.record", "needs": ["measure"], "if": "steps.measure.status == 'done'",
             "params": {"entry_id": "trial", "kind": "experiment", "title": "Latency",
                        "summary": "Warm reader only.", "evidence_from": "measure"}},
        ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        sources = [{"reference": "trace-%d" % i} for i in range(98)]
        self.cli(*pp, "entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "trial", "kind": "experiment", "title": "Latency", "summary": "Pilot",
            "project_ids": ["svc"], "sources": sources}))
        doc = self.root / "trace.txt"
        doc.write_text("Trial", encoding="utf-8")
        artifact = self.cli("artifact", "put", str(doc), "--base", "0", "--id", "trace", "--project", "svc",
                            "--title", "Trial", "--type", "report", "--request-id", "trace", chat=None)
        run = self.cli(*pp, "scenario", "run", "guarded")["run_id"]

        def submit(key, attached):
            body = {"status": "done", "summary": "Trial", "artifacts": attached}
            return self.cli(*pp, "scenario", "report", run, key, "--json", "-", stdin_text=json.dumps(body))

        self.cli(*pp, "scenario", "claim", run, "measure.1")
        first = submit("measure.1", [artifact["version_uri"]])
        self.assertEqual(first["status"], "rejected", first)
        self.assertIn("100 sources", str(first["reasons"]))
        self.assertEqual(submit("measure.1", [])["status"], "accepted")
        self.cli(*pp, "scenario", "claim", run, "measure.0")
        result = submit("measure.0", [artifact["version_uri"]])
        self.assertEqual(result["status"], "rejected", result)
        self.assertIn("100 sources", str(result["reasons"]))
        self.assertEqual(self.cli(*pp, "entry", "get", "trial")["sources"], sources)
        self.assertEqual(submit("measure.0", [])["run_status"], "done")

    def test_matrix_counts_combined_evidence_only_for_possible_writes(self):
        measure = {"id": "measure", "type": "instruction", "matrix": {"batch": ["a", "b"]},
                   "checks": [{"kind": "measurement_evidence"}]}
        save = {"id": "save", "type": "memory.record", "params": {"evidence_from": "measure"}}
        ctx = {"steps": {"gate": {"status": "pending"}}, "inputs": {"record": False}}
        run = dict(run_kind="prod", project_id=None)
        uris = ["richi://artifact/00000000-0000-4000-8000-000000000000/batch/versions/"
                "00000000-0000-4000-8000-%012d" % i for i in range(100)]
        data = {"measurements": [], "no_measurements_reason": "No observations"}
        first = dict(status="done", artifacts=uris[:50], data=data)
        last = dict(status="done", artifacts=uris[50:], data=data)

        def errors(*guards):
            writers = [dict(save, **{"if": guard}) for guard in guards]
            return scenario_artifacts.recorded_source_errors(
                None, last, {"steps": [measure, *writers]}, measure, run, first, ctx=ctx)

        self.assertEqual(errors("false", "inputs.record"), [])
        for guard in ("true", "steps.gate.status == 'done'"):
            self.assertIn("98 distinct", str(errors("false", guard)))
        ctx["steps"]["measure"] = {"status": "running", "items": [{"status": "done"}, {"status": "pending"}]}
        self.assertEqual(errors("steps.measure.status != 'done'"), [])
        self.assertIn("98 distinct", str(errors("steps.measure.data.save == true")))
        measure["continue_on_failure"] = True
        self.assertIn("98 distinct", str(errors("steps.measure.status != 'done'")))
        last["data"] = {"measurements": []}
        self.assertIn("no_measurements_reason", str(errors("false")))

    def test_matrix_checks_combined_evidence_while_the_report_is_still_editable(self):
        pp = ("--project-path", str(self.repo))
        definition = {"format": "richi-scenario", "format_version": 1, "id": "batch", "title": "Batch", "steps": [
            {"id": "measure", "type": "instruction", "matrix": {"batch": ["a", "b"]},
             "params": {"text": "Measure {{matrix.batch}}"}, "checks": [{"kind": "measurement_evidence"}]},
            {"id": "save", "type": "memory.record", "needs": ["measure"], "params": {
                "kind": "experiment", "title": "Batch latency", "summary": "Warm reader only.", "evidence_from": "measure"}},
        ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        folder = self.root / "traces"
        folder.mkdir()
        names = ["batch-%02d.csv" % i for i in range(99)]
        for name in names:
            (folder / name).write_text("p95_ms\n17\n", encoding="utf-8")
        artifact = self.cli("artifact", "put", str(folder), "--base", "0", "--id", "traces", "--project", "svc",
                            "--title", "Latency traces", "--type", "report", "--request-id", "traces", chat=None)
        files = [artifact["version_uri"] + "/" + name for name in names]
        run = self.cli(*pp, "scenario", "run", "batch")["run_id"]

        def submit(key, attached, start):
            rows = [dict(metric="p95", unit="ms", value="17", sample=str(i), artifact=files[0])
                    for i in range(start, start + 51)]
            report = {"status": "done", "summary": "Measured p95", "artifacts": attached, "data": {"measurements": rows}}
            return self.cli(*pp, "scenario", "report", run, key, "--json", "-", stdin_text=json.dumps(report))

        self.cli(*pp, "scenario", "claim", run, "measure.0")
        first = submit("measure.0", files[:50], 0)
        self.assertEqual(first["status"], "accepted", first)
        self.cli(*pp, "scenario", "claim", run, "measure.1")
        for attached, start, limit in ((files[:1], 51, "100 observations"), ([files[0], *files[50:]], 49, "98 distinct")):
            rejected = submit("measure.1", attached, start)
            self.assertEqual(rejected["status"], "rejected", rejected)
            self.assertEqual(rejected["step_status"], "claimed")
            self.assertIn(limit, str(rejected["reasons"]))
        # Repeated sources and samples count once, bringing both totals exactly to the limit.
        accepted = submit("measure.1", [files[0], *files[49:98]], 49)
        self.assertEqual(accepted["run_status"], "done", accepted)
        saved = self.cli(*pp, "entry", "get", "experiment:scenario-" + run + "-save")
        self.assertEqual(len(saved["sources"]), 100)
        measured, = [s for s in saved["sources"] if s.get("measurements")]
        self.assertEqual([m["sample"] for m in measured["measurements"]], [str(i) for i in range(100)])

    def test_report_artifacts_contract_and_stats_isolation(self):
        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "p0-demo", "title": "P0 Demo",
            "steps": [
                {"id": "work", "type": "instruction", "title": "Do work", "params": {"text": "Work"}},
                {"id": "approve", "type": "gate", "title": "Approve", "needs": ["work"],
                 "params": {"question": "Ok?", "options": ["yes", "no"]}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))

        # Run 1: done with valid artifact URI; invalid URI is rejected first
        r1 = self.cli("--project-path", str(self.repo), "scenario", "run", "p0-demo")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r1, "--claim")

        bad = self.cli("--project-path", str(self.repo), "scenario", "report", r1, "work", "--json", "-",
                       stdin_text=json.dumps({
                           "status": "done", "summary": "Bad URI",
                           "artifacts": [{"uri": "http://example.com/x", "kind": "report"}],
                       }))
        self.assertEqual(bad["status"], "rejected")
        self.assertIn("richi://artifact/", json.dumps(bad["reasons"]))

        art_doc = self.root / "report.md"
        art_doc.write_text("# Review Report\nAll clear.\n", encoding="utf-8")
        art_res = self.cli(
            "artifact", "put", str(art_doc), "--base", "0", "--id", "art-review-1",
            "--title", "Review report", "--type", "report", "--request-id", "req-p0-art-1", "--project", "svc",
            chat=None,
        )
        good_uri = art_res["files"][0]["uri"]
        self.cli("--project-path", str(self.repo), "scenario", "report", r1, "work", "--json", "-",
                 stdin_text=json.dumps({
                     "status": "done", "summary": "Done with artifact",
                     "artifacts": [{"uri": good_uri, "kind": "report", "title": "Review report"}],
                 }))
        self.cli("--project-path", str(self.repo), "scenario", "answer", r1, "approve", "yes")
        st1 = self.cli("--project-path", str(self.repo), "scenario", "status", r1)
        self.assertEqual(st1["run_kind"], "prod")
        work_step = next(s for s in st1["steps"] if s["id"] == "work")
        self.assertEqual(work_step["artifacts"][0]["uri"], good_uri)

        # Run 2: cancelled -> lowers completion_rate and raises abort_rate
        r2 = self.cli("--project-path", str(self.repo), "scenario", "run", "p0-demo")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "cancel", r2)

        # Run 3: mark as eval via run_meta -> excluded from default prod stats and rejected by baseline
        r3 = self.cli("--project-path", str(self.repo), "scenario", "run", "p0-demo")["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r3, "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", r3, "work", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Eval work"}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", r3, "approve", "yes")
        conn = sqlite3.connect(str(self.db))
        try:
            scenario_runs.set_run_meta(conn, r3, {"kind": "eval", "case_id": "bug-1"})
            conn.commit()
        finally:
            conn.close()

        # Baseline rejects non-prod run
        self.cli("--project-path", str(self.repo), "scenario", "baseline", r3, ok=False)

        # Default prod stats see only r1 (done) and r2 (cancelled) -> completion_rate=0.5, abort_rate=0.5
        st_prod = self.cli("--project-path", str(self.repo), "scenario", "stats", "--scenario", "p0-demo")
        self.assertEqual(st_prod["total_runs"], 2)
        self.assertEqual(st_prod["completion_rate"], 0.5)
        self.assertEqual(st_prod["abort_rate"], 0.5)
        self.assertIsNotNone(st_prod["agent_active_p50_sec"])
        self.assertIsNotNone(st_prod["human_wait_p50_sec"])

        # --kind eval sees only r3
        st_eval = self.cli("--project-path", str(self.repo), "scenario", "stats", "--scenario", "p0-demo", "--kind", "eval")
        self.assertEqual(st_eval["total_runs"], 1)
        self.assertEqual(st_eval["completion_rate"], 1.0)

        # --kind all --last 2 slices to 2 latest runs
        st_all = self.cli("--project-path", str(self.repo), "scenario", "stats", "--scenario", "p0-demo", "--kind", "all", "--last", "2")
        self.assertEqual(st_all["total_runs"], 2)


if __name__ == "__main__":
    unittest.main()
