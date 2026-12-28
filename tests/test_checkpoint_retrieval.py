"""Live task decisions in bounded recall and planning briefs."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from cli_environment import isolate_cli
from richi import checkpoints, compact, graph, memory, output, recall, task_brief


class CheckpointRetrievalTests(unittest.TestCase):
    task = "task:DEMO-17"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        isolate_cli(self, temp.name)
        self.db = Path(temp.name) / "memory.sqlite3"
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.db)
        with memory.transaction(self.conn):
            for project in ("alpha", "beta"):
                memory.project_put(self.conn, {"id": project, "name": project.title()})

    def entry(self, identity=task, kind="task", **fields):
        record = dict(id=identity, kind=kind, title="Batching", summary="Try larger batches.",
                      jira_key="DEMO-17", project_ids=["alpha"], knowledge_state="confirmed")
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, dict(record, **fields))

    def point(self, project="alpha", *, task=None, **fields):
        point = dict(id="p1", topic="batch-size", base=None, stage="review", status="rejected",
                     by="owner", summary="Keep batches small.", why="Larger batches exceeded the latency limit.",
                     sources=[{"reference": "trial.log"}])
        with memory.transaction(self.conn):
            checkpoints.put(self.conn, task or self.task, project, dict(point, **fields), memory)

    def read(self, command, query="DEMO-17", **options):
        defaults = dict(query=query, limit=6, max_chars=16000, no_semantic=True, for_planning=command == "brief")
        args = SimpleNamespace(**{**defaults, **options})
        with closing(memory.connect(self.db, readonly=True)) as conn:
            with memory.transaction(conn, write=False):
                result = (task_brief.brief(conn, args, memory, self.db) if command == "brief" else
                          recall.recall(conn, args, memory))
        size = len(compact.rendered(result))
        self.assertEqual(result["budget"]["output_chars"], size)
        self.assertLessEqual(size, args.max_chars)
        return result

    def test_exact_task_and_issue_precede_long_summary_and_track_changed_evidence(self):
        self.entry(summary="Try larger batches.\n\n## Details\n" + "Trial pending. " * 1000)
        self.entry("trial", "experiment")
        self.point(id="p0", status="proposed", summary="Try 50 rows.")
        self.point(base="p0", experiment="trial", next_step="Measure smaller batches.")
        self.entry("trial", "experiment", summary="Measurement corrected.")
        for command in ("recall", "brief"):
            for query in (self.task, "entry:" + self.task, "How should we resume DEMO17?"):
                with self.subTest(command=command, query=query):
                    result = self.read(command, query)
                    cards = {card["id"]: card for card in result["results"]}
                    card = cards[self.task]
                    self.assertLess(list(card).index("checkpoints"), list(card).index("summary_excerpt"))
                    view = card["checkpoints"]
                    self.assertFalse(view["has_more"])
                    self.assertEqual([item["id"] for item in view["items"]], ["p1"])
                    current = view["items"][0]
                    self.assertEqual(current["status"], "rejected")
                    self.assertEqual(current["why"], "Larger batches exceeded the latency limit.")
                    self.assertEqual(current["next_step"], "Measure smaller batches.")
                    self.assertTrue(current["needs_recheck"])
                    self.assertNotIn("checkpoints", cards.get("trial", {}))

    def test_exact_conditions_match_one_trial_and_survive_single_digit_tokenization(self):
        from richi import search_index

        self.entry()
        for i in (2, 20, 7, 8, 9):
            self.point(id=f"p{i}", topic=f"t{i}", status="rejected" if i == 2 else "accepted",
                       conditions={"workers": str(i), "rows": "5" if i == 2 else "2"})
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for cmd in ("recall", "brief"):
                for query in ("workers=2", "workers=2 rows=5", "DEMO-17 workers=2",
                              "rows=5 (workers=2)", "rows=5 [workers=2]", "rows=5 `workers=2`"):
                    with self.subTest(cmd=cmd, query=query, indexed=indexed):
                        view = self.read(cmd, query, project="alpha")["results"][0]["checkpoints"]
                        self.assertEqual(view["condition_match"], "exact")
                        self.assertEqual(view["items"][0]["id"], "p2")
                        self.assertEqual(view["items"][0]["conditions"]["workers"], "2")
                approx = self.read(cmd, "workers=2 rows=2", project="alpha")["results"][0]["checkpoints"]
                self.assertEqual(approx["condition_match"], "approximate")

    def test_condition_pairs_stay_together_and_outrank_other_tasks_prose(self):
        from richi import search_index

        self.entry()
        self.point(conditions={"workers": "2", "rows": "5", "x": "1"})
        self.entry("other", jira_key=None, title="Workers and rows", summary="Queue backpressure on workers.")
        self.point(task="other", status="accepted", conditions={"workers": "2", "rows": "50"},
                   summary="Queue backpressure on workers.")
        self.entry("unrelated", jira_key=None)
        self.point(task="unrelated", conditions={"pool": "2"}, summary="Workers and rows.")
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for cmd in ("recall", "brief"):
                for separator in (",", ";", ", ", "; ", " "):
                    with self.subTest(cmd=cmd, indexed=indexed, separator=separator):
                        query = f"workers=2{separator}rows=5 queue backpressure"
                        first = self.read(cmd, query, project="alpha", limit=1)["results"][0]
                        self.assertEqual(first["id"], self.task)
                        self.assertEqual(first["checkpoints"]["condition_match"], "exact")
                        cards = self.read(cmd, f"workers=2{separator}rows=50", project="alpha")["results"]
                        matches = {c["id"]: c["checkpoints"]["condition_match"] for c in cards}
                        self.assertEqual(matches, {self.task: "approximate", "other": "exact"})
                single = self.read(cmd, "x=1", project="alpha")["results"][0]
                self.assertEqual(single["checkpoints"]["condition_match"], "exact")
                for query in ("workers=2,rows=", "workers=2;rows = 9", "workers=2,workers=4",
                              "workers=2 (rows=100)", "workers=2 rows=5=unknown"):
                    for card in self.read(cmd, query, project="alpha")["results"]:
                        self.assertNotEqual(card.get("checkpoints", {}).get("condition_match"), "exact")
                outside = self.read(cmd, "workers=2,rows=5", project="beta")["results"]
                self.assertFalse(any("checkpoints" in card for card in outside))

    def test_sentence_ending_punctuation_is_a_fallback_after_literal_values(self):
        self.entry()
        self.point(conditions={"workers": "2"})
        self.point(id="p2", topic="alternative", status="accepted", conditions={"workers": "4"})
        def selected(command):
            result = self.read(command, "Should we retry workers=2?", project="alpha")
            preview = result["results"][0]["checkpoints"]
            return preview["items"][0]["id"], preview["condition_match"]

        for command in ("recall", "brief"):
            self.assertEqual(selected(command), ("p1", "approximate"))
        self.point(id="literal", topic="literal", conditions={"workers": "2?"})
        for command in ("recall", "brief"):
            self.assertEqual(selected(command), ("literal", "exact"))

    def test_literal_condition_values_are_never_matched_as_a_prefix(self):
        from richi import search_index

        self.entry()
        values = {"dataset": "batch[0]", "type": "decimal(18,2)", "workers": "2,000", "lang": "python(3.12)"}
        self.point(conditions=values)
        self.point(id="p2", topic="alternative", status="accepted",
                   conditions=dict(dataset="batch", type="decimal", workers="2", lang="python"))
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for cmd in ("recall", "brief"):
                for query in [*(f"{k}={v}" for k, v in values.items()), "workers=2,000,type=decimal(18,2)"]:
                    with self.subTest(query=query, cmd=cmd, indexed=indexed):
                        preview = self.read(cmd, query, project="alpha")["results"][0]["checkpoints"]
                        self.assertEqual(preview["condition_match"], "exact")
                        self.assertEqual(preview["items"][0]["id"], "p1")

    def test_handoff_carries_direct_rejection_and_marks_truncation(self):
        self.entry()
        self.point(id="stop", why="230 ms exceeds 200 ms", conditions={"workers": "2"},
                   revisit_when="New worker count")
        for i in range(9):
            self.point(id=f"p{i}", topic=f"t{i}", status="accepted")
        self.point(id="next", topic="stage", status="in_progress", depends_on=["stop"])
        args = (self.conn, self.task, "alpha")
        for cmd in ("brief", "recall"):
            view = self.read(cmd)["results"][0]["checkpoints"]
            self.assertEqual([p["id"] for p in view["items"]][:2], ["next", "stop"])
        res = checkpoints.resume(*args)
        self.assertEqual(len(res["settled"]), 10)
        for text in ("stop", "230 ms", "workers=2", "New worker count", "trial.log", "2 decisions omitted"):
            self.assertIn(text, res["continuation"]["prompt"])
        self.assertIn("richi checkpoint resume task:DEMO-17 --project alpha", res["continuation"]["commands"])

    def test_check_changed_inputs_and_prior_failure_are_not_resume_instructions(self):
        self.entry()
        self.point(conditions={"workers": "2"})
        self.point(id="next", base="p1", status="in_progress", conditions={"workers": "4"})
        args = (self.conn, self.task, "alpha", "batch-size")
        check = checkpoints.check(*args, {"workers": "2"})
        self.assertEqual(check["action"], "compare_changes")
        self.assertEqual(check["checkpoint"]["id"], "next")
        self.assertEqual(check["past_attempts"][0]["id"], "p1")
        self.assertFalse(check["past_attempts"][0]["current"])
        resumed = checkpoints.resume(*args[:3], topic="batch-size")
        self.assertEqual(resumed["past_attempts"], check["past_attempts"])
        self.assertIn("workers=2", resumed["continuation"]["prompt"])
        self.assertIn("Earlier attempts", resumed["continuation"]["prompt"])
        self.assertEqual(checkpoints.check(*args, {})["action"], "review")
        self.assertEqual(checkpoints.check(*args, {"workers": "4"})["action"], "resume")
        self.assertEqual(checkpoints.check(*args, {"workers": "9"})["past_attempts"], [])

    def test_project_and_checkout_are_strict_even_though_ordinary_recall_only_boosts(self):
        self.entry(project_ids=["alpha", "beta"])
        self.point(summary="Alpha decision")
        self.point("beta", summary="Beta decision")
        for command in ("recall", "brief"):
            for options, scope in (({}, None), ({"project": "alpha"}, "alpha"),
                                   ({"checked_project": "beta"}, "beta"),
                                   ({"project": "alpha", "checked_project": "beta"}, None)):
                with self.subTest(command=command, options=options):
                    card = self.read(command, **options)["results"][0]
                    if not scope:
                        self.assertNotIn("checkpoints", card)
                    else:
                        view = card["checkpoints"]
                        self.assertEqual(view["project"], scope)
                        self.assertEqual(view["items"][0]["summary"], scope.title() + " decision")

    def test_no_live_preview_for_alias_graph_other_project_or_historical_read(self):
        self.entry(aliases=["bulk"])
        self.entry("seed", "note", jira_key=None, title="Queue", summary="Work queue")
        with memory.transaction(self.conn):
            graph.put(self.conn, dict(id="link", from_ref="entry:seed", to_ref="entry:" + self.task,
                                      kind="informs", description="Related topic", knowledge_state="confirmed",
                                      sources=[{"reference": "link.log"}]), "edge", memory)
        for command in ("recall", "brief"):
            self.assertNotIn("checkpoints", self.read(command)["results"][0])
        self.point()
        for command in ("recall", "brief"):
            for query, options in (("bulk", {}), ("entry:seed", {}), ("DEMO-17", {"project": "beta"}),
                                   ("DEMO-17", {"max_edge_updated_at": "2099-01-01T00:00:00Z"})):
                with self.subTest(command=command, query=query, options=options):
                    cards = {card["id"]: card for card in self.read(command, query, **options)["results"]}
                    self.assertNotIn("checkpoints", cards[self.task])
            self.assertTrue(self.read(command, "DEMO-170")["no_match"])

    def test_budget_keeps_newest_whole_items_or_exact_scoped_pointer(self):
        self.entry()
        for i in range(4):
            self.point(id="p%d" % i, topic="topic%d" % i, why="Не прошёл замер. " * 30 + "End.")
        expected = checkpoints.preview(self.conn, self.task, "alpha")["items"]
        self.assertEqual([p["id"] for p in expected], ["p3", "p2", "p1"])
        for command in ("recall", "brief"):
            for compact_json in (False, True):
                with self.subTest(command=command, compact=compact_json), output.json_mode(compact=compact_json):
                    for maximum in (16000, 4000, 2000 if command == "recall" else 4500):
                        result = self.read(command, max_chars=maximum)
                        self.assertTrue(result["truncated"])
                        self.assertFalse(result["no_match"])
                        view = result["results"][0]["checkpoints"]
                        self.assertTrue(view["has_more"])
                        self.assertEqual(view["items"], expected[:len(view["items"])])
                        self.assertEqual(view["read_more"],
                                         {"command": "checkpoint list", "task": self.task, "project": "alpha"})
                        if maximum == 16000:
                            self.assertEqual(view["items"], expected)
                        if maximum == 4000:
                            self.assertTrue(view["items"])
        self.point(id="big", topic="big", why="x" * 5000)
        for command in ("recall", "brief"):
            result = self.read(command, max_chars=4000)
            view = result["results"][0]["checkpoints"]
            self.assertEqual(view["items"], [])
            self.assertTrue(view["has_more"])
            self.assertEqual(view["read_more"]["command"], "checkpoint list")

    def test_brief_restores_checkpoint_after_oversized_decision_is_omitted(self):
        self.entry(decision_card={"question": "Enable batching?",
                                  "observations": [{"text": "Faster", "reference": "trial.log"}],
                                  "recommendation": {"text": "Limit batches", "by": "agent", "reference": "trial.log"},
                                  "decision": {"status": "pending"}, "reconsider_when": "Check latency. " * 300})
        self.point()
        card = self.read("brief", max_chars=4000, check_sources=True)["results"][0]
        self.assertTrue(card["decision_card_omitted"])
        self.assertEqual(card["checkpoints"]["items"][0]["id"], "p1")

    def test_mixed_decision_and_scoped_checkpoint_do_not_blend_in_scenario_evidence(self):
        from richi import scenario_findings, search_index

        decision = {"question": "Raise the limit for queue workers?",
                    "observations": [{"text": "Queue saturation", "reference": "trial.log"}],
                    "recommendation": {"text": "Scale up", "by": "agent", "reference": "trial.log"},
                    "decision": {"status": "accepted", "text": "Use 20 workers.", "by": "owner",
                                 "reference": "trial.log"},
                    "reconsider_when": "Review after the next trial."}
        self.entry(decision_card=decision, project_ids=["alpha", "beta"], aliases=["bulk"],
                   summary="Prefer 20 workers.")

        def indirect(query):
            card = self.read("brief", query, project="alpha")["results"][0]
            self.assertNotIn("checkpoints", card)
            return scenario_findings.brief_summary([card], [], [])

        queries = ("queue saturation", "bulk")
        before = [indirect(query) for query in queries]
        self.entry("trial", "experiment", jira_key=None)
        self.point(id="target", experiment="trial", conditions={"workers": "2", "rows": "5"})
        self.point(id="other", topic="other", conditions={"workers": "20"})
        self.point(project="beta", id="private", summary="Unrelated beta experiment.")
        self.entry("trial", "experiment", jira_key=None, summary="Evidence changed.")
        with memory.transaction(self.conn):
            search_index.build(self.conn, memory)
        for query, match in (("workers=2 rows=5", "exact"), ("workers=2 rows=3", "approximate")):
            with self.subTest(match=match):
                card = self.read("brief", query, project="alpha")["results"][0]
                self.assertEqual(card["decision_card"], decision)
                self.assertEqual(card["checkpoints"]["condition_match"], match)
                self.assertEqual(card["checkpoints"]["items"][0]["id"], "target")
                text = scenario_findings.brief_summary([card], [], [])
                for marker in ("target", "rejected", "recheck", "alpha", "separate decision"):
                    self.assertIn(marker, text)
                self.assertEqual("approximate" in text, match == "approximate")
                for private in ("Prefer 20 workers", "Use 20 workers", "Unrelated beta"):
                    self.assertNotIn(private, text)
        for query, previous in zip(queries, before):
            text = indirect(query)
            self.assertEqual(text, previous)
            self.assertIn("Recorded decisions only", text)
            self.assertLess(text.index("check the task and any applicable checkpoints"), text.index("Use 20 workers."))
        historical = self.read("brief", self.task, project="alpha", max_edge_updated_at="2099-01-01T00:00:00Z")
        self.assertNotIn("checkpoints", historical["results"][0])
        snapshot = scenario_findings.brief_summary(historical["results"], [], [])
        self.assertIn("historical snapshot", snapshot)
        self.assertNotIn("checkpoint", snapshot.lower())
        tight = self.read("brief", self.task, project="alpha", max_chars=4000)
        preview = next((c["checkpoints"] for c in tight["results"] if "checkpoints" in c), {})
        pointer = preview.get("read_more") or tight.get("checkpoint_read_more")
        self.assertEqual(pointer["project"], "alpha")

    def test_large_previews_do_not_evict_another_exact_match_or_its_evidence(self):
        self.entry(sources=[{"reference": "request.txt"}])
        self.entry("trial", "experiment", sources=[{"reference": "trial.csv"}])
        for i in range(3):
            self.point(id="p%d" % i, topic="topic%d" % i, why="x" * 5000)
        for command in ("recall", "brief"):
            cards = {card["id"]: card for card in self.read(command)["results"]}
            self.assertEqual(set(cards), {self.task, "trial"})
            self.assertEqual(len(cards[self.task]["checkpoints"]["items"]), 2)
            for record in cards.values():
                self.assertTrue(record["sources"])
                self.assertTrue(record["summary_excerpt"])
            card = self.read(command, self.task, max_chars=4000)["results"][0]
            self.assertFalse(card["checkpoints"]["items"])
            self.assertTrue(card["summary_excerpt"])
            self.assertTrue(card["sources"])

    def test_long_task_source_leaves_short_summary_and_checkpoint_intact(self):
        self.entry(summary="Summary", sources=[{"reference": "x" * 5000}])
        self.point()
        for command in ("recall", "brief"):
            card = self.read(command, max_chars=4000)["results"][0]
            self.assertEqual(card["summary_excerpt"], "Summary")
            self.assertEqual(card["sources_omitted"], 1)
            self.assertEqual(card["checkpoints"]["items"][0]["id"], "p1")

    def test_build_keeps_original_triggers_until_a_checkpoint_is_indexed(self):
        from richi import search_index

        def build_triggers():
            with memory.transaction(self.conn):
                search_index.build(self.conn, memory)
            return [self.conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                    for name in search_index.ANNOTATION_TRIGGERS]

        self.entry()
        self.assertTrue(all(checkpoints.POINTS not in sql for sql in build_triggers()))
        self.point()
        self.assertEqual(self.read("recall", "batches", project="alpha")["results"][0]["checkpoints"]["items"][0]["id"], "p1")
        self.assertTrue(all(checkpoints.POINTS in sql for sql in build_triggers()))

    def test_discovery_by_checkpoint_hypothesis_conditions_and_measurements_with_search_index(self):
        from richi import search_index

        self.entry(title="Queue tuning", summary="Tune ingestion throughput.")
        self.point(
            id="p1",
            topic="siphash-sharding",
            status="rejected",
            summary="Rejected modulo bucketing.",
            why="Modulo bucketing suffered severe hotspot skew under customer tenant IDs.",
            conditions={"sharding": "modulo", "buckets": "64"},
            sources=[{
                "reference": "trial.log",
                "measurements": [{"metric": "p99 skew", "value": "312.5", "unit": "ms", "sample": "10k keys"}],
            }],
        )
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for command in ("recall", "brief"):
                for query in (
                    "Why did modulo bucketing suffer hotspot skew?",
                    "buckets=64 sharding",
                    "p99 skew 312.5 ms",
                ):
                    with self.subTest(indexed=indexed, command=command, query=query):
                        res = self.read(command, query, project="alpha")
                        self.assertFalse(res["no_match"])
                        cards = {c["id"]: c for c in res["results"]}
                        self.assertIn(self.task, cards)
                        self.assertEqual(cards[self.task]["checkpoints"]["items"][0]["id"], "p1")
                # Strict project scope: beta has no checkpoints, and historical as-of reads ignore live checkpoints.
                self.assertTrue(self.read(command, "modulo bucketing hotspot skew", project="beta")["no_match"])
                self.assertTrue(self.read(command, "modulo bucketing hotspot skew",
                                          max_edge_updated_at="2099-01-01T00:00:00Z")["no_match"])
        # Trigger invalidation after search-index build: a newly appended checkpoint is immediately discoverable.
        self.point(id="p2", base="p1", topic="siphash-sharding", status="accepted",
                   summary="Adopted SipHash-2-4 ring.", why="Balanced shards across skewed tenant keys.",
                   conditions={"sharding": "siphash24", "buckets": "128"})
        for command in ("recall", "brief"):
            res = self.read(command, "SipHash-2-4 ring balanced shards", project="alpha")
            self.assertEqual(res["results"][0]["id"], self.task)
            self.assertEqual(res["results"][0]["checkpoints"]["items"][0]["id"], "p2")

    def test_scoped_search_handles_delimiters_and_prioritizes_an_older_matching_head(self):
        from richi import search_index

        self.task = 'task:literal]:current:"сложный"'
        self.entry(self.task, project_ids=["alpha", "beta"])
        self.point(topic="hash", summary="Смена распределения", why="Измерили перекос корзин")
        self.point("beta", topic="hash", summary="Другой проект", why="Иные условия")
        for i in range(4):
            self.point(id="recent-" + str(i), topic="other-" + str(i))
        checkpoints.validate_store(self.conn, memory)
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for cmd in ("recall", "brief"):
                with self.subTest(indexed=indexed, cmd=cmd):
                    query = "перекос корзин"
                    self.assertTrue(self.read(cmd, query)["no_match"])
                    self.assertTrue(self.read(cmd, query, project="beta")["no_match"])
                    result = self.read(cmd, query, checked_project="alpha")["results"][0]["checkpoints"]
                    self.assertEqual(result["items"][0]["id"], "p1")
                    self.assertTrue(result["has_more"])
                    self.assertEqual(len(result["items"]), 3)
        self.point(id="p2", base="p1", topic="hash", summary="Решение пересмотрено")
        self.assertTrue(self.read("recall", "перекос корзин", project="alpha")["no_match"])
        with memory.transaction(self.conn):
            search_index.build(self.conn, memory)
        journal = checkpoints.open_journal(self.conn, self.task, "alpha")
        keys = {row[0] for row in self.conn.execute("SELECT DISTINCT sidecar FROM " + search_index.ANNOTATIONS)}
        self.assertIn(journal.data + "p2", keys)
        self.assertNotIn(journal.data + "p1", keys)

    def test_integrity_rejects_malformed_payloads_and_rolled_back_heads(self):
        import json

        self.entry()
        self.point()
        self.point(id="p2", base="p1")
        journal = checkpoints.open_journal(self.conn, self.task, "alpha")
        head = journal.get("p2")
        for fields in ({"status": []}, {"depends_on": 2}, {"base": None}, {"evidence_revisions": {"x": 1}},
                       {"status": "accepted", "confirmation": {"by": "editor", "reason": "Looked again"}},
                       {"confirmation": {"by": "editor", "reason": "x" * 6500}},
                       {"sources": [{"reference": "richi://artifact/foreign", "type": "artifact"}]}):
            with self.subTest(fields=fields), self.assertRaisesRegex(memory.MemoryError, "Corrupt checkpoint"):
                with memory.transaction(self.conn):
                    self.conn.execute("UPDATE metadata SET value=? WHERE key=?",
                                      (json.dumps(dict(head, **fields)), journal.data + "p2"))
                    checkpoints.validate_store(self.conn, memory)
        with self.assertRaisesRegex(memory.MemoryError, "Corrupt checkpoint"), memory.transaction(self.conn):
            self.conn.execute("UPDATE metadata SET value='p1' WHERE key=?", (journal.index + "head:batch-size",))
            self.conn.execute("UPDATE metadata SET key=?,value='p1' WHERE key=?",
                              (journal.index + "current:" + journal.get("p1")["created_at"],
                               journal.index + "current:" + head["created_at"]))
            checkpoints.validate_store(self.conn, memory)
        checkpoints.validate_store(self.conn, memory)
