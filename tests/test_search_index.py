"""Derived index contracts against disposable public fixtures, never live memory."""

from contextlib import closing
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from richi import graph, measurements, memory, recall, search_index, task_brief

if __package__:
    from .test_recall_candidates import legacy_entry_routing_match
else:
    from test_recall_candidates import legacy_entry_routing_match


class IndexLayoutEvalTests(unittest.TestCase):
    def setUp(self):
        script = Path(__file__).resolve().parents[1] / "evals/evaluate_index_layout.py"
        self.recall_view = runpy.run_path(str(script))["_recall_view"]

    def test_frozen_lookup_uses_a_scan_when_anchors_are_required(self):
        old = SimpleNamespace(entry_ids=lambda conn, query, keys: {"entry"},
                              entity_ids=lambda conn, query, terms, keys: {"entity"})
        view = self.recall_view(old)
        for lookup, args, expected in (
            (view.entry_ids, (None, "demo42", []), {"entry"}),
            (view.entity_ids, (None, "demo42", [], []), {"entity"}),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(lookup(*args, anchors=[]), expected)
                self.assertIsNone(lookup(*args, anchors=["source"]))
        self.assertIsNone(view.indexed_issue_keys(None, [], []))
        self.assertEqual(view.annotation_gate(None, []), ("", []))
        self.assertFalse(hasattr(old, "annotation_gate"))

    def test_drop_only_unsupported_arguments_and_keep_direct_lookups_intact(self):
        def previous(conn, query, keys, anchors=None):
            return anchors

        def current(conn, query, keys, anchors=None, *, routing=None):
            return anchors, routing

        anchors, routing = ["source"], ({"task:demo42"}, {"demo42"})
        old = SimpleNamespace(entry_ids=previous, entity_ids=previous,
                              indexed_issue_keys=object(), annotation_gate=object())
        view = self.recall_view(old)
        self.assertIs(view.entry_ids(None, "demo42", [], anchors=anchors, routing=routing), anchors)
        self.assertIs(view.indexed_issue_keys, old.indexed_issue_keys)
        self.assertIs(view.annotation_gate, old.annotation_gate)
        self.assertIs(old.entry_ids, previous)
        old.entry_ids = current
        self.assertEqual(self.recall_view(old).entry_ids(None, "demo42", [], anchors=anchors, routing=routing),
                         (anchors, routing))


class SearchIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-derived-search-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "synthetic.sqlite3"
        self.conn = memory.connect(self.path, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.path)

    def insert(self, family, identity, **changes):
        """A plain SQL writer deliberately bypasses the new refresh API."""
        record = {
            "id": identity, "kind": "note" if family == "entry" else "component",
            "title": "Neutral title", "summary": "Stored observation", "knowledge_state": "confirmed",
            "sources": [{"reference": "test://synthetic/evidence"}], "aliases": [], "tags": [],
            "created_at": "2026-09-20T10:00:00Z", "updated_at": "2026-09-21T10:00:00Z", "verified_at": None,
        }
        if family == "entry":
            record.update(jira_key=None, work_state=None)
        record.update(changes)
        stored = {key: json.dumps(value, ensure_ascii=False) if key in {"sources", "aliases", "tags"} else value
                  for key, value in record.items()}
        table = "entries" if family == "entry" else "entities"
        self.conn.execute("INSERT INTO " + table + " (" + ",".join(stored) + ") VALUES (" +
                          ",".join("?" for _ in stored) + ")", list(stored.values()))
        return record

    def build(self):
        with memory.transaction(self.conn):
            return search_index.build(self.conn, memory)

    def candidates(self, family, query, conn=None):
        terms, keys = recall.terms_for(conn or self.conn, query)
        if family == "entry":
            return search_index.entry_ids(conn or self.conn, query, keys)
        return search_index.entity_ids(conn or self.conn, query, terms, keys)

    def snapshot(self, tables):
        tables = list(tables)
        if search_index.KEYS in tables and search_index.RECORDS not in tables and self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ?", (search_index.RECORDS,)).fetchone():
            tables.append(search_index.RECORDS)
        return {table: [tuple(row) for row in self.conn.execute("SELECT * FROM " + table + " ORDER BY 1")]
                for table in tables}

    def test_brief_skips_unmatched_annotation_values_and_falls_back_after_writes(self):
        with memory.transaction(self.conn):
            for identity, metric in (("first", "Route/Ёлка"), ("second", "Batch-size")):
                source = {"reference": "synthetic://ignored", "measurements": [
                    {"metric": metric, "value": "12", "unit": "ms", "sample": "x" * 600000}]}
                memory.entry_put(self.conn, {"id": identity, "kind": "task", "title": "Trial", "summary": "Result",
                                             "knowledge_state": "confirmed", "sources": [source]})

        def copied(conn, *terms):
            return [identity for identity, raw in task_brief._annotation_payloads(conn, ["confirmed"], terms)]

        self.assertEqual(copied(self.conn, "missing"), ["entry:first", "entry:second"])
        self.build()
        with closing(memory.connect(self.path, readonly=True)) as reader:
            self.assertEqual(copied(reader, "missing"), [])
            self.assertEqual(copied(reader, "ел", "wrong"), ["entry:first"])
            self.assertEqual(copied(reader, "size"), ["entry:second"])
            candidates = list(task_brief._annotation_matches(reader, "size", ["size"], [], ["confirmed"], None, memory))
            self.assertEqual(candidates[0]["ref"], "entry:second")
            self.assertEqual(candidates[0]["reasons"], ["measurement"])
            gate, params = search_index.annotation_gate(reader, ["missing"])
            plan = reader.execute("EXPLAIN QUERY PLAN SELECT m.value FROM metadata m WHERE m.key GLOB ?" + gate,
                                  [measurements.KEY_PREFIX + "*", *params])
            self.assertTrue(any("PRIMARY KEY" in row[3] and "sidecar=?" in row[3] for row in plan))

        key = measurements.KEY_PREFIX + "entry:first"
        raw = self.conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()[0]
        self.conn.execute("UPDATE metadata SET value = ? WHERE key = ?", (raw.replace("Route/", "Newest/"), key))
        self.assertEqual(copied(self.conn, "newest"), ["entry:first"])
        self.build()
        self.assertEqual(copied(self.conn, "newest"), ["entry:first"])
        self.assertEqual(copied(self.conn, "route"), [])
        self.conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, raw))
        self.assertEqual(copied(self.conn, "route"), ["entry:first"])
        self.conn.execute("DROP TRIGGER " + search_index.ANNOTATION_TRIGGERS[0])
        self.assertEqual(copied(self.conn, "missing"), ["entry:first", "entry:second"])

    def test_written_and_declared_unit_prefixes_and_earlier_index_fallback(self):
        cases = (("sample", "at 5MW", "mw"), ("metric", "Cost per 4MB/s", "mb/s"),
                 ("value", "3‰", "‰"), ("sample", "at 10 °C", "°c"),
                 ("unit", "%", "%"), ("unit", "°F", "°f"))
        with memory.transaction(self.conn):
            for index, (field, text, _) in enumerate(cases):
                row = {"metric": "Efficiency", "value": "10", "unit": "items", "sample": "fixture"}
                row[field] = text
                memory.entry_put(self.conn, {"id": str(index), "kind": "task", "title": "Trial", "summary": "Result",
                                             "knowledge_state": "confirmed",
                                             "sources": [{"reference": "test://table", "measurements": [row]}]})
        self.build()

        def candidates(term):
            return [ref for ref, _ in task_brief._annotation_payloads(self.conn, ["confirmed"], [term])]

        for index, (_, _, term) in enumerate(cases):
            with self.subTest(term=term):
                self.assertEqual(candidates(term), ["entry:" + str(index)])
        table = search_index.ANNOTATIONS
        key = measurements.KEY_PREFIX + "entry:0"
        existing = {row[0] for row in self.conn.execute("SELECT prefix FROM " + table + " WHERE sidecar = ?", (key,))}
        self.assertTrue({"", "5mw", "mw", search_index.ANNOTATION_COMPLETE} <= existing)
        raw = self.conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()[0]
        with mock.patch.object(search_index, "MAX_RECORD_KEYS", len(existing) - 1):
            self.assertEqual(search_index._annotation_prefixes(key, raw), ())
        # An earlier builder indexed the word 5mw, without its unit or the
        # new completeness marker. Readers must scan that sidecar until rebuilt.
        self.conn.execute("DELETE FROM " + table + " WHERE sidecar = ? AND prefix IN (?, ?)",
                          (key, "mw", search_index.ANNOTATION_COMPLETE))
        self.assertEqual(candidates("mw"), ["entry:0"])
        self.assertEqual(candidates("absent"), ["entry:0"])
        self.build()
        self.assertEqual(candidates("mw"), ["entry:0"])
        self.assertEqual(candidates("absent"), [])

    def test_common_measurement_ranks_without_retaining_owners_or_source_headers(self):
        long_text = "x" * 65536
        measurement = {"metric": "canary", "value": "19", "unit": "ms", "sample": "40 requests"}
        with memory.transaction(self.conn):
            for index in range(12):
                memory.entry_put(self.conn, {
                    "id": "trial-%02d" % index, "kind": "task", "knowledge_state": "confirmed",
                    "title": long_text, "summary": long_text, "sources": [
                        {"reference": "test://report", "measurements": [measurement]},
                        {"reference": "test://appendix", "label": long_text}]})
        self.build()
        with memory.transaction(self.conn, write=False):
            matches = list(task_brief._annotation_matches(self.conn, "canary", ["canary"], [],
                                                          ["confirmed"], None, memory))
            self.assertEqual(len(matches), 12)
            self.assertLess(len(json.dumps(matches)), 3000)
            result = task_brief.brief(self.conn, SimpleNamespace(query="canary", limit=1, max_chars=4000),
                                      memory, self.path)
        self.assertEqual(result["coverage"]["query"]["candidate_count"], 12)
        card, = result["results"]
        self.assertEqual(card["ref"], "entry:trial-00")
        self.assertEqual(card["measurements"], [dict(measurement, source_index=1, source={"reference": "test://report"})])

    def test_multiword_annotation_lookup_cost_is_independent_of_unmatched_prefixes(self):
        def lookup(word_count):
            sample = " ".join("token%04d" % i for i in range(word_count))
            with memory.transaction(self.conn):
                for identity in ("first", "second", "third", "last"):
                    metric = "canary" if identity == "last" else "ordinary"
                    source = {"reference": "fixture", "measurements": [
                        {"metric": metric, "value": "20", "unit": "ms", "sample": sample}]}
                    memory.entry_put(self.conn, {"id": identity, "kind": "task", "title": "Trial",
                                                 "summary": "Result", "knowledge_state": "confirmed", "sources": [source]})
            self.build()
            ticks = 0
            def progress():
                nonlocal ticks
                ticks += 1
                return 0
            self.conn.set_progress_handler(progress, 20)
            try:
                found = [ref for ref, _ in task_brief._annotation_payloads(
                    self.conn, ["confirmed"], ["unrelated", "nohit", "canary"])]
            finally:
                self.conn.set_progress_handler(None, 0)
            self.assertEqual(found, ["entry:last"])
            return ticks

        # Compare growth on this SQLite build. A range seek tolerates B-tree
        # depth changes; scanning every prefix scales with its 128-fold growth.
        small = lookup(16)
        self.assertLess(lookup(2048), (small + 1) * 5)

    def test_absent_index_reads_and_refresh_do_not_create_schema(self):
        self.insert("entry", "one")
        before = self.snapshot(["sqlite_master", "metadata", "entries"])
        changes = self.conn.total_changes
        self.assertFalse(search_index.status(self.conn)["available"])
        self.assertIsNone(self.candidates("entry", "one"))
        self.assertIsNone(self.candidates("entity", "one"))
        search_index.refresh_record(self.conn, "entries", "one")
        self.assertEqual(self.conn.total_changes, changes)
        self.assertEqual(before, self.snapshot(before))

    def test_build_is_additive_and_excludes_sources_and_history(self):
        huge_evidence = "provenanceonlyneedle " * 30000
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, {"id": "note", "kind": "note", "title": "Visible title",
                                        "summary": "Visible summary", "aliases": ["Search alias"],
                                        "sources": [{"reference": huge_evidence}], "knowledge_state": "confirmed"})
            graph.put(self.conn, {"id": "component", "kind": "component", "title": "Visible entity",
                                  "summary": "Entity summary", "sources": [{"reference": huge_evidence}],
                                  "knowledge_state": "confirmed"}, "entity", memory)
        authoritative = ["entries", "entities", "entry_history", "entity_history", "graph_nodes"]
        before = self.snapshot(authoritative)
        backend_before = memory.backend(self.conn)
        result = self.build()
        self.assertTrue(result["available"])
        self.assertEqual(result["dirty"], {"entry": 0, "entity": 0})
        self.assertLess(result["key_bytes"], 1000)
        self.assertEqual(self.snapshot(authoritative), before)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], memory.SCHEMA)
        self.assertEqual(memory.backend(self.conn), backend_before)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM " + search_index.KEYS +
                                           " WHERE instr(key, 'provenanceonlyneedle') > 0").fetchone()[0], 0)
        self.assertNotIn("provenanceonlyneedle", json.dumps(result))
        with closing(memory.connect(self.path, readonly=True)) as readonly, readonly:
            self.assertEqual(self.candidates("entry", "SEARCH ALIAS", readonly), {"note"})
            self.assertEqual(search_index.status(readonly)["keys"], result["keys"])

    def test_entry_routing_matches_existing_unicode_jira_and_phrase_rules(self):
        for identity, changes in [
            ("Straße:Ёлка", {}), ("task:demo-42", {}), ("jira:demo42", {}),
            ("ordinary", {"jira_key": "DEMO-42"}),
            ("annotation", {"jira_key": "task:DEMO-42"}),
            ("unicode-alias", {"aliases": ["СЕВЕРНЫЙ ЁЖ", "Straße", "DATA::Layer", "Y"]}),
            ("embedded-alias", {"aliases": ["cache routing"]}),
            ("single-alias", {"aliases": ["cache"]}),
            ("ambiguous-alias", {"aliases": ["cache routing"], "knowledge_state": "superseded"}),
        ]:
            self.insert("entry", identity, **changes)
        self.build()
        rows = list(self.conn.execute("SELECT id, jira_key, aliases FROM entries"))
        for query in ["straße:ёлка", "ENTRY:STRASSE:ЕЛКА", "DEMO42", "DEMO-42", "DEMO-420",
                      "почему северный еж изменился", "Straße", "what uses DATA::Layer", "Y",
                      "why cache routing changed", "why cache changed", "unknown",
                      " ".join(["word" + str(i) for i in range(60)] + ["cache", "routing"])]:
            with self.subTest(query=query):
                _, keys = recall.terms_for(self.conn, query)
                variants = {variant for key in keys for variant in recall.key_variants(key)}
                expected = {row["id"] for row in rows if legacy_entry_routing_match(
                    row, recall.normalize(query).strip(), recall.phrase(query), variants)}
                self.assertEqual(self.candidates("entry", query), expected)

    def test_entity_candidates_cover_every_positive_lexical_score(self):
        records = []
        examples = ["repo.foo/bar-baz_quux", "FOO::bar", "C++ needle", "x\u0338Alpha", "İstanbul",
                    "ЁЛКА Straße", "Data::Metric", "DEMO-42", "TASK123", "Привет_мир",
                    "alpha + beta", "a💡neon", "Ｆｏｏ", "Δείγμα-κόσμος"]
        for field in ("id", "title", "summary", "aliases", "tags"):
            for number, text in enumerate(examples):
                identity = text if field == "id" else field + ":" + str(number)
                values = {} if field == "id" else {field: [text] if field in {"aliases", "tags"} else text}
                records.append(self.insert("entity", identity, **values))
        records.extend([
            self.insert("entity", "symbol", kind="concept", aliases=["Y", "why"]),
            self.insert("entity", "concept-one", kind="concept", aliases=["cache routing"]),
            self.insert("entity", "concept-two", kind="concept", aliases=["cache routing"]),
            self.insert("entity", "task:demo42"),
        ])
        self.build()
        queries = examples + ["foo", "bar", "baz", "quux", "needle", "Alpha", "stanbul", "ел", "STRASS",
                              "metric", "DEMO42", "TASK-123", "мир", "beta", "ne", "κόσ",
                              "what is Y", "why", "why cache routing", "entity:concept-one", "no matches"]
        # Cross-check against the authoritative scoring function, not an index
        # tokenization reimplementation. Over-inclusion is deliberately allowed.
        for query in queries:
            with self.subTest(query=query):
                terms, keys = recall.terms_for(self.conn, query)
                expected = {record["id"] for record in records
                            if recall.lexical(record, query, terms, keys, "entity")[0] > 0}
                self.assertTrue(expected.issubset(self.candidates("entity", query)), expected)
        self.assertTrue({"concept-one", "concept-two"}.issubset(self.candidates("entity", "why cache routing")))

    def test_entity_candidates_never_cap_or_return_early_on_exact_id(self):
        for number in range(400):
            self.insert("entity", "item" + str(number), summary="Sharedmeaning explanation")
        self.insert("entity", "sharedmeaning", summary="Exact identity")
        self.build()
        self.assertEqual(len(self.candidates("entity", "sharedmeaning")), 401)

    def test_old_writer_dirty_records_are_always_candidates_until_refreshed(self):
        self.insert("entry", "old-entry", aliases=["Before alias"])
        self.insert("entity", "old-entity", title="Beforeterm")
        self.build()
        # Separate stock sqlite connection: persistent triggers need no Python
        # functions and an older CLI can still write to schema version 2.
        with closing(sqlite3.connect(str(self.path))) as old_writer, old_writer:
            old_writer.execute("UPDATE entries SET aliases = ? WHERE id = 'old-entry'", ('["After alias"]',))
            old_writer.execute("UPDATE entities SET title = 'Afterterm' WHERE id = 'old-entity'")
        self.insert("entity", "new-entity", title="Newterm")
        self.assertEqual(search_index.status(self.conn)["dirty"], {"entry": 1, "entity": 2})
        self.assertIn("old-entry", self.candidates("entry", "After alias"))
        self.assertEqual(self.candidates("entity", "unrelated"), {"old-entity", "new-entity"})
        search_index.refresh_record(self.conn, "entries", "old-entry")
        search_index.refresh_record(self.conn, "entities", "old-entity")
        search_index.refresh_record(self.conn, "entities", "new-entity")
        self.assertEqual(search_index.status(self.conn)["dirty"], {"entry": 0, "entity": 0})
        self.assertEqual(self.candidates("entry", "Before alias"), set())
        self.assertEqual(self.candidates("entry", "After alias"), {"old-entry"})
        self.assertEqual(self.candidates("entity", "beforeterm"), set())
        self.assertEqual(self.candidates("entity", "afterterm"), {"old-entity"})

    def test_new_write_refresh_rolls_back_with_authoritative_record(self):
        self.insert("entry", "one", aliases=["Before alias"])
        self.build()
        before = self.snapshot(["entries", search_index.KEYS, search_index.DIRTY])
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with memory.transaction(self.conn):
                self.conn.execute("UPDATE entries SET aliases = '[\"After alias\"]' WHERE id = 'one'")
                search_index.refresh_record(self.conn, "entries", "one")
                self.assertEqual(self.candidates("entry", "After alias"), {"one"})
                raise RuntimeError("abort")
        self.assertEqual(self.snapshot(before), before)

    def test_upsert_after_old_writer_dirty_row_has_no_trigger_conflict(self):
        self.insert("entry", "one", aliases=["Before alias"])
        self.insert("entity", "two", title="Beforeterm")
        self.build()
        self.conn.execute("UPDATE entries SET summary = 'Old writer changed it' WHERE id = 'one'")
        self.conn.execute("UPDATE entities SET summary = 'Old writer changed it' WHERE id = 'two'")
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, {"id": "one", "kind": "note", "title": "Title",
                                        "summary": "New writer", "aliases": ["After alias"]})
            graph.put(self.conn, {"id": "two", "kind": "component", "title": "Afterterm",
                                  "summary": "New writer"}, "entity", memory)
        self.assertEqual(search_index.status(self.conn)["dirty"], {"entry": 0, "entity": 0})
        self.assertEqual(self.candidates("entry", "After alias"), {"one"})
        self.assertEqual(self.candidates("entity", "Afterterm"), {"two"})

    def test_failed_refresh_preserves_dirty_fallback_and_previous_index(self):
        self.insert("entity", "one", title="Beforeterm")
        self.build()
        self.conn.execute("UPDATE entities SET title = 'Afterterm' WHERE id = 'one'")
        before = self.snapshot([search_index.KEYS, search_index.DIRTY])
        # Failure after a key has been inserted exercises savepoint rollback,
        # including callers using autocommit instead of an outer transaction.
        with mock.patch.object(search_index, "_record_keys", return_value={("alias", "first"), ("broken",)}):
            with self.assertRaises(ValueError):
                search_index.refresh_record(self.conn, "entities", "one")
        self.assertEqual(self.snapshot(before), before)
        self.assertEqual(self.candidates("entity", "afterterm"), {"one"})
        self.assertFalse(self.conn.in_transaction)

    def test_build_and_rebuild_failures_are_atomic_even_if_caller_catches(self):
        self.insert("entry", "one", aliases=["First alias"])
        self.insert("entity", "two", title="Secondterm")
        with self.assertRaises(memory.MemoryError):
            search_index.build(self.conn, memory)
        original = search_index._record_keys

        def fail_second(record, family):
            if record["id"] == "two":
                raise RuntimeError("synthetic failure")
            return original(record, family)

        for already_built in (False, True):
            with self.subTest(already_built=already_built):
                if already_built:
                    self.build()
                    self.conn.execute("UPDATE entities SET title = 'Updatedterm' WHERE id = 'two'")
                tables = ["sqlite_master", "metadata", "entries", "entities"]
                if already_built:
                    tables += [search_index.KEYS, search_index.DIRTY]
                before = self.snapshot(tables)
                with memory.transaction(self.conn):
                    with mock.patch.object(search_index, "_record_keys", side_effect=fail_second):
                        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                            search_index.build(self.conn, memory)
                    self.assertEqual(self.snapshot(tables), before)
                self.assertEqual(self.snapshot(tables), before)
        self.assertEqual(self.build()["dirty"], {"entry": 0, "entity": 0})
        self.assertEqual(self.candidates("entity", "updatedterm"), {"two"})

    def test_oversized_records_and_long_queries_use_complete_fallback(self):
        self.insert("entity", "huge", summary="x" * search_index.MAX_RECORD_CHARS + " finalneedle")
        self.insert("entry", "large-alias", aliases=["a" * (search_index.MAX_KEY_CHARS + 1)])
        result = self.build()
        self.assertEqual(result["fallback_records"], {"entry": 1, "entity": 1})
        self.assertEqual(self.candidates("entity", "finalneedle"), {"huge"})
        self.assertEqual(self.candidates("entity", "unrelated"), {"huge"})
        self.assertEqual(self.candidates("entry", "unrelated"), {"large-alias"})
        for query in ("x" * (search_index.MAX_QUERY_CHARS + 1), "word " * (search_index.MAX_QUERY_WORDS + 1)):
            self.assertIsNone(self.candidates("entry", query))
            self.assertIsNone(self.candidates("entity", query))
        for threshold in ("MAX_RECORD_KEYS", "MAX_RECORD_KEY_BYTES"):
            with self.subTest(threshold=threshold), mock.patch.object(search_index, threshold, 1):
                self.assertIsNone(search_index._record_keys({"id": "x", "jira_key": None,
                                                            "aliases": '["another"]'}, "entry"))

    def test_missing_trigger_or_future_version_falls_back_readonly(self):
        self.insert("entity", "one")
        self.build()
        self.conn.execute("DROP TRIGGER richi_search_entities_update")
        self.assertFalse(search_index.status(self.conn)["available"])
        self.assertIsNone(self.candidates("entity", "one"))
        self.build()
        self.conn.execute("UPDATE metadata SET value = '999' WHERE key = ?", (search_index.VERSION_KEY,))
        before = self.snapshot(["sqlite_master", "metadata", search_index.KEYS])
        with closing(memory.connect(self.path, readonly=True)) as readonly, readonly:
            self.assertIsNone(self.candidates("entry", "one", readonly))
            self.assertEqual(search_index.status(readonly)["status"], "unsupported")
        with memory.transaction(self.conn), self.assertRaises(memory.MemoryError):
            search_index.build(self.conn, memory)
        self.assertEqual(self.snapshot(before), before)

    def test_first_build_refuses_unowned_schema_collision(self):
        self.conn.execute("CREATE TABLE " + search_index.KEYS + " (valuable TEXT)")
        self.conn.execute("INSERT INTO " + search_index.KEYS + " VALUES ('keep')")
        before = self.snapshot(["sqlite_master", search_index.KEYS, "metadata"])
        with memory.transaction(self.conn), self.assertRaises(memory.MemoryError):
            search_index.build(self.conn, memory)
        self.assertEqual(self.snapshot(before), before)

    def test_term_counts_look_up_entries_by_rowid_after_fts_matches(self):
        self.check_term_counts(indexed=True, early_stats=False)

    def test_term_counts_after_growth_without_state_index(self):
        self.check_term_counts(indexed=False, early_stats=True)

    def test_term_counts_after_growth_with_state_index(self):
        self.check_term_counts(indexed=True, early_stats=True)

    def check_term_counts(self, *, indexed, early_stats):
        if not recall.table_exists(self.conn, "entries_fts"):
            self.skipTest("FTS5 unavailable")
        self.insert("entry", "one", title="Receipt transport")
        if indexed:
            self.build()
        if early_stats:
            # A store optimized before import can retain a one-row estimate.
            self.conn.execute("ANALYZE entries")
        self.insert("entry", "two", title="Transport")
        self.insert("entry", "three", title="Receipt", summary="Pending", knowledge_state="hypothesis")
        terms = ["transport", "receipt", "pending"]
        for states in (["confirmed"], ["confirmed", "hypothesis"]):
            with self.subTest(states=states):
                db = mock.Mock(wraps=self.conn)
                actual = recall.term_weights(db, terms, states, has_fts=True)
                self.assertEqual(actual, recall.term_weights(self.conn, terms, states, has_fts=False))

                # The total can use a state index. Each term should visit entries
                # by rowid instead of probing FTS5 once per admissible entry.
                sql, params = db.execute.call_args.args
                plan = [row[3] for row in self.conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
                lookups = [step for step in plan if "INTEGER PRIMARY KEY" in step]
                self.assertEqual(len(lookups), len(terms), plan)

    def test_prefix_and_state_kind_filters_have_index_plans(self):
        from richi import query_filters

        self.insert("entity", "unicode", title="Ёлка Straße")
        self.insert("entry", "earlier", updated_at="2026-09-21T09:00:00+02:00")
        self.insert("entry", "later", updated_at="2026-09-21T08:00:00Z")
        self.build()
        plan = " ".join(row[3] for row in self.conn.execute(
            "EXPLAIN QUERY PLAN SELECT r.id FROM " + search_index.KEYS + " k JOIN " + search_index.RECORDS +
            " r ON r.record = k.record WHERE k.field = ? AND k.key >= ? AND k.key < ?",
            (search_index.FIELDS["entity"]["token"], "str", "sts")))
        self.assertIn("SEARCH", plan)
        self.assertIn("PRIMARY KEY", plan)
        self.assertNotIn("SCAN", plan)
        self.assertEqual(self.candidates("entity", "STRASS"), {"unicode"})
        self.assertEqual(self.candidates("entity", "ел"), {"unicode"})
        selected = query_filters.parse(
            "knowledge_state = 'confirmed' AND kind = 'note' AND updated_at >= '2026-09-21T07:30:00Z'",
            memory)
        selected.prepare(self.conn)
        clause, params = selected.sql("entry")
        sql = "SELECT e.id FROM entries e WHERE " + clause
        self.assertEqual([row[0] for row in self.conn.execute(sql, params)], ["later"])
        plan = " ".join(row[3] for row in self.conn.execute("EXPLAIN QUERY PLAN " + sql, params))
        self.assertIn("richi_search_entries_state_kind", plan)
        self.assertIn("knowledge_state=? AND kind=?", plan)

    def test_qualified_and_native_ids_remain_ambiguous_without_duplicate_keys(self):
        for family in ("entry", "entity"):
            self.insert(family, "anchor")
            self.insert(family, family + ":anchor")
        self.build()
        for family in ("entry", "entity"):
            with self.subTest(family=family):
                self.assertEqual(self.candidates(family, family + ":anchor"), {"anchor", family + ":anchor"})
                self.assertEqual(self.candidates(family, family + ":" + family + ":anchor"), {family + ":anchor"})
                self.assertEqual(self.conn.execute("SELECT count(*) FROM " + search_index.KEYS + " WHERE field = ?",
                                                  (search_index.FIELDS[family]["id"],)).fetchone()[0], 2)

    def test_metadata_only_writes_do_not_rebuild_keys_or_hydrate_text(self):
        self.insert("entry", "one", aliases=["Before alias"])
        self.insert("entity", "two", title="Beforeterm")
        self.build()
        before = self.snapshot([search_index.KEYS, search_index.RECORDS, search_index.DIRTY])
        statements = []
        self.conn.set_trace_callback(statements.append)
        with mock.patch.object(search_index, "_record_keys", side_effect=AssertionError("metadata parsed")):
            for table, identity in (("entries", "one"), ("entities", "two")):
                record = dict(self.conn.execute("SELECT * FROM " + table + " WHERE id = ?", (identity,)).fetchone())
                record.update(verified_at="2026-10-25", sources='[{"reference":"test://new-evidence"}]')
                memory.upsert(self.conn, table, tuple(record), record)
        self.conn.set_trace_callback(None)
        self.assertEqual(self.snapshot(before), before)
        self.assertFalse(any(sql.startswith("SELECT id, ") for sql in statements), statements)
        self.assertEqual(self.candidates("entity", "beforeterm"), {"two"})

    def test_metadata_edit_still_refreshes_existing_old_writer_dirt(self):
        self.insert("entry", "one", aliases=["Before alias"])
        self.build()
        self.conn.execute("UPDATE entries SET aliases = '[\"After alias\"]' WHERE id = 'one'")
        record = dict(self.conn.execute("SELECT * FROM entries WHERE id = 'one'").fetchone())
        record["verified_at"] = "2026-10-25"
        memory.upsert(self.conn, "entries", tuple(record), record)
        self.assertEqual(search_index.status(self.conn)["dirty"]["entry"], 0)
        self.assertEqual(self.candidates("entry", "Before alias"), set())
        self.assertEqual(self.candidates("entry", "After alias"), {"one"})

    def test_oversized_fallback_retries_only_after_an_indexed_change(self):
        self.insert("entity", "huge", summary="x" * (search_index.MAX_RECORD_CHARS + 1))
        self.build()
        self.conn.execute("UPDATE entities SET verified_at = '2026-10-25' WHERE id = 'huge'")
        with mock.patch.object(search_index, "_record_keys", side_effect=AssertionError("metadata parsed")):
            search_index.refresh_record(self.conn, "entities", "huge")
        self.assertEqual(self.candidates("entity", "anything"), {"huge"})
        self.conn.execute("UPDATE entities SET summary = 'Smallterm' WHERE id = 'huge'")
        search_index.refresh_record(self.conn, "entities", "huge")
        self.assertEqual(search_index.status(self.conn)["dirty"]["entity"], 0)
        self.assertEqual(self.candidates("entity", "smallterm"), {"huge"})
        self.assertEqual(self.candidates("entity", "anything"), set())

    def test_explicit_v1_index_upgrade_and_failed_upgrade_preserve_knowledge(self):
        self.insert("entry", "one", aliases=["Preserved alias"])
        self.conn.execute("CREATE TABLE " + search_index.KEYS +
                          " (family TEXT, field TEXT, key TEXT, id TEXT, PRIMARY KEY(family,field,key,id)) WITHOUT ROWID")
        self.conn.execute("CREATE INDEX " + search_index.KEYS + "_record ON " + search_index.KEYS + " (family,id)")
        self.conn.execute("CREATE TABLE " + search_index.DIRTY +
                          " (family TEXT, id TEXT, reason TEXT DEFAULT 'write', PRIMARY KEY(family,id)) WITHOUT ROWID")
        self.conn.execute("INSERT INTO " + search_index.KEYS + " VALUES ('entry','id','one','one')")
        self.conn.execute("INSERT INTO metadata VALUES (?, '1')", (search_index.VERSION_KEY,))
        before = self.snapshot(["entries", "metadata", "sqlite_master", search_index.KEYS, search_index.DIRTY])
        self.assertIsNone(self.candidates("entry", "Preserved alias"))
        self.assertFalse(search_index.status(self.conn)["available"])
        self.assertEqual(self.snapshot(before), before)
        with memory.transaction(self.conn), mock.patch.object(search_index, "_record_keys", side_effect=RuntimeError("abort")):
            with self.assertRaisesRegex(RuntimeError, "abort"):
                search_index.build(self.conn, memory)
        self.assertEqual(self.snapshot(before), before)
        self.assertEqual(self.build()["version"], "2")
        self.assertEqual(self.snapshot(["entries"])["entries"], before["entries"])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], memory.SCHEMA)
        self.assertEqual(self.candidates("entry", "Preserved alias"), {"one"})

    def test_v1_upgrade_does_not_drop_an_unowned_new_record_map(self):
        self.conn.execute("INSERT INTO metadata VALUES (?, '1')", (search_index.VERSION_KEY,))
        self.conn.execute("CREATE TABLE " + search_index.RECORDS + " (valuable TEXT)")
        self.conn.execute("INSERT INTO " + search_index.RECORDS + " VALUES ('keep')")
        before = self.snapshot(["sqlite_master", "metadata", search_index.RECORDS])
        with memory.transaction(self.conn), self.assertRaises(memory.MemoryError):
            search_index.build(self.conn, memory)
        self.assertEqual(self.snapshot(before), before)

    def test_record_map_survives_source_rowid_change_and_reuse(self):
        # Graph-v1 has no node references that would otherwise prohibit deletion.
        path = self.path.with_name("rowids.sqlite3")
        conn = memory.connect(path, create=True)
        self.addCleanup(conn.close)
        memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
        conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
        conn.execute("PRAGMA user_version = 1")
        for identity in ("removed", "survivor"):
            conn.execute("INSERT INTO entries (id, kind, title, summary, knowledge_state, created_at, updated_at) "
                         "VALUES (?, 'note', 'Title', 'Summary', 'hypothesis', '2026-09-20', '2026-09-20')", (identity,))
        with memory.transaction(conn):
            search_index.build(conn, memory)
        mapping = dict(conn.execute("SELECT id, record FROM " + search_index.RECORDS))
        conn.execute("DELETE FROM entries WHERE id = 'removed'")
        conn.execute("VACUUM")
        self.assertEqual(dict(conn.execute("SELECT id, record FROM " + search_index.RECORDS)), mapping)
        search_index.refresh_record(conn, "entries", "removed")
        conn.execute("INSERT INTO entries (rowid, id, kind, title, summary, knowledge_state, created_at, updated_at) "
                     "VALUES (100, 'replacement', 'note', 'Title', 'Summary', 'hypothesis', '2026-09-20', '2026-09-20')")
        search_index.refresh_record(conn, "entries", "replacement")
        # Explicit rowid updates, like storage compaction, do not change IDs or
        # indexed fields; lookup must remain independent of either operation.
        conn.execute("UPDATE entries SET rowid = 200 WHERE id = 'survivor'")
        for identity in ("survivor", "replacement"):
            self.assertEqual(search_index.entry_ids(conn, identity, []), {identity})
        self.assertEqual(search_index.entry_ids(conn, "removed", []), set())
        self.assertEqual(list(conn.execute("PRAGMA foreign_key_check")), [])

    def test_v1_writers_rename_delete_and_explicit_latest_migration_remain_safe(self):
        path = self.path.with_name("v1.sqlite3")
        conn = memory.connect(path, create=True)
        self.addCleanup(conn.close)
        memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
        conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
        conn.execute("PRAGMA user_version = 1")
        conn.execute("INSERT INTO entries (id, kind, title, summary, knowledge_state, created_at, updated_at) "
                     "VALUES ('old', 'note', 'Title', 'Summary', 'hypothesis', '2026-09-20', '2026-09-20')")
        with memory.transaction(conn):
            self.assertEqual(search_index.build(conn, memory)["dirty"], {"entry": 0})
        conn.execute("UPDATE entries SET id = 'new' WHERE id = 'old'")
        self.assertEqual({row[0] for row in conn.execute("SELECT id FROM " + search_index.DIRTY)}, {"old", "new"})
        self.assertEqual(search_index.entry_ids(conn, "unknown", []), {"old", "new"})
        search_index.refresh_record(conn, "entries", "old")
        search_index.refresh_record(conn, "entries", "new")
        conn.execute("DELETE FROM entries WHERE id = 'new'")
        self.assertIn("new", search_index.entry_ids(conn, "unknown", []))
        search_index.refresh_record(conn, "entries", "new")
        self.assertEqual(search_index.entry_ids(conn, "new", []), set())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        graph.migrate(conn, path, memory)
        self.assertFalse(search_index.status(conn)["available"])
        with memory.transaction(conn):
            self.assertTrue(search_index.build(conn, memory)["available"])
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], memory.SCHEMA)


if __name__ == "__main__":
    unittest.main()
