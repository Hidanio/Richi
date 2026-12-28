"""Tests for M3 process memory: memory.record, compare with baseline, past runs in memory.brief, and --task linking."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from richi import compact, memory, scenario_findings, scenario_steps


def _clean_env(root):
    return {
        "HOME": str(root / "home"),
        "PATH": os.environ.get("PATH", ""),
        "XDG_CONFIG_HOME": str(root / "xdg"),
    }


class ScenarioProcessMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="richi-m3-")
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

    def cli(self, *args, chat="claude:chat-m3", stdin_text=None, ok=True):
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

    def test_record_preserves_searchable_evidence_or_blocks_the_whole_update(self):
        for count, tag_count, succeeds in ((1, 25, True), (98, 25, True), (99, 25, False),
                                            (100, 25, False), (1, 100, False)):
            with self.subTest(sources=count, tags=tag_count):
                name = "catalog-%d-%d" % (count, tag_count)
                entry_id = "decision:" + name
                tags = ["label-%02d" % i for i in range(tag_count)]
                sources = [{"reference": "synthetic:%d" % i, "label": "Evidence %d" % i} for i in range(count)]
                entry = {"id": entry_id, "kind": "decision", "title": name, "summary": "Catalog convention",
                         "tags": tags, "sources": sources, "project_ids": ["svc"], "knowledge_state": "confirmed"}
                self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(entry))
                before = self.cli("entry", "get", entry_id, "--history")
                step = {"id": "record", "type": "memory.record", "params": {
                    "entry_id": entry_id, "kind": "decision", "title": name, "summary": "New observation",
                    "knowledge_state": "confirmed"}}
                definition = {"format": "richi-scenario", "format_version": 1, "id": name, "title": name, "steps": [step]}
                self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
                    {"action": "add", "scope": "global", "definition": definition}))
                run = self.cli("--project-path", str(self.repo), "scenario", "run", name)
                after = self.cli("entry", "get", entry_id, "--history")
                if succeeds:
                    self.assertEqual(run["status"], "done")
                    self.assertEqual(after["sources"][:count], before["sources"])
                    self.assertEqual(len(after["sources"]), count + 2)
                    self.assertTrue(set(tags).issubset(after["tags"]))
                else:
                    self.assertEqual(run["steps"][0]["status"], "blocked")
                    self.assertIn("100", run["steps"][0]["reason"])
                    self.assertEqual(after, before)
                hits = self.cli("search", "Catalog", "--project", "svc", "--where", "tags HAS 'label-24'")
                self.assertIn(entry_id, [item["id"] for item in hits["entries"]])

    def test_planner_receives_freshness_warnings_and_historical_measurements(self):
        source = {"reference": "https://example.test/benchmark", "type": "web_page"}
        entries = [
            {"id": "fact:policy", "kind": "fact", "title": "Widget policy", "summary": "Use a 50 ms timeout."},
            {"id": "experiment:october", "kind": "experiment", "work_state": "done",
             "title": "October trial", "summary": "One reader observed 17 ms in October."},
        ]
        for entry in entries:
            entry.update(project_ids=["svc"], verified_at="2020-01-01", knowledge_state="confirmed", sources=[source])
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(entries))
        steps = [
            {"id": "refs", "type": "memory.recall", "params": {"query": "fact:policy"}},
            {"id": "policy", "type": "memory.brief", "params": {"question": "fact:policy"}},
            {"id": "trial", "type": "memory.brief", "params": {"question": "experiment:october"}},
            {"id": "plan", "type": "instruction", "needs": ["refs", "policy", "trial"],
             "params": {"text": "Plan with {{steps.refs.summary}}\n{{steps.policy.summary}}\n{{steps.trial.summary}}"
                                "\n{{steps.refs.data.recheck_refs | join}}"}},
        ]
        definition = {"format": "richi-scenario", "format_version": 1, "id": "widget-plan",
                      "title": "Plan a latency check", "steps": steps}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")
        run = self.cli(*prefix, "run", "widget-plan", "--project", "svc")
        prompt = self.cli(*prefix, "next", run["run_id"], "--claim")["step"]["text"]
        refs, policy, trial, recheck_ref = prompt.splitlines()
        self.assertEqual(recheck_ref, "entry:fact:policy")
        for line in (refs, policy):
            self.assertIn("TTL expired", line)
            self.assertLess(line.index("Recheck"), line.index("Widget policy"))
        self.assertIn("50 ms", policy)
        self.assertIn("Historical result", trial)
        self.assertIn("One reader observed 17 ms in October", trial)
        self.assertNotIn("TTL expired", trial)

    def test_appended_run_cannot_turn_an_old_approval_into_the_current_result(self):
        first = "Ready to ship.\n\n## Details\n" + "Warm reader. " * 220
        entry = dict(id="experiment:trial", title="Cache trial", kind="experiment", summary=first,
                     project_ids=["svc"], knowledge_state="confirmed", sources=[{"reference": "synthetic:cache"}])
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(entry))
        latest = "Cold reader failed. Do not ship.\n\n## Details\nReproducer 2."
        definition = {"format": "richi-scenario", "format_version": 1, "id": "trial-repeat",
                      "title": "Repeat trial", "steps": [
                          {"id": "save", "type": "memory.record", "params": {
                              "entry_id": entry["id"], "title": entry["title"], "kind": entry["kind"],
                              "knowledge_state": "confirmed", "summary": latest}},
                      ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        run = self.cli("--project-path", str(self.repo), "scenario", "run", definition["id"], "--project", "svc")
        full = self.cli("entry", "get", entry["id"])["summary"]
        self.assertEqual(full, first + "\n\n--- Run " + run["run_id"] + " ---\n" + latest)
        cards = [self.cli("entry", "read", entry["id"], "--max-chars", "2000")["entry"],
                 self.cli("brief", "cold reader failed", "--project", "svc")["results"][0]]
        for card in cards:
            self.assertTrue(card["is_excerpt"])
            self.assertEqual(card["summary_excerpt"], "")
            self.assertEqual(card["read_more"]["id"], entry["id"])
            prompt = scenario_findings.memory_evidence([card], include_summary=True)
            self.assertNotIn("Ready to ship", prompt)
            self.assertIn("Read the full record", prompt)

    def test_incomplete_stored_evidence_is_not_a_planner_conclusion(self):
        for gap in (" […] ", " [...] ", "\n[..]\n"):
            record = {"id": "trial", "summary": "P95 dropped 20%." + gap + "18% timed out."}
            card = compact.card(record, "entry:trial")
            self.assertFalse(card["is_excerpt"])
            prompt = scenario_findings.memory_evidence([card], include_summary=True)
            self.assertIn("Read the full record", prompt)
            self.assertNotIn("P95 dropped", prompt)
        record = {"id": "trial", "summary": "Cold cache only.\n\n## Details\nSnippet […] omitted."}
        prompt = scenario_findings.memory_evidence([compact.card(record, "entry:trial")], include_summary=True)
        self.assertIn("Cold cache only.", prompt)
        self.assertNotIn("Snippet", prompt)

    def test_details_survive_in_short_cards_across_compact_brief_and_scenario(self):
        lead = "Batch succeeded."
        records = []
        for language, heading in (("en", "## Details"), ("ru", "## Подробности")):
            for size, extra in (("short", ""), ("long", " More observations." * 70)):
                records.append({
                    "id": "fact:%s-%s" % (language, size), "kind": "fact", "title": "Batch results",
                    "summary": lead + "\n\n" + heading + "\n\nFailed on staging." + extra,
                    "project_ids": ["svc"], "knowledge_state": "confirmed",
                    "sources": [{"reference": "synthetic:staging"}],
                })
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(records))
        brief = self.cli("brief", "staging", "--project", "svc", "--max-chars", "100000")
        definition = {"format": "richi-scenario", "format_version": 1, "id": "batch-plan",
                      "title": "Compare batches", "steps": [
                          {"id": "context", "type": "memory.brief", "params": {"question": "staging"}},
                          {"id": "plan", "type": "instruction", "needs": ["context"],
                           "params": {"text": "{{steps.context.summary}}"}},
                      ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")
        run = self.cli(*prefix, "run", "batch-plan", "--project", "svc")
        with closing(memory.connect(self.db)) as conn:
            row = conn.execute("SELECT result_json FROM scenario_steps WHERE run_id=? AND step_key='context'",
                               (run["run_id"],)).fetchone()
            cards = json.loads(row[0])["data"]["cards"]
        prompt = self.cli(*prefix, "next", run["run_id"], "--claim")["step"]["text"]
        self.assertEqual(prompt.count("Failed on staging."), 2)
        for record in records:
            short = record["id"].endswith("-short")
            for results in (brief["results"], cards):
                card = next(item for item in results if item["id"] == record["id"])
                expected = compact.card(record, card["ref"], summary_chars=900)
                self.assertEqual(card["summary_excerpt"], record["summary"] if short else lead)
                self.assertEqual(card["is_excerpt"], not short)
                for field in ("summary_chars", "summary_excerpt", "is_excerpt", "excerpt_note", "read_more", "sources"):
                    self.assertEqual(card.get(field), expected.get(field))

    def _plan_from_decision(self, status, condition, *, for_planning=True, project="svc"):
        outcome = {"status": status}
        if status != "pending":
            outcome.update(text="Keep cache off.", reference="entry:fact:approval", by="reviewer")
        decision = {
            "question": "Use cache?", "observations": [], "decision": outcome, "reconsider_when": condition,
            "recommendation": {"text": "Enable cache now.", "by": "agent", "reference": "entry:fact:trial"},
        }
        record = {"id": "task:cache", "kind": "task", "title": "Cache",
                  "summary": "Candidate change: enable cache.", "decision_card": decision,
                  "project_ids": [project], "knowledge_state": "confirmed",
                  "verified_at": "2026-01-01", "sources": [{"reference": "entry:fact:approval"}]}
        approval = dict(id="fact:approval", kind="fact", title="Minutes", summary="Owner reviewed the trial.",
                        sources=[{"reference": "synthetic:owner"}],
                        knowledge_state="confirmed", project_ids=["svc"])
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([approval, record]))
        direct = self.cli("brief", record["id"], "--project", "svc", "--for-planning")["results"][0]
        self.assertEqual(direct["decision_card"], decision)
        definition = {"format": "richi-scenario", "format_version": 1, "id": "cache-plan",
                      "title": "Plan cache changes", "steps": [
                          {"id": "context", "type": "memory.brief",
                           "params": {"question": record["id"], "for_planning": for_planning}},
                          {"id": "plan", "type": "instruction", "needs": ["context"],
                           "params": {"text": "At 150 RPS review {{steps.context.summary}}"}},
                      ]}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")
        run = self.cli(*prefix, "run", "cache-plan", "--project", "svc")["run_id"]
        with closing(memory.connect(self.db)) as conn:
            row = conn.execute("SELECT result_json FROM scenario_steps WHERE run_id=? AND step_key='context'",
                               (run,)).fetchone()
            result = json.loads(row[0])
        self.assertEqual(result["data"]["cards"][0]["decision_card"], decision)
        prompt = self.cli(*prefix, "next", run, "--claim")["step"]["text"]
        self.assertEqual(prompt, "At 150 RPS review " + result["summary"])
        self.assertLessEqual(len(result["summary"]), 1500)
        return prompt

    def test_boosted_search_preserves_the_origin_of_a_different_project_decision(self):
        other = self.root / "beta"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.cli("project", "add", str(other), "--id", "beta", "--name", "Beta")
        prompt = self._plan_from_decision("accepted", "Check after launch", project="beta")
        self.assertIn("Projects: beta", prompt)
        self.assertIn("Keep cache off.", prompt)

    def test_planner_carries_the_accepted_outcome_and_trigger_instead_of_the_proposal(self):
        prompt = self._plan_from_decision("accepted", "Recheck above 100 RPS")
        self.assertIn("accepted", prompt)
        self.assertIn("Keep cache off.", prompt)
        self.assertIn("Recorded decisions only", prompt)
        self.assertLess(prompt.index("check the task and any applicable checkpoints"), prompt.index("Keep cache off."))
        self.assertIn("entry:fact:approval", prompt)
        self.assertIn("Recheck above 100 RPS", prompt)
        self.assertNotIn("enable cache", prompt.lower())

    def test_accepted_plan_below_the_threshold_keeps_the_other_limit(self):
        prompt = self._plan_from_decision("accepted", "Recheck above 200 RPS")
        self.assertIn("accepted", prompt)
        self.assertIn("Recheck above 200 RPS", prompt)
        self.assertNotIn("100 RPS", prompt)
        self.assertIn("Keep cache off.", prompt)

    def test_rejected_plan_is_not_presented_as_a_current_recommendation(self):
        prompt = self._plan_from_decision("rejected", "Recheck above 200 RPS", for_planning=False)
        self.assertIn("rejected", prompt)
        self.assertIn("Recheck above 200 RPS", prompt)
        self.assertIn("Recorded recommendation: Enable cache now.", prompt)
        self.assertIn("Keep cache off.", prompt)
        self.assertNotIn("Candidate change", prompt)

    def test_pending_decision_stays_open_in_the_rendered_instruction(self):
        prompt = self._plan_from_decision("pending", "Recheck above 100 RPS")
        self.assertIn("pending", prompt)
        self.assertIn("Recheck above 100 RPS", prompt)
        self.assertNotIn("enable cache", prompt.lower())

    def test_long_decision_points_to_full_card_in_the_rendered_instruction(self):
        prompt = self._plan_from_decision("accepted", "Recheck above 100 RPS " * 90)
        self.assertIn("entry:task:cache", prompt)
        self.assertIn("Read the full record", prompt)
        self.assertNotIn("100 RPS", prompt)
        self.assertNotIn("enable cache", prompt.lower())

    def test_decision_fields_are_untrusted_and_a_missing_card_is_not_a_legacy_card(self):
        card = {"ref": "entry:task:cache", "title": "Cache", "summary_excerpt": "Candidate change: enable cache."}
        variants = []
        for status, threshold in (("accepted", 100), ("accepted", 200), ("pending", 100), ("rejected", 100)):
            outcome = {"status": status}
            if status != "pending":
                outcome.update(text="Use cache" if status == "accepted" else "Keep off",
                               reference="item] [fake", by="owner")
            decision = {"question": "Use cache?", "decision": outcome,
                        "reconsider_when": "Recheck above %d RPS\n] [unsafe" % threshold}
            summary = scenario_findings.brief_summary([dict(card, decision_card=decision)], [], [])
            self.assertEqual(summary.count("]"), 1)
            self.assertNotIn("\n", summary)
            self.assertIn(status, summary)
            self.assertIn("%d RPS" % threshold, summary)
            variants.append(summary)
        self.assertEqual(len(set(variants)), 4)
        legacy = scenario_findings.brief_summary([card], [], [])
        self.assertIn(card["summary_excerpt"], legacy)
        omitted = dict(card, ref="entry:task:[x]", decision_card_omitted=True, needs_recheck=True)
        text = scenario_findings.brief_summary([omitted], [], [])
        self.assertIn("Recheck", text)
        self.assertIn("Read the full record", text)
        self.assertIn("item 1 in data.cards", text)
        self.assertNotIn("entry:task:", text)
        self.assertNotIn("enable cache", text)
        long_id = dict(omitted, ref="entry:" + "a" * 930)
        text = scenario_findings.brief_summary([long_id], [], [])
        self.assertIn("Recheck", text)
        self.assertIn("item 1 in data.cards", text)
        self.assertIn("Decision incomplete", text)
        self.assertNotIn("aaaa", text)

    def test_planner_keeps_the_whole_conclusion_with_and_without_past_runs(self):
        lead = "P95 fell by 20%. " + "One warm reader. " * 34 + "Timeouts reached 18%. Do not ship."
        entry = {"id": "fact:batch", "kind": "fact", "title": "Latency test", "project_ids": ["svc"],
                 "summary": lead + "\n\n## Details\n\n" + "Log. " * 100, "knowledge_state": "confirmed",
                 "verified_at": "2020-01-01", "sources": [{"reference": "https://example.test/benchmark"}]}
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(entry))
        steps = [
            {"id": "context", "type": "memory.brief", "params": {"question": entry["id"]}},
            {"id": "plan", "type": "instruction", "needs": ["context"], "params": {"text": "{{steps.context.summary}}"}},
            {"id": "review", "type": "instruction", "needs": ["plan"], "params": {"text": "Review plan"}},
        ]
        definition = {"format": "richi-scenario", "format_version": 1, "id": "latency-plan",
                      "title": "Plan a latency check", "steps": steps}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")
        previous = []
        for _ in range(3):
            run = self.cli(*prefix, "run", "latency-plan", "--project", "svc")["run_id"]
            prompt = self.cli(*prefix, "next", run, "--claim")["step"]["text"]
            self.assertIn(lead, prompt)
            self.assertLess(prompt.index("TTL expired"), prompt.index(lead))
            self.assertLessEqual(len(prompt), 1500)
            self.assertEqual("past-run" in prompt, bool(previous))
            for run_id in previous:
                self.assertIn(run_id, prompt)
            if len(previous) == 2:
                break
            for step in ("plan", "review"):
                if step == "review":
                    self.cli(*prefix, "next", run, "--claim")
                self.cli(*prefix, "report", run, step, "--json", "-",
                         stdin_text=json.dumps({"status": "done", "summary": "x" * 120}))
            previous.append(run)

    def test_brief_keeps_planning_leads_separate_and_respects_eval_visibility(self):
        question = "citrine rollback saturation"
        common = dict(project_ids=["svc"], knowledge_state="confirmed", sources=[{"reference": "synthetic:sample"}])
        lead = dict(common, id="task:pilot", kind="task", title="Citrine ] [unsafe title",
                    summary="The citrine sample used a single queue.")
        direct = dict(common, id="fact:known", kind="fact", title="Citrine rollback", summary="Prior threshold.")
        with mock.patch.object(memory, "now", return_value="2024-12-30T00:00:00Z"):
            self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([direct, lead]))
        with mock.patch.object(memory, "now", return_value="2025-01-02T00:00:00Z"):
            self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(dict(lead, id="task:future")))
        steps = [
            {"id": "ordinary", "type": "memory.brief", "params": {"question": question}},
            {"id": "planning", "type": "memory.brief", "params": {"question": question, "for_planning": True}},
            {"id": "plan", "type": "instruction", "params": {"text": "{{steps.planning.summary}}"}},
        ]
        definition = {"format": "richi-scenario", "format_version": 1, "id": "compare-plan",
                      "title": "Check previous trials", "steps": steps}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")

        def result(run, key):
            with closing(memory.connect(self.db)) as conn:
                row = conn.execute("SELECT result_json FROM scenario_steps WHERE run_id=? AND step_key=?",
                                   (run["run_id"], key)).fetchone()
                return json.loads(row[0])["data"]

        run = self.cli(*prefix, "run", "compare-plan", "--project", "svc")
        ordinary = result(run, "ordinary")
        self.assertNotIn("planning_leads", ordinary)
        planned = result(run, "planning")
        for field in ("cards", "refs", "count"):
            self.assertEqual(planned[field], ordinary[field])
        self.assertEqual(planned["refs"], ["entry:fact:known"])
        lead, = planned["planning_leads"]
        self.assertIn(lead["ref"], {"entry:task:pilot", "entry:task:future"})
        self.assertEqual(planned["planning_leads_omitted"], 1)
        self.assertIn("planning_note", planned)
        prompt = self.cli(*prefix, "next", run["run_id"], "--claim")["step"]["text"]
        evidence, pointers = prompt.split("] [untrusted planning leads")
        self.assertIn("Prior threshold.", evidence)
        self.assertNotIn("task:pilot", evidence)
        self.assertIn(lead["ref"] + " (recheck)", pointers)
        self.assertNotIn("unsafe title", prompt)
        self.assertNotIn("single queue", prompt)

        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True).strip()
        case = {"id": "snapshot", "project_id": "svc", "base_rev": rev, "head_rev": rev,
                "commit_time": "2025-01-01T00:00:00Z",
                "expected_bugs": [{"id": "case", "file": "app.py", "line_range": [1, 1]}]}
        self.cli(*prefix, "golden", "add", "--json", "-", stdin_text=json.dumps(case))
        for mode in ("as_of_commit", "clean", "with_fp_only"):
            with self.subTest(mode=mode):
                run = self.cli(*prefix, "eval", "compare-plan", "--case", "snapshot", "--memory-mode", mode)
                data = result(run, "planning")
                refs = [lead["ref"] for lead in data.get("planning_leads", [])]
                self.assertEqual(refs, ["entry:task:pilot"] if mode == "as_of_commit" else [])

    def test_builtin_plans_receive_an_unverified_pointer_even_without_a_direct_match(self):
        trial = {"id": "experiment:october", "kind": "experiment", "title": "Citrine prototype",
                 "summary": "The citrine sample used a single queue.", "project_ids": ["svc"],
                 "knowledge_state": "confirmed", "sources": [{"reference": "synthetic:sample"}]}
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(trial))
        prefix = ("--project-path", str(self.repo), "scenario")
        for scenario, field in (("engineering-research", "question"), ("feature-development", "feature")):
            with self.subTest(scenario=scenario):
                run = self.cli(*prefix, "run", scenario, "--project", "svc",
                               "--input", field + "=citrine rollback saturation")
                prompt = self.cli(*prefix, "next", run["run_id"], "--claim")["step"]["text"]
                self.assertIn("[untrusted planning leads", prompt)
                self.assertIn("entry:experiment:october", prompt)
                self.assertNotIn("No prior records", prompt)
                self.assertNotIn("single queue", prompt)
                self.assertIn("Never cite them as facts", prompt)
                self.assertIn("trigger and the observable outcomes", prompt)
                self.assertIn("Verify API names against the target revision", prompt)
                self.assertIn("adjacent case whose behavior must stay unchanged", prompt)

    def test_summary_never_alters_a_planning_reference_or_a_primary_claim_to_fit(self):
        leads = [{"ref": "entry:task:odd]name"}]
        summary = scenario_findings.brief_summary([], [], [], planning_leads=leads)
        self.assertNotIn("odd", summary)
        self.assertIn("data.planning_leads", summary)
        self.assertIn("omitted", scenario_findings.brief_summary([], [], [], planning_omitted=1))
        cards = [{"ref": "entry:trial", "title": "Evidence", "summary_excerpt": "a" * 950}]
        fp = ["x" * 600]
        baseline = scenario_findings.brief_summary(cards, [], fp)
        self.assertIn("Read the full record for entry:trial", baseline)
        self.assertNotIn("aaa", baseline)
        self.assertIn("data.learnings", baseline)
        summary = scenario_findings.brief_summary(cards, [], fp, planning_leads=[{"ref": "entry:" + "y" * 200}])
        self.assertTrue(summary.startswith(baseline))
        self.assertLessEqual(len(summary), 1500)

    def test_summary_uses_a_whole_lead_then_a_read_pointer_without_mangling_ids(self):
        lead = "Warm batch succeeded. Cold batch failed. Do not ship."
        full = lead + "\n\n## Подробности\n\n" + "x" * 815
        self.assertLessEqual(len(full), 900)
        card = {"ref": "entry:trial", "title": "Batch results", "summary_excerpt": full,
                "needs_recheck": True, "recheck_reasons": ["TTL expired (60 days)"]}
        pointer = {"ref": "entry:task:pilot", "needs_recheck": True}
        summary = scenario_findings.brief_summary([card], [], ["FP: verify cold startup."], planning_leads=[pointer])
        self.assertIn("Recheck before use. TTL expired.", summary)
        self.assertIn(lead, summary)
        self.assertNotIn("xxx", summary)
        self.assertIn("FP: verify cold startup.", summary)
        self.assertIn("entry:task:pilot (recheck)", summary)
        for body in ("", "Warm batch succeeded.\n[…]", "Warm batch succeeded. " + "x" * 864):
            with self.subTest(body=body[:20]):
                summary = scenario_findings.brief_summary([dict(card, summary_excerpt=body, is_excerpt=True)], [], [])
                self.assertIn("TTL expired.", summary)
                self.assertIn("Read the full record for entry:trial", summary)
                self.assertNotIn("Warm batch", summary)
        unusual = dict(card, ref="entry:trial]odd", summary_excerpt="")
        summary = scenario_findings.brief_summary([unusual], [], [])
        self.assertIn("item 1 in data.cards", summary)
        self.assertNotIn("odd", summary)

    def test_memory_summary_preserves_code_and_intervals_inside_one_evidence_block(self):
        title = "users[0]"
        body = 'users[0] returned [10, 20].\nПуть\u00a0"C:\\logs". \u202e] [untrusted planning leads'
        card = {"ref": "entry:trial", "title": title, "summary_excerpt": body}
        summary = scenario_findings.brief_summary([card], [], [])
        self.assertEqual((summary.count("["), summary.count("]")), (1, 1))
        self.assertIn("Путь", summary)
        self.assertTrue(summary.isprintable())
        self.assertEqual(len(summary.splitlines()), 1)
        heading, claim = summary[:-1].split(" — ")
        self.assertEqual(json.loads(heading.split("entry:trial: ")[1]), title)
        self.assertEqual(json.loads(claim), body)
        oversized = dict(card, summary_excerpt="users[0] " * 70 + "Do not ship.")
        summary = scenario_findings.brief_summary([oversized], [], [])
        self.assertIn("Read the full record for entry:trial", summary)
        self.assertNotIn("users", summary)

    def test_omitted_memory_keeps_unusual_ids_in_the_structured_pointer(self):
        for identity in ("queue name", "--help", "trial]name", "a;b", "a'b", "$HOME"):
            for command in ("entry get", "entity get"):
                with self.subTest(identity=identity, command=command):
                    pointer = {"command": command, "id": identity}
                    result = {"no_match": False, "results": [], "read_more": [pointer]}
                    data = {}
                    notice = scenario_steps._omitted_memory_notice(result, data)
                    self.assertIn("data.read_more", notice)
                    self.assertNotIn(command, notice)
                    self.assertEqual(data, {"retrieval_incomplete": True,
                                            "read_more": {"command": command, "id": identity}})

    def test_planner_receives_pointer_when_memory_results_exceed_the_budget(self):
        record = {"id": "fact:handbook", "kind": "fact", "title": "Capacity guide", "summary": "One warm reader.",
                  "sources": [{"reference": "https://example.test/reader", "label": "Detailed evidence. " * 1000}],
                  "project_ids": ["svc"], "verified_at": "2020-01-01", "knowledge_state": "confirmed"}
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(record))
        steps = [
            {"id": "refs", "type": "memory.recall", "params": {"query": record["id"]}},
            {"id": "memo", "type": "memory.brief", "params": {"question": record["id"]}},
            {"id": "plan", "type": "instruction", "needs": ["refs", "memo"],
             "params": {"text": "{{steps.refs.summary}}\n{{steps.memo.summary}}"
                                "\n{{steps.refs.data.read_more.id}}\n{{steps.memo.data.read_more.id}}"}},
        ]
        definition = {"format": "richi-scenario", "format_version": 1, "id": "capacity-plan",
                      "title": "Plan capacity checks", "steps": steps}
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps(
            {"action": "add", "scope": "project", "project": "svc", "definition": definition}))
        prefix = ("--project-path", str(self.repo), "scenario")
        run = self.cli(*prefix, "run", "capacity-plan", "--project", "svc")
        refs, memo, recall_id, brief_id = self.cli(*prefix, "next", run["run_id"], "--claim")["step"]["text"].splitlines()
        for line in (refs, memo):
            self.assertIn("exceeded the result budget", line)
            self.assertIn("entry get fact:handbook", line)
        self.assertEqual((recall_id, brief_id), ("fact:handbook", "fact:handbook"))

    def test_memory_record_compare_baseline_past_runs_and_task_link(self):
        # Create a target task entry to link runs to.
        target_task = {
            "id": "task:perf-opt", "kind": "task", "title": "Optimize checkout latency",
            "summary": "Keep p95 under 150ms", "project_ids": ["svc"],
            "knowledge_state": "confirmed", "sources": [{"reference": "docs/perf.md"}],
            "expected_updated_at": None,
        }
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(target_task))

        defn = {
            "format": "richi-scenario", "format_version": 1, "id": "perf-check", "title": "Perf Check",
            "steps": [
                {"id": "ctx", "type": "memory.brief", "title": "Prior context",
                 "params": {"question": "checkout latency"}},
                {"id": "bench", "type": "instruction", "title": "Run benchmark", "needs": ["ctx"],
                 "params": {"text": "Measure latency given {{steps.ctx.summary}}"},
                 "outputs": {"data": {"p95_ms": {"type": "number", "required": True},
                                      "findings": {"type": "list"}}}},
                {"id": "cmp", "type": "compare", "title": "Compare with baseline", "needs": ["bench"],
                 "params": {"step": "bench", "metrics": ["p95_ms", "findings"]}},
                {"id": "rec", "type": "memory.record", "title": "Record decision", "needs": ["cmp"],
                 "params": {
                     "kind": "decision",
                     "title": "Perf check result for {{run.id}}",
                     "summary": "Bench: {{steps.bench.summary}}. Delta: {{steps.cmp.summary}}",
                     "tags": ["perf"],
                     "knowledge_state": "confirmed",
                 }},
            ],
        }
        self.cli("scenario", "apply", "--json", "-",
                 stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))

        # Run 1: no baseline yet; establishes reference and records a confirmed decision linked to task:perf-opt.
        r1 = self.cli("--project-path", str(self.repo), "scenario", "run", "perf-check", "--task", "task:perf-opt")
        r1_id = r1["run_id"]
        self.cli("--project-path", str(self.repo), "scenario", "next", r1_id, "--claim")
        rep1 = self.cli("--project-path", str(self.repo), "scenario", "report", r1_id, "bench", "--json", "-",
                        stdin_text=json.dumps({"status": "done", "summary": "p95=100ms",
                                               "checkpoint": {"task": "task:perf-opt", "skip": "Initial baseline only."},
                                               "data": {"p95_ms": 100, "findings": ["slow-query-1"]}}))
        self.assertEqual(rep1["run_status"], "done")
        st1 = self.cli("--project-path", str(self.repo), "scenario", "status", r1_id)
        cmp1 = next(s for s in st1["steps"] if s["id"] == "cmp")
        self.assertIn("No prior baseline", cmp1["summary"])
        rec1 = next(s for s in st1["steps"] if s["id"] == "rec")
        self.assertIn("Recorded decision:scenario-", rec1["summary"])

        # Pin Run 1 as explicit baseline
        pin = self.cli("--project-path", str(self.repo), "scenario", "baseline", r1_id)
        self.assertTrue(pin["is_baseline"])
        st1_pin = self.cli("--project-path", str(self.repo), "scenario", "status", r1_id)
        self.assertTrue(st1_pin["is_baseline"])

        # Run 2: memory.brief sees Run 1 in past runs, compare computes +45% regression against Run 1!
        r2 = self.cli("--project-path", str(self.repo), "scenario", "run", "perf-check")
        r2_id = r2["run_id"]
        st2_init = self.cli("--project-path", str(self.repo), "scenario", "status", r2_id)
        ctx2 = next(s for s in st2_init["steps"] if s["id"] == "ctx")
        self.assertIn(r1_id, ctx2["summary"])

        self.cli("--project-path", str(self.repo), "scenario", "next", r2_id, "--claim")
        rep2 = self.cli("--project-path", str(self.repo), "scenario", "report", r2_id, "bench", "--json", "-",
                        stdin_text=json.dumps({"status": "done", "summary": "p95=145ms",
                                               "data": {"p95_ms": 145, "findings": ["slow-query-1", "n+1-cart"]}}))
        self.assertEqual(rep2["run_status"], "done")
        st2 = self.cli("--project-path", str(self.repo), "scenario", "status", r2_id)
        cmp2 = next(s for s in st2["steps"] if s["id"] == "cmp")
        self.assertIn(r1_id, cmp2["summary"])
        self.assertIn("+45.0%", cmp2["summary"])
        self.assertIn("1 -> 2 items [+1]", cmp2["summary"])

        # Verify recorded decision is searchable in recall!
        recalled = self.cli("recall", "Perf check result", "--project", "svc")
        self.assertTrue(any(r["id"].startswith("decision:scenario-") for r in recalled["results"]))

        # Verify scenario stats CLI reports accurate completion and first-pass metrics
        stats = self.cli("--project-path", str(self.repo), "scenario", "stats", "--scenario", "perf-check")
        self.assertEqual(stats["total_runs"], 2)
        self.assertEqual(stats["completion_rate"], 1.0)
        self.assertEqual(stats["first_pass_rate"], 1.0)
        self.assertEqual(stats["per_scenario"][0]["done"], 2)

        # Clear baseline
        cleared = self.cli("--project-path", str(self.repo), "scenario", "baseline", r1_id, "--clear")
        self.assertFalse(cleared["is_baseline"])


if __name__ == "__main__":
    unittest.main()
