"""Brief composition contracts on disposable Git repositories and SQLite only."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_git_impact as fixtures

from richi import compact
from richi import git_evidence
from richi import git_impact
from richi import graph
from richi import memory
from richi import recall
from richi import search_index
from richi import task_brief

from cli_environment import cli_environment, isolate_cli


class TaskBriefTests(unittest.TestCase):
    # Reuse fixture construction, not its unrelated impact test methods.
    setUp = fixtures.GitImpactTests.setUp
    git = fixtures.GitImpactTests.git
    commit = fixtures.GitImpactTests.commit
    anchor = fixtures.GitImpactTests.anchor
    entry = fixtures.GitImpactTests.entry
    change = fixtures.GitImpactTests.change

    def args(self, **changes):
        values = dict(query="needleword", project=None, base=None, target=None,
                      worktree=False, repo=None, limit=8, max_chars=16000,
                      include_hypotheses=False, include_superseded=False)
        values.update(changes)
        return SimpleNamespace(**values)

    def brief(self, **changes):
        conn = memory.connect(self.db, readonly=True)
        try:
            with memory.transaction(conn, write=False):
                return task_brief.brief(conn, self.args(**changes), memory, self.db)
        finally:
            conn.close()

    def cli(self, *args, ok=True, compact_json=False):
        options = ["--compact-json"] if compact_json else []
        result = subprocess.run([sys.executable, "-B", "-m", "richi",
                                 "--db", str(self.db), *options, "brief", *args],
                                capture_output=True, text=True, timeout=30, env=cli_environment(self.db.parent))
        if ok:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(result.stderr, "")
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def edge(self, identity, source, target, **changes):
        value = dict(id=identity, from_ref=source, to_ref=target, kind="informs",
                     description="Historical observation informs this task.",
                     sources=[{"reference": "https://example.invalid/evidence/" + identity}],
                     knowledge_state="confirmed", verified_at="2026-10-01")
        value.update(changes)
        return graph.put(self.conn, value, "edge", memory)

    def entity(self, identity, **changes):
        value = dict(id=identity, kind="concept", title="Meaning " + identity,
                     summary="A scoped definition with a separate contract.",
                     sources=[{"reference": "https://example.invalid/definition/" + identity}],
                     knowledge_state="confirmed", aliases=["Y"], verified_at="2026-10-01")
        value.update(changes)
        return graph.put(self.conn, value, "entity", memory)

    @staticmethod
    def by_ref(value):
        return {card["ref"]: card for card in value["results"]}

    def assert_budget(self, value, maximum):
        size = len(compact.rendered(value))
        self.assertLessEqual(size, maximum)
        self.assertEqual(value["budget"]["max_chars"], maximum)
        self.assertEqual(value["budget"]["output_chars"], size)

    def assert_connection_integrity(self, value):
        cards = self.by_ref(value)
        for card in cards.values():
            if "explicit_relation" in card["selected_by"]:
                self.assertTrue(card["connections"], card["ref"])
            for connection in card["connections"]:
                anchor = connection["anchor_ref"]
                self.assertIn(anchor, cards)
                self.assertEqual({connection["from_ref"], connection["to_ref"]},
                                 {card["ref"], anchor})
                self.assertTrue(connection["sources"])
                self.assertEqual(connection["origin"], "explicit")
                self.assertEqual(connection["read_more"],
                                 {"command": "edge get", "id": connection["ref"][5:]})
                family, identity = anchor.split(":", 1)
                self.assertEqual(connection["anchor_read_more"],
                                 {"command": family + " get", "id": identity})

    def test_query_only_preserves_recall_selection_and_never_calls_git(self):
        self.entry("seed", sources=[], aliases=["needleword"])
        self.entry("second", sources=[], title="needleword historical result")
        self.entry("neighbor", sources=[], title="Different topic")
        self.edge("connection", "entry:neighbor", "entry:seed")
        expected = recall.recall(self.conn, self.args(), memory)
        with patch.object(git_impact, "impact", side_effect=AssertionError("unexpected impact")), \
             patch.object(git_evidence, "_git", side_effect=AssertionError("unexpected Git")):
            actual = self.brief()
        self.assertEqual([c["ref"] for c in actual["results"]],
                         [c["ref"] for c in expected["results"]])
        for card in actual["results"]:
            original = next(c for c in expected["results"] if c["ref"] == card["ref"])
            self.assertEqual(card["query_match_reasons"], original["match_reasons"])
        self.assertFalse(actual["coverage"]["changes"]["requested"])
        self.assert_connection_integrity(actual)

    def test_historical_results_stay_labelled_under_budget_and_after_git_checks(self):
        source = self.anchor()
        for i in range(6):
            self.entry("trial-%d" % i, title="needleword trial %d" % i, sources=[source],
                       summary="One reader observed 17 ms.", verified_at="2020-01-01")
        args = dict(project="repo", max_chars=5000)
        checked = self.brief(check_sources=True, **args)
        self.assertGreater(checked["source_check_coverage"]["checked"], 0)
        for result in (recall.recall(self.conn, self.args(**args), memory), self.brief(**args), checked):
            self.assert_budget(result, args["max_chars"])
            self.assertTrue(result["truncated"])
            self.assertTrue(result["results"])
            for card in result["results"]:
                self.assertEqual(card["freshness"]["class"], "historical")
                self.assertEqual(card["freshness"]["status"], "exempt")

    def test_exact_jira_query_does_not_loosen_guard_or_expand_membership(self):
        self.entry("task:DEMO-42", sources=[], jira_key="DEMO-42")
        self.entry("neighbor", sources=[])
        self.edge("related", "entry:neighbor", "entry:task:DEMO-42")
        actual = self.brief(query="DEMO-42", project="repo")
        self.assertEqual(set(self.by_ref(actual)), {"entry:task:DEMO-42"})
        unknown = self.brief(query="DEMO-424242", project="repo")
        self.assertTrue(unknown["no_match"])
        self.assertEqual(unknown["results"], [])

    def test_planning_suggests_a_body_match_without_claiming_an_answer(self):
        self.entry("retry", title="Legacy replay", summary="Citrine drops retries. We traced Citrine too.",
                   work_state=None, sources=[], verified_at="2019-01-01")
        query = "Citrine timeout rollback"
        plain = self.brief(query=query)
        self.assertNotIn("planning_leads", plain)
        raw = self.cli(query, "--for-planning", "--max-chars", "4000")
        plan = json.loads(raw.stdout)
        self.assert_budget(plan, 4000)
        self.assertTrue(plan["no_match"])
        self.assertEqual(plan["results"], [])
        self.assertEqual(plan["candidate_count"], 0)
        self.assertEqual(plan["coverage"], plain["coverage"])
        self.assertIn("Unverified", plan["planning_note"])
        lead, = plan["planning_leads"]
        self.assertEqual(lead["matched_terms"], ["citrine"])
        self.assertEqual(lead["unmatched_terms"], ["timeout", "rollback"])
        self.assertEqual(lead["read_more"], {"command": "entry get", "id": "retry"})
        self.assertTrue(lead["needs_recheck"])
        self.assertTrue(lead["recheck_reasons"])
        self.assertEqual(lead["verified_at"], "2019-01-01")
        self.assertNotIn("summary_excerpt", lead)
        self.assertNotIn("measurements", lead)

    def test_planning_keeps_direct_evidence_and_respects_scope_and_dates(self):
        self.entry("direct", title="Citrine timeout", sources=[])
        for key in ("inside", "outside", "possible", "old"):
            self.entry(key, title="Citrine", summary="Citrine serialization.",
                       projects=[] if key == "outside" else ["repo"], sources=[],
                       state={"possible": "hypothesis", "old": "superseded"}.get(key, "confirmed"))
        args = dict(query="Citrine timeout rollback", project="repo", check_sources=True,
                    include_hypotheses=True, include_superseded=True)
        plain = self.brief(**args)
        plan = self.brief(for_planning=True, **args)
        self.assertEqual([x["ref"] for x in plan["results"]], ["entry:direct"])
        self.assertEqual([x["ref"] for x in plan["planning_leads"]], ["entry:inside"])
        self.assertEqual(plan["planning_leads"][0]["project_ids"], ["repo"])
        for key in plain.keys() - {"budget"}:
            self.assertEqual(plain[key], plan[key], key)
        historical = self.brief(query=args["query"], for_planning=True,
                                max_edge_updated_at="2001-01-01T00:00:00Z")
        self.assertFalse(historical.get("planning_leads"))
        scoped = self.brief(query=args["query"], for_planning=True, where="kind = 'task'")
        self.assertFalse(scoped.get("planning_leads"))

    def test_planning_skips_incidental_matches_and_protected_lookups(self):
        self.entry("prefix", title="cacheline", summary="cacheline cacheline", sources=[])
        self.entry("tag", tags=["cache"], sources=[])
        self.entry("number", title="500", summary="500 500", sources=[])
        self.entry("once", title="One cache", sources=[])
        self.entry("time", title="After restart", summary="Сразу после запуска. Notices after delivery.", sources=[])
        for query in ("cache flush migration", "500 rollback retry", "what should we do", "size after upload"):
            self.assertFalse(self.brief(for_planning=True, query=query).get("planning_leads"), query)
        self.entry("near", title="cache", summary="cache replays", sources=[])
        self.entry("task:DEMO-32", jira_key="DEMO-32", aliases=["cache flush migration"], sources=[])
        for query in ("cache flush migration", "DEMO-33 cache rollback retry", "DEMO-32 cache rollback retry"):
            self.assertFalse(self.brief(for_planning=True, query=query).get("planning_leads"), query)

    def test_planning_checks_symbol_parts_and_skips_source_lookups(self):
        self.entry("coded", title="Value conversion", summary="codec.Sequence has an __item_copy__ override.", sources=[])
        self.entry("other", title="codec.Sequence", summary="codec.Sequence has another override.", sources=[])
        query = "modify codec.Sequence.__item_copy__ for invalid arguments"
        plan = self.brief(for_planning=True, query=query)
        self.assertEqual([x["ref"] for x in plan["planning_leads"]], ["entry:coded"])
        simple = self.brief(for_planning=True, query="codec.Sequence rollback saturation")
        self.assertEqual([x["ref"] for x in simple["planning_leads"]], ["entry:other"])
        self.assertFalse(self.brief(for_planning=True, query="codec.Sequence file.py conversion failure").get("planning_leads"))

    def test_planning_uses_russian_terms_and_ignores_temporal_words(self):
        self.entry("russian", title="Отказ после повтора", summary="Пришёл отказ после повтора.", sources=[])
        for query in ("пакеты после обновления", "пакеты ПОСЛЕ обновления"):
            self.assertFalse(self.brief(for_planning=True, query=query).get("planning_leads"))
        plan = self.brief(for_planning=True, query="отказ брокера при подключении")
        self.assertEqual([x["ref"] for x in plan["planning_leads"]], ["entry:russian"])
        inflected = self.brief(for_planning=True, query="отказы брокера при подключении")
        self.assertEqual([x["ref"] for x in inflected.get("planning_leads", [])], ["entry:russian"])

    def test_historical_coverage_and_routing_ignore_newer_records(self):
        cutoff = "2024-01-01T00:00:00Z"
        with patch.object(memory, "now", return_value=cutoff):
            self.entry("early", title="Citrine", summary="Citrine replay.", sources=[], verified_at="2023-12-01")
            self.entry("format", title="probe-42 payload", sources=[], verified_at="2023-12-01")
        opts = dict(max_edge_updated_at=cutoff, for_planning=True)
        query = "citrine rollback saturation"
        before = self.brief(query=query, **opts)
        routed = self.brief(query="probe-42", **opts)
        self.assertTrue(before["no_match"])
        self.assertEqual(before["planning_leads"][0]["ref"], "entry:early")
        self.assertEqual([c["ref"] for c in routed["results"]], ["entry:format"])
        with patch.object(memory, "now", return_value="2024-01-01T00:00:00.000001Z"):
            for i in range(20):
                self.entry("later-%s" % i, title="rollback saturation", sources=[],
                           jira_key="PROBE-32" if i == 0 else None)
        self.assertEqual(before, self.brief(query=query, **opts))
        self.assertEqual(routed, self.brief(query="probe-42", **opts))

    def test_planning_leads_never_displace_evidence_or_duplicate_a_diff_hit(self):
        self.entry("changed", title="citrine", summary="citrine recovery")
        self.change()
        for index in range(7):
            self.entry("similar-%d" % index, title="citrine", summary="citrine retries", sources=[])
        args = dict(query="citrine timeout rollback", project="repo", base=self.base)
        for size in (4000, 4800, 16000):
            plain = self.brief(max_chars=size, **args)
            plan = self.brief(for_planning=True, max_chars=size, **args)
            self.assert_budget(plan, size)
            self.assertEqual(plan["results"], plain["results"])
            if plain["budget"]["omitted_results"]:
                self.assertFalse(plan.get("planning_leads"))
            else:
                self.assertIn("entry:changed", self.by_ref(plan))
            refs = [row["ref"] for row in plan.get("planning_leads", [])]
            self.assertNotIn("entry:changed", refs)
            self.assertLessEqual(len(refs), 1)
            if size == 16000:
                self.assertEqual(len(refs), 1)
            if "planning_leads" in plan:
                self.assertEqual(plan["planning_leads_omitted"], 7 - len(refs))

    def test_budget_reduces_details_before_dropping_whole_leads_or_citations(self):
        lead = "Warm batch completed in 17 ms. Cold batches failed. Hold the release."
        full = lead + "\n\n## Details\n\n" + "One reader on staging. " * 30 + "End."
        for i in range(2):
            citation = {"reference": "https://example.invalid/" + "a" * 500 + str(i)}
            self.entry("sample-%d" % i, title="needleword warm trial %d" % i, summary=full, sources=[citation])
        for checked in (False, True):
            args = dict(query="needleword", project="repo", check_sources=checked)
            ample = self.brief(**args)
            self.assertEqual([card["summary_excerpt"] for card in ample["results"]], [full, full])
            maximum = ample["budget"]["output_chars"] - 10
            bounded = self.brief(**args, max_chars=maximum)
            self.assert_budget(bounded, maximum)
            self.assertEqual([card["summary_excerpt"] for card in bounded["results"]], [full, lead])
            for card, original in zip(bounded["results"], ample["results"]):
                for field in ("ref", "read_more", "sources", "source_checks"):
                    self.assertEqual(card.get(field), original.get(field))
                self.assertEqual(card["is_excerpt"], card["summary_excerpt"] != full)
                self.assertEqual("excerpt_note" in card, card["is_excerpt"])

    def test_oversized_authored_lead_keeps_only_the_citation_and_read_path(self):
        lead = "P95 fell by 20%. " + "One reader on staging. " * 40 + "Do not ship."
        source = {"reference": "https://example.invalid/batch.tsv"}
        self.entry("trial", summary=lead + "\n\n## Details\n\nTimings.", sources=[source])
        result = self.brief(query="trial", max_chars=16000)
        card, = result["results"]
        self.assertEqual(card["summary_excerpt"], "")
        self.assertTrue(card["is_excerpt"])
        self.assertEqual(card["sources"], [source])
        self.assertEqual(card["read_more"], {"command": "entry get", "id": "trial"})

    def test_authored_conclusion_survives_budget_and_source_checks_as_one_claim(self):
        lead = ("The batch completed in 17 ms for 400 warm requests from one reader. "
                "The estimate includes queueing and the final acknowledgement. "
                "The old and new implementations used identical payloads and shared the same host. "
                "The run began after the worker had consumed the initial batch and reached steady state. "
                "The clock started when the client sent the request and stopped when the same client received "
                "a complete response. Only one reader was active throughout the trial. "
                "Results exclude startup time and do not establish peak throughput.")
        citation = {"reference": "https://example.invalid/replay.csv", "locator": "rows 2-401"}
        sample = {"metric": "latency p95", "value": "17", "unit": "ms",
                  "sample": "400 warm requests from one reader"}
        for i in range(8):
            self.entry("sample-%d" % i, title="needleword warm trial %d" % i,
                       summary=lead + "\n\n## Details\n\n" + "Archived observations. " * 100,
                       sources=[dict(citation, measurements=[sample])])
        for checked in (False, True):
            result = self.brief(query="needleword", project="repo", max_chars=8000, check_sources=checked)
            self.assert_budget(result, 8000)
            self.assertEqual(result["coverage"]["query"]["shortlist_count"], 8)
            self.assertTrue(result["results"])
            self.assertEqual(result["results"][0]["summary_excerpt"], lead)
            for card in result["results"]:
                self.assertIn(card["summary_excerpt"], (lead, ""))
                self.assertTrue(card["is_excerpt"])
                self.assertEqual(card["read_more"], {"command": "entry get", "id": card["id"]})
                self.assertEqual(card["measurements"][0], dict(sample, source_index=1, source=citation))

    def test_compact_cli_keeps_the_lead_before_detailed_measurements(self):
        lead = ("На стенде измерили задержку при повторной отправке одной партии. "
                "В исходном варианте p95 составил 14 мс, с повтором 17 мс на тех же 400 запросах. "
                "Время включает ожидание свободного обработчика и подтверждение доставки. "
                "Проверяли только прогретое соединение. Для холодного старта оценка неизвестна.")
        details = "\n\n## Подробности\n\n### Ограничения\n\n" + "Условия эксперимента. " * 45
        sources = [{
            "reference": "https://example.test/" + "a" * 140 + "/" + str(i),
            "measurements": [{"metric": "p95", "value": str(ms), "unit": "ms",
                              "sample": "400 warm requests in trial %d" % i} for ms in (14, 17)]
        } for i in range(5)]
        self.entry("experiment:warm", summary=lead + details, sources=sources)
        result = self.cli("experiment:warm", "--max-chars", "4000", compact_json=True)
        self.assertLessEqual(len(result.stdout), 4000)
        card, = json.loads(result.stdout)["results"]
        self.assertEqual(card["summary_excerpt"], lead)
        self.assertGreater(card["measurements_omitted"], 0)
        self.assertTrue(card["measurements"])
        self.assertEqual(card["read_more"]["id"], "experiment:warm")

    def test_authored_lead_does_not_evict_a_source_that_fits_without_optional_prose(self):
        lead = ("At 400 requests the primary batch completed in 17 ms. "
                "Warm samples use one reader, the same queues and the same route. " * 6).strip()
        self.entry("primary", aliases=["needleword"], summary=lead + "\n\n## Details\n\n" + "Saved evidence. " * 90,
                   sources=[{"reference": "https://example.invalid/batch", "locator": "table 2"}])
        for i in range(7):
            self.entry("related-%d" % i, title="needleword comparison %d" % i,
                       summary="Another run used a different queue. " * 13 + "This sample has no fallback.",
                       sources=[{"reference": "https://example.invalid/study-%d" % i}])
        expected = self.brief(query="needleword", project="repo", max_chars=50000)
        actual = self.brief(query="needleword", project="repo", max_chars=11400)
        self.assert_budget(actual, 11400)
        self.assertEqual(len(expected["results"]), 8)
        self.assertEqual(actual["results"][0]["summary_excerpt"], lead)
        for key in ("ref", "read_more", "sources"):
            self.assertEqual([c[key] for c in actual["results"]], [c[key] for c in expected["results"]])
        self.assertTrue(any(c["is_excerpt"] and not c["summary_excerpt"] for c in actual["results"][1:]))
        self.assertTrue(any(c["summary_excerpt"] for c in actual["results"][1:]))

    def test_minimum_budget_keeps_citation_and_read_more_when_authored_lead_cannot_fit(self):
        lead = ("The measured upper bound covers one reader and excludes the initial handshake. " * 8).strip()
        citation = {"reference": "https://example.invalid/" + "s" * 1700}
        self.entry("REPORT-17", jira_key="REPORT-17", sources=[citation],
                   summary=lead + "\n\n## Подробности\n\n" + "Archived observations. " * 100)
        actual = self.brief(query="REPORT-17", max_chars=4000)
        self.assert_budget(actual, 4000)
        self.assertFalse(actual["no_match"])
        card, = actual["results"]
        self.assertTrue(card["is_excerpt"])
        self.assertEqual(card["summary_excerpt"], "")
        self.assertEqual(card["sources"], [citation])
        self.assertEqual(card["read_more"], {"command": "entry get", "id": "REPORT-17"})

    def test_measurements_keep_calculation_unit_and_sample_at_minimum_budget(self):
        early = {"reference": "https://example.invalid/study", "observed_at": "2026-04-03"}
        citation = {"reference": "https://example.invalid/final.csv", "observed_at": "2026-04-18",
                    "locator": "table 4, paired trial"}
        row = {"metric": "Requests before deadline", "value": "87 → 92",
               "unit": "completed RPCs", "sample": "100 per mode, OFF then ON"}
        other = dict(row, metric="Other samples", sample="remaining group", value="37")
        sources = [early] + [{"reference": "test://notes/%d" % i} for i in range(94)]
        sources.append(dict(citation, measurements=[other] * 10 + [row]))
        self.entry("experiment", sources=sources, jira_key="DEMO-73",
                   summary="Paired production trial. " * 300)
        for maximum in (4000, 16000):
            actual = self.brief(query="DEMO-73 deadline", max_chars=maximum)
            self.assert_budget(actual, maximum)
            card = actual["results"][0]
            self.assertEqual(card["sources_scope"], "record")
            self.assertEqual(card["measurements"][0], dict(row, source_index=96, source=citation))
            self.assertGreater(card["measurements_omitted"], 0)
            self.assertEqual(len(card["measurements"]) + card["measurements_omitted"], 11)
            for measurement in card["measurements"]:
                self.assertIn(measurement["sample"], [row["sample"], other["sample"]])
                self.assertEqual(measurement["source"], citation)
        legacy = self.entry("legacy", sources=[early], jira_key="DEMO-74")
        self.assertEqual(legacy["status"], "created")
        self.assertNotIn("measurements", self.brief(query="DEMO-74")["results"][0])

    def test_oversized_calculation_reference_keeps_the_next_complete_measurement(self):
        row = {"metric": "Median latency", "value": "12.40", "unit": "ms", "sample": "50 paired trials"}
        large = {"reference": "https://example.invalid/" + "segment/" * 600, "measurements": [row]}
        small = {"reference": "https://example.invalid/table", "measurements": [dict(row, value="15.70")]}
        self.entry("trial", sources=[large, small], jira_key="DEMO-77")
        actual = self.brief(query="DEMO-77", max_chars=4000)
        self.assert_budget(actual, 4000)
        card = actual["results"][0]
        self.assertEqual(card["measurements_omitted"], 1)
        self.assertEqual(card["measurements"], [dict(small["measurements"][0], source_index=2,
                                                     source={"reference": small["reference"]})])

    def test_incomplete_measurement_fails_before_replacing_original(self):
        self.entry("trial", sources=[{"reference": "test://prior"}])
        for sample in ("", 100, None):
            row = {"metric": "latency", "value": "12.40", "unit": "ms", "sample": sample}
            with self.assertRaisesRegex(memory.MemoryError, "measurement.sample"):
                self.entry("trial", sources=[{"reference": "test://calculation", "measurements": [row]}])
        self.assertEqual(memory.entry_get(self.conn, "trial")["sources"], [{"reference": "test://prior"}])

    def test_combined_deduplicates_and_preserves_exact_endpoint_source_index(self):
        source = self.anchor()
        self.entry("seed", sources=[{"reference": "https://example.invalid/report"}, source],
                   aliases=["needleword"], work_state="merged")
        self.change()
        actual = self.brief(project="repo", base=self.base, target="HEAD")
        self.assertEqual(len(actual["results"]), 1)
        card = actual["results"][0]
        self.assertEqual(card["selected_by"], ["query", "code_change"])
        self.assertEqual(card["work_state"], "merged")
        self.assertEqual(card["sources"][1], source)
        match = card["matches"][0]
        self.assertEqual(match["source_index"], 2)
        self.assertEqual(match["reference"], source["reference"])
        self.assertEqual(match["captured_commit"], self.base)
        self.assertEqual(match["changed_paths"], ["code.txt"])
        self.assertEqual(actual["comparison"]["base_commit"], self.base)
        self.assertEqual(actual["comparison"]["target_commit"], self.git("rev-parse", "HEAD").strip())
        self.assert_budget(actual, 16000)

    def test_code_seed_adds_sourced_one_hop_but_no_second_hop_or_membership(self):
        self.entry("seed")
        for identity in ("reverse", "forward", "second-hop", "member-only", "unbacked"):
            self.entry(identity, sources=[])
        self.edge("reverse-proof", "entry:reverse", "entry:seed")
        self.edge("forward-proof", "entry:seed", "entry:forward")
        self.edge("second-proof", "entry:forward", "entry:second-hop")
        self.edge("unbacked-proof", "entry:seed", "entry:unbacked", sources=[], knowledge_state="hypothesis")
        self.change()
        actual = self.brief(query="absentneedle", project="repo", base=self.base, include_hypotheses=True)
        self.assertEqual(set(self.by_ref(actual)), {"entry:seed", "entry:reverse", "entry:forward"})
        reverse = self.by_ref(actual)["entry:reverse"]
        self.assertEqual(reverse["selected_by"], ["explicit_relation"])
        self.assertEqual(reverse["connections"][0]["from_ref"], "entry:reverse")
        self.assertEqual(reverse["connections"][0]["to_ref"], "entry:seed")
        self.assertEqual(actual["coverage"]["relations"]["depth"], 1)
        self.assertEqual(actual["coverage"]["relations"]["code_seed_count"], 1)
        self.assert_connection_integrity(actual)

    def test_knowledge_state_flags_apply_to_query_and_code_channels(self):
        source = self.anchor()
        for state in ("confirmed", "hypothesis", "superseded"):
            self.entry(state, sources=[source], state=state, aliases=["needleword"])
        self.change()
        default = self.brief(project="repo", base=self.base)
        self.assertEqual(set(self.by_ref(default)), {"entry:confirmed"})
        expanded = self.brief(project="repo", base=self.base,
                              include_hypotheses=True, include_superseded=True)
        self.assertEqual(set(self.by_ref(expanded)), {"entry:confirmed", "entry:hypothesis", "entry:superseded"})
        for card in expanded["results"]:
            self.assertEqual(card["selected_by"], ["query", "code_change"])
            self.assertEqual(card["knowledge_state"], card["id"])
            if card["knowledge_state"] != "confirmed":
                self.assertTrue(card["state_note"])

    def test_edge_and_neighbor_states_both_control_relation_expansion(self):
        self.entry("seed")
        self.entry("hyp-node", sources=[], state="hypothesis")
        self.entry("hyp-edge", sources=[])
        self.edge("confirmed-link", "entry:seed", "entry:hyp-node")
        self.edge("hyp-link", "entry:seed", "entry:hyp-edge", knowledge_state="hypothesis")
        self.change()
        default = self.brief(query="absentneedle", project="repo", base=self.base)
        self.assertEqual(set(self.by_ref(default)), {"entry:seed"})
        expanded = self.brief(query="absentneedle", project="repo", base=self.base, include_hypotheses=True)
        self.assertEqual(set(self.by_ref(expanded)), {"entry:seed", "entry:hyp-node", "entry:hyp-edge"})
        self.assert_connection_integrity(expanded)

    def test_measurement_ranking_boosts_either_project_endpoint(self):
        memory.project_put(self.conn, {"id": "other", "name": "Other"})
        self.entry("trial", sources=[], projects=[])
        for identity, source, target, value in (
                ("a-other", "project:other", "entry:trial", "17"),
                ("z-local", "entry:trial", "project:repo", "43")):
            row = {"metric": "Bandwidth", "value": value, "unit": "Mbps", "sample": "10 trials"}
            self.edge(identity, source, target, sources=[{"reference": "test://" + identity, "measurements": [row]}])

        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for project, local, other, value in (("repo", "z-local", "a-other", "43"),
                                                 ("other", "a-other", "z-local", "17")):
                with self.subTest(indexed=indexed, project=project):
                    first, = self.brief(query="Bandwidth", project=project, limit=1)["results"]
                    self.assertEqual(first["ref"], "edge:" + local)
                    self.assertEqual(first["measurements"][0]["value"], value)
                    self.assertIn("explicit_project_link", first["query_match_reasons"])
                    cards = self.brief(query="Bandwidth", project=project, limit=2)["results"]
                    self.assertEqual([card["id"] for card in cards], [local, other])
                    self.assertNotIn("explicit_project_link", cards[1]["query_match_reasons"])

    def test_ambiguous_concepts_keep_unreturned_scopes_under_limit(self):
        memory.project_put(self.conn, {"id": "other", "name": "Other"})
        self.entity("first")
        self.entity("second")
        self.edge("first-scope", "entity:first", "project:repo", kind="used_in")
        self.edge("second-scope", "entity:second", "project:other", kind="used_in")
        actual = self.brief(query="Что такое Y?", project="repo", limit=1)
        self.assertEqual(actual["results"][0]["ref"], "entity:first")
        self.assertEqual(actual["results"][0]["project_ids"], ["repo"])
        self.assertTrue(actual["ambiguity"]["detected"])
        self.assertEqual(actual["ambiguity"]["concept_count"], 2)
        alternatives = {c["ref"]: c["project_ids"] for c in actual["ambiguity"]["candidates"]}
        self.assertEqual(alternatives, {"entity:first": ["repo"], "entity:second": ["other"]})

    def test_budget_omission_retains_ambiguity_and_is_not_no_match(self):
        huge = {"reference": "https://example.invalid/" + "long-evidence/" * 600}
        self.entity("first", sources=[huge])
        self.entity("second", sources=[huge])
        process = self.cli("Что такое Y?", "--max-chars", "4000")
        actual = json.loads(process.stdout)
        self.assert_budget(actual, 4000)
        self.assertEqual(len(process.stdout), actual["budget"]["output_chars"])
        self.assertFalse(actual["no_match"])
        self.assertTrue(actual["ambiguity"]["detected"])
        self.assertEqual(actual["ambiguity"]["concept_count"], 2)
        self.assertEqual(actual["results"], [])
        self.assertEqual(actual["budget"]["omitted_results"], 2)

    def test_budget_keeps_connections_atomic_or_omits_card_honestly(self):
        self.entry("seed", aliases=["needleword"])
        self.entry("context", sources=[], summary="Историческое наблюдение. Ограничение: не каузальный AB-тест.")
        self.edge("proof", "entry:context", "entry:seed", sources=[
            {"reference": "https://example.invalid/evidence/" + "segment/" * 150},
            {"reference": "https://example.invalid/another"}])
        self.change()
        for maximum in (4000, 8000, 16000):
            with self.subTest(max_chars=maximum):
                actual = self.brief(project="repo", base=self.base, max_chars=maximum)
                self.assert_budget(actual, maximum)
                self.assertFalse(actual["no_match"])
                self.assert_connection_integrity(actual)
                if "entry:context" not in self.by_ref(actual):
                    self.assertTrue(actual["truncated"])
                    self.assertGreater(actual["budget"]["omitted_results"] + actual["selection_omitted"], 0)

    def test_minimum_budget_preserves_cross_project_alias_evidence_and_expired_ttl(self):
        fixture_path = Path(__file__).resolve().parents[1] / "evals" / "recall_cases.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        for project in fixture["project"]:
            memory.project_put(self.conn, project)
        for entry in fixture["entry"]:
            memory.entry_put(self.conn, entry)
        for family in ("entity", "edge"):
            for record in fixture[family]:
                graph.put(self.conn, record, family, memory)
        case = next(c for c in fixture["cases"] if c["id"] == "alias-and-cross-project-link")
        result = self.brief(query=case["query"], project=case["project"], max_chars=4000)
        cards = self.by_ref(result)
        self.assertEqual(list(cards), case["expected_refs"])
        linked = cards["entry:fact:budget"]
        self.assertTrue(linked["needs_recheck"])
        self.assertTrue(any("TTL expired" in reason for reason in linked["recheck_reasons"]))
        self.assertTrue(linked["sources"])
        self.assert_connection_integrity(result)
        self.assert_budget(result, 4000)

    def test_mixed_relation_and_code_origins_require_witness_for_each_retained_origin(self):
        self.entry("query-seed", sources=[], aliases=["needleword"])
        self.entry("code-and-related")
        self.edge("mixed-proof", "entry:query-seed", "entry:code-and-related")
        self.change()
        full = self.brief(project="repo", base=self.base, max_chars=100000)
        self.assertEqual(set(self.by_ref(full)["entry:code-and-related"]["selected_by"]),
                         {"explicit_relation", "code_change"})
        self.assert_connection_integrity(full)
        for maximum in (4000, 5500, 7000):
            with self.subTest(max_chars=maximum):
                actual = self.brief(project="repo", base=self.base, max_chars=maximum)
                self.assert_budget(actual, maximum)
                self.assertFalse(actual["no_match"])
                self.assert_connection_integrity(actual)
                card = self.by_ref(actual).get("entry:code-and-related")
                if card and "code_change" in card["selected_by"]:
                    self.assertTrue(card["matches"])
                if card and not card["connections"]:
                    self.assertNotIn("explicit_relation", card["selected_by"])
                    self.assertGreater(card["connections_omitted"], 0)

    def test_freed_budget_restores_related_qualification_before_leaving_unused_space(self):
        self.entry("seed", aliases=["needleword"])
        self.entry("incidental", title="needleword incidental mention", sources=[
            {"reference": "https://example.invalid/" + "large-source/" * 700}])
        summary = ("Historical before/after reported lower tail latency. " +
                   "The measured interval was a production window with observations captured before and after rollout; " * 3 +
                   "Limitation: these service-wide panels had no AB cohort split, so this is correlation, not a controlled causal estimate.")
        self.entry("context", sources=[], summary=summary)
        self.edge("qualification-proof", "entry:context", "entry:seed")
        self.change()
        actual = self.brief(project="repo", base=self.base, max_chars=8000)
        cards = self.by_ref(actual)
        self.assertEqual(set(cards), {"entry:seed", "entry:context"})
        self.assertEqual(cards["entry:context"]["summary_excerpt"], summary)
        self.assertFalse(cards["entry:context"]["is_excerpt"])
        self.assertIn("not a controlled causal estimate", cards["entry:context"]["summary_excerpt"])
        self.assert_connection_integrity(actual)
        self.assert_budget(actual, 8000)

    def test_unknown_code_coverage_is_not_false_no_match(self):
        self.entry("legacy", sources=[{"reference": "git:" + self.base}], projects=[])
        self.change()
        actual = self.brief(query="absentneedle", project="repo", base=self.base)
        self.assertEqual(actual["results"], [])
        self.assertFalse(actual["coverage_complete"])
        self.assertFalse(actual["coverage"]["changes"]["complete"])
        self.assertEqual(actual["coverage"]["changes"]["unscoped_legacy_sources"], 1)
        self.assertFalse(actual["no_match"])
        self.assertTrue(actual["truncated"])

    def test_current_status_warning_also_applies_to_code_and_related_cards(self):
        self.entry("seed", work_state="merged")
        self.entry("context", sources=[])
        self.edge("current-proof", "entry:context", "entry:seed")
        self.change()
        actual = self.brief(query="Что известно сейчас?", project="repo", base=self.base)
        self.assertEqual(set(self.by_ref(actual)), {"entry:seed", "entry:context"})
        for card in actual["results"]:
            self.assertTrue(card["needs_recheck"])
            self.assertTrue(card["recheck_reasons"])
        self.assertEqual(self.by_ref(actual)["entry:seed"]["work_state"], "merged")

    def test_nested_connection_description_omission_sets_top_level_truncated(self):
        self.entry("seed")
        self.entry("context", sources=[])
        self.edge("long-proof", "entry:context", "entry:seed", description="Historical evidence. " * 50)
        self.change()
        actual = self.brief(query="absentneedle", project="repo", base=self.base, max_chars=100000)
        connection = self.by_ref(actual)["entry:context"]["connections"][0]
        self.assertTrue(connection["description_is_excerpt"])
        self.assertTrue(actual["truncated"])
        self.assertEqual(actual["budget"]["omitted_results"], 0)
        self.assertEqual(actual["selection_omitted"], 0)

    def test_nested_connection_source_omission_sets_top_level_truncated(self):
        self.entry("seed")
        self.entry("context", sources=[])
        self.edge("many-proof", "entry:context", "entry:seed", sources=[
            {"reference": "https://example.invalid/proof/" + str(i)} for i in range(3)])
        self.change()
        actual = self.brief(query="absentneedle", project="repo", base=self.base, max_chars=100000)
        connection = self.by_ref(actual)["entry:context"]["connections"][0]
        self.assertEqual(connection["sources_omitted"], 1)
        self.assertTrue(actual["truncated"])
        self.assertEqual(actual["budget"]["omitted_results"], 0)
        self.assertEqual(actual["selection_omitted"], 0)

    def test_nested_code_path_omission_sets_top_level_truncated(self):
        self.entry("seed", sources=[{"reference": "git:" + self.base}])
        for name in ("code.txt", "delete.txt", "old.txt"):
            (self.repo / name).write_text("Changed historical input\n")
        self.commit("Change all historical files")
        with patch.object(git_impact, "MAX_MATCH_PATH_CHARS", 1):
            actual = self.brief(query="absentneedle", project="repo", base=self.base, max_chars=100000)
        match = self.by_ref(actual)["entry:seed"]["matches"][0]
        self.assertEqual(match["changed_paths_omitted"], 2)
        self.assertTrue(actual["truncated"])
        self.assertEqual(actual["budget"]["omitted_results"], 0)
        self.assertEqual(actual["selection_omitted"], 0)

    def test_invalid_flag_combinations_fail_before_git(self):
        for changes in (dict(target="HEAD"), dict(worktree=True), dict(repo=str(self.repo)), dict(base=self.base)):
            with self.subTest(changes=changes), \
                 patch.object(git_evidence, "_git", side_effect=AssertionError("unexpected Git")):
                with self.assertRaises(memory.MemoryError):
                    self.brief(**changes)
        process = self.cli("needleword", "--project", "repo", "--base", self.base,
                           "--target", "HEAD", "--worktree", ok=False)
        self.assertIn("not allowed", process.stderr)
        for flags in (("--max-chars", "3999"), ("--limit", "51")):
            self.cli("needleword", *flags, ok=False)

    def test_cli_and_api_do_not_change_database_git_index_or_files(self):
        self.entry("seed", aliases=["needleword"])
        self.change()
        before = list(self.conn.iterdump())
        index_before = (self.repo / ".git" / "index").read_bytes()
        files_before = sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*"))
        result = self.cli("needleword", "--project", "repo", "--base", self.base,
                          "--target", "HEAD", "--max-chars", "16000")
        self.assert_budget(json.loads(result.stdout), 16000)
        self.brief(project="repo", base=self.base)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index_before)
        self.assertEqual(sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")), files_before)


class PlanningFallbackTests(unittest.TestCase):
    query = "webhook retries regional proxy migration cold start ingress certificate handshake"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        isolate_cli(self, temp.name)
        self.db = Path(temp.name) / "memory.sqlite3"
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.db)
        with memory.transaction(self.conn):
            for project in ("alpha", "beta"):
                memory.project_put(self.conn, {"id": project, "name": project})
            # Above the small-store threshold, two matches can still be weak.
            for index in range(20):
                self.record(f"log-{index}", "Nightly maintenance", "Compact the archive.")

    def record(self, identity, title="Webhook delivery", summary="Schedule retries with backoff.", *,
               kind="note", date="2025-02-01", project="alpha", state="confirmed", **fields):
        with patch.object(memory, "now", return_value=date + "T00:00:00Z"):
            memory.entry_put(self.conn, dict(
                id=identity, kind=kind, title=title, summary=summary,
                project_ids=[project], knowledge_state=state, verified_at=date,
                sources=[{"reference": "https://example.test/evidence/" + identity}], **fields,
            ))

    def brief(self, *, planning=True, limit=3, project="alpha", **options):
        args = SimpleNamespace(query=self.query, project=project, limit=limit, max_chars=4000,
                               no_semantic=True, allow_git_io=False, allow_network_io=False,
                               for_planning=planning, **options)
        result = memory.brief_cards(self.conn, args, self.db)
        size = len(compact.rendered(result))
        self.assertLessEqual(size, args.max_chars)
        self.assertEqual(result["budget"]["output_chars"], size)
        return result

    def test_weak_entries_offer_one_read_pointer_only_in_planning_mode(self):
        for kind in ("note", "fact", "procedure", "decision"):
            with self.subTest(kind=kind):
                self.record(kind, kind=kind)
                options = {"where": f"kind = '{kind}'"}
                plain = self.brief(planning=False, **options)
                self.assertNotIn("planning_leads", plain)
                plan = self.brief(**options)
                self.assertTrue(plan["no_match"])
                self.assertEqual(plan["candidate_count"], 0)
                self.assertEqual(plan["results"], [])
                self.assertEqual(plan["coverage"], plain["coverage"])
                self.assertIn("Unverified", plan["planning_note"])
                lead, = plan["planning_leads"]
                self.assertEqual(lead["ref"], "entry:" + kind)
                self.assertEqual(lead["read_more"], {"command": "entry get", "id": kind})
                self.assertEqual(set(lead["matched_terms"]), {"webhook", "retries"})
                self.assertIn("proxy", lead["unmatched_terms"])
                self.assertIn("needs_recheck", lead)
                self.assertIn("recheck_reasons", lead)
                self.assertNotIn("summary_excerpt", lead)
        plan = self.brief(limit=1)
        self.assertEqual(len(plan["planning_leads"]), 1)
        self.assertEqual(plan["planning_leads_omitted"], 3)

    def test_scope_state_filters_and_historical_cutoff_apply_before_selection(self):
        self.record("foreign", project="beta")
        self.record("tentative", state="hypothesis")
        self.record("old", state="superseded")
        self.record("future", date="2025-04-01")
        self.record("valid")
        self.record("weak-task", "Webhook", "No other match.", kind="task")
        options = dict(max_edge_updated_at="2025-03-01T00:00:00Z",
                       include_hypotheses=True, include_superseded=True)
        plan = self.brief(**options)
        lead, = plan["planning_leads"]
        self.assertEqual(lead["ref"], "entry:valid")
        checked = self.brief(project=None, checked_project="alpha", **options)
        self.assertEqual(checked["planning_leads"], [lead])
        self.assertEqual(checked["planning_leads_omitted"], 0)
        self.assertEqual(plan["planning_leads_omitted"], 0)
        self.assertFalse(self.brief(where="kind = 'task'", **options).get("planning_leads"))

    def test_direct_evidence_suppresses_new_pointers(self):
        self.record("weak")
        self.record("direct", self.query, "Use the new certificate.")
        plan = self.brief(limit=1)
        self.assertEqual([card["ref"] for card in plan["results"]], ["entry:direct"])
        self.assertEqual(plan["results"], self.brief(planning=False, limit=1)["results"])
        self.assertNotIn("planning_leads", plan)

    def test_a_stronger_note_cannot_displace_a_historical_lead(self):
        self.record("incident", "Webhook worker", "Webhook outage.", kind="task")
        self.record("guide", "Webhook retries", "Webhook retries through a proxy.")
        args = SimpleNamespace(query=self.query, project="alpha", limit=3, max_chars=4000,
                               no_semantic=True, allow_network_io=False)
        weak = memory.recall_cards(self.conn, args)["weak_candidates"]
        self.assertEqual([card["ref"] for card in weak], ["entry:guide", "entry:incident"])
        plan = self.brief()
        lead, = plan["planning_leads"]
        self.assertEqual(lead["ref"], "entry:incident")
        self.assertEqual(plan["planning_leads_omitted"], 0)

    def test_repetition_tags_and_prefixes_do_not_supply_a_second_word(self):
        self.record("repeat", "Webhook worker", "Webhook worker handles delivery.")
        self.record("tag", "Webhook worker", "Webhook delivery.", tags=["retries"])
        self.record("prefix", "Webhook worker", "Manage proxying settings.")
        plan = self.brief()
        self.assertTrue(plan["no_match"])
        self.assertFalse(plan.get("planning_leads"))

        for word in ("after", "после", "500", "db", "with"):
            with self.subTest(word=word):
                self.record("mention-" + word, "Webhook " + word, "Delivery policy.")
                self.query = f"webhook {word} ingress migration proxy deployment yellow rollback timeout"
                self.assertFalse(self.brief().get("planning_leads"))

    def test_symbol_is_one_term_and_a_tag_cannot_supply_the_other(self):
        self.query = "Parser::decode lock contention migration worker timeout rollback queue deployment outage"
        self.record("only", "Parser::decode", "Check buffer length.")
        self.record("tagged", "Parser::decode", "Check buffer length.", tags=["timeout"])
        self.record("longer", "Parser::decode_other", "Handle timeout during migration.")
        self.assertFalse(self.brief().get("planning_leads"))
        self.record("exact", "Parser::decode", "Check buffer length on timeout.")
        plan = self.brief()
        lead, = plan["planning_leads"]
        self.assertEqual(lead["ref"], "entry:exact")
        self.assertEqual(plan["planning_leads_omitted"], 0)

    def test_a_restored_symbol_cannot_reuse_the_only_text_match(self):
        self.record("one", "Parser::get", "Parser overview.", tags=["cache"])
        for extra in ("", " cache"):
            with self.subTest(extra=extra):
                self.query = "«Parser::get» parser" + extra + " ingress migration worker queue deployment outage"
                plan = self.brief()
                self.assertTrue(plan["no_match"])
                self.assertFalse(plan.get("planning_leads"))
        self.query = "«Parser::get» parser cache ingress migration worker queue deployment outage"
        self.record("two", "Parser::get", "Parser cache.")
        plan = self.brief()
        lead, = plan["planning_leads"]
        self.assertEqual(lead["ref"], "entry:two")
        self.assertEqual(plan["planning_leads_omitted"], 0)

    def test_all_symbols_need_a_whole_text_match_and_recall_support(self):
        self.record("first", "Parser::decode Timeout::flush_other queue", "Check the buffer.")
        self.query = "Parser::decode Timeout::flush queue contention migration retries rollback worker deployment outage"
        self.assertFalse(self.brief().get("planning_leads"))
        self.record("second", "Parser::decode queue", "Check the buffer.")
        self.query = "queue " + " ".join(f"token{i}" for i in range(63)) + " «Parser::decode»"
        self.assertFalse(self.brief().get("planning_leads"))

    def test_count_normalized_query_terms_instead_of_text_spellings(self):
        self.query = "link proxy regional migration ingress certificate handshake"
        self.record("repeat", "Link LİNK", "Delivery policy.")
        self.assertFalse(self.brief().get("planning_leads"))
        self.query = "strasse proxy regional migration ingress certificate handshake"
        self.record("street", "Straße proxy", "Delivery policy.")
        lead, = self.brief()["planning_leads"]
        self.assertEqual(lead["ref"], "entry:street")

    def test_formatting_cannot_turn_one_name_into_two_matches(self):
        self.record("parts", "Parser manual", "Enable decode support.")
        for name in ("«Parser::decode»", "&Parser::decode", "**Parser::decode**", "Parser__decode"):
            with self.subTest(name=name):
                self.query = name + " queue contention migration timeout rollback worker deployment outage"
                self.assertFalse(self.brief().get("planning_leads"))

        self.record("suffix", "Parser::decode_else", "Handle queue contention.")
        self.record("exact", "Parser::decode", "Check the queue.")
        for name in ("«Parser::decode»", "&Parser::decode", "**Parser::decode**"):
            with self.subTest(name=name):
                self.query = name + " queue contention migration timeout rollback worker deployment outage"
                plan = self.brief()
                lead, = plan["planning_leads"]
                self.assertEqual(lead["ref"], "entry:exact")
                self.assertEqual(plan["planning_leads_omitted"], 0)

    def test_files_and_uris_still_suppress_fallback(self):
        self.record("guide", "Worker manual", "Capacity timeout.")
        for name in ("decoder.py", "«decoder.py»", "“decoder.py:10”", "«./decoder»", "https://example.test",
                     "src/decoder.py:10-20", "src/decoder.py::Suite.test"):
            with self.subTest(name=name):
                self.query = name + " Capacity timeout migration queue regional retry deployment outage"
                self.assertFalse(self.brief().get("planning_leads"))

    def test_a_combining_mark_cannot_split_one_word_into_two(self):
        self.record("data", "VERİLER", "One word.")
        self.query = "VERİLER queue contention migration timeout rollback worker deployment outage"
        self.assertFalse(self.brief().get("planning_leads"))

        self.record("short", "Parser::decode", "Buffer timeout.")
        self.query = "Parser::decode\u0301Other timeout queue migration rollback worker deployment outage"
        self.assertFalse(self.brief().get("planning_leads"))

    def test_fallback_keeps_recall_order_without_a_project(self):
        self.record("a-low", "Webhook", "Schedule retries.")
        self.record("z-high", "Webhook retries", "Schedule retries through the regional proxy.")
        plan = self.brief(project=None)
        lead, = plan["planning_leads"]
        self.assertEqual(lead["ref"], "entry:z-high")
        self.assertEqual(plan["planning_leads_omitted"], 1)

    def test_full_query_is_checked_before_fitting_one_whole_pointer(self):
        terms = ["w" * 62 + str(i) for i in range(30)]
        self.query = " ".join(terms)
        self.record("budget", " ".join(terms[-8:-5]), " ".join(terms[-5:]))
        plan = self.brief()
        self.assertTrue(plan["query_is_excerpt"])
        self.assertEqual(plan["planning_leads"][0]["ref"], "entry:budget")
        checked = self.brief(check_sources=True)
        self.assertNotIn("planning_leads", checked)
        self.assertEqual(checked["planning_leads_omitted"], 1)

    def test_no_fallback_when_the_shortlist_is_incomplete(self):
        if not recall.table_exists(self.conn, "entries_fts"):
            self.skipTest("No full-text shortlist in the scan backend")
        self.record("first")
        self.record("second")
        with patch.object(recall, "CANDIDATE_LIMIT", 1):
            plan = self.brief()
        self.assertFalse(plan["coverage_complete"])
        self.assertFalse(plan["no_match"])
        self.assertFalse(plan["results"])
        self.assertNotIn("planning_leads", plan)


if __name__ == "__main__":
    unittest.main()
