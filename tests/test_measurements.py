"""Compatibility of cited measurements with rollback, compact readers and full replacements."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi import compact, graph, measurements, memory, recall, retrieval_tools, search_index, task_brief


class MeasurementTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "memory.sqlite3"
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.db)
        self.rows = [{"metric": "deadline completion", "value": str(i), "unit": "complete RPCs",
                      "sample": "560 per mode, " + "paired batches " * 10} for i in range(100)]
        self.citation = {"reference": "test://calculation", "locator": "table:3"}
        self.source = dict(self.citation, measurements=self.rows)

    def put(self, kind, payload):
        with memory.transaction(self.conn):
            if kind == "entry":
                return memory.entry_put(self.conn, payload)
            return graph.put(self.conn, payload, kind, memory)

    def test_brief_recovers_exact_units_from_written_quantities_and_symbols(self):
        cases = (
            ("power", "metric", "Conversion at 5MW", ("MW", "5MW", "5 MW")),
            ("current", "sample", "Load at 7 A", ("A", "7A", "7 A")),
            ("fraction", "unit", "%", ("%", "92%")),
            ("temperature", "unit", "°C", ("°C", "92 °C")),
            ("milli", "sample", "Elapsed at 13 ms baseline", ("ms", "13ms", "13 ms")),
            ("mega", "sample", "Elapsed at 13 Ms baseline", ("Ms", "13Ms", "13 Ms")),
        )

        def add(identity, field, text):
            row = {"metric": "Sensor", "value": "92", "unit": "points", "sample": "Trial"}
            row[field] = text
            self.put("entry", {"id": identity, "kind": "experiment", "title": "Trial", "summary": "Observation",
                               "knowledge_state": "confirmed", "sources": [
                                   {"reference": "test://" + identity, "measurements": [row]}]})

        def results(question):
            args = SimpleNamespace(query=question, limit=4, max_chars=16000)
            return [(card["id"], card["measurements"][0]["source"]["reference"])
                    for card in task_brief.brief(self.conn, args, memory, self.db)["results"]]

        add("other", "metric", "Conversion at 5 mW")
        for key, field, text, _ in cases:
            add(key, field, text)
        for indexed in (False, True):
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for key, _, _, questions in cases:
                for question in questions:
                    with self.subTest(indexed=indexed, question=question):
                        self.assertEqual(results(question), [(key, "test://" + key)])

    def get(self, kind, history=False):
        if kind == "entry":
            return memory.entry_get(self.conn, "shared", history)
        return graph.get(self.conn, kind, "shared", memory, history)

    def test_bare_written_symbols_require_the_recorded_case_in_both_directions(self):
        def save(samples):
            sources = [{"reference": "test://reading/" + str(index), "measurements": [
                {"metric": "Efficiency", "value": "92", "unit": "%", "sample": sample}]}
                       for index, sample in enumerate(samples, 1)]
            self.put("entry", {"id": "trial", "kind": "experiment", "title": "Trial", "summary": "Observation",
                               "knowledge_state": "confirmed", "sources": sources})

        def brief(query):
            args = SimpleNamespace(query=query, limit=4, max_chars=16000)
            return task_brief.brief(self.conn, args, memory, self.db)["results"]

        for indexed in (False, True):
            for written, other in (("Mbps", "MBps"), ("MBps", "Mbps"), ("Mbar", "mbar"), ("mbar", "Mbar"),
                                   ("mmol", "Mmol"), ("Mrad", "mrad")):
                with self.subTest(written=written, other=other, indexed=indexed):
                    baseline = ["Measured at 5 " + written] * 8
                    save(baseline)
                    if indexed:
                        with memory.transaction(self.conn):
                            search_index.build(self.conn, memory)
                    self.assertEqual(brief(other), [])
                    stored, = brief(written)
                    self.assertEqual(stored["measurements"][0]["source"]["reference"], "test://reading/1")
                    save(baseline + ["Measured at 5 " + other])
                    if indexed:
                        with memory.transaction(self.conn):
                            search_index.build(self.conn, memory)
                    matched, = brief(other)
                    row = matched["measurements"][0]
                    self.assertEqual((row["source_index"], row["source"]["reference"]), (9, "test://reading/9"))

            save(["50 baseline requests"] * 8 + ["50 warm requests, 50 новых запросов and 5 replays"])
            if indexed:
                with memory.transaction(self.conn):
                    search_index.build(self.conn, memory)
            for word in ("Warm", "war", "Новых", "нов", "REPLAYS", "replay"):
                with self.subTest(word=word, indexed=indexed):
                    matched, = brief(word)
                    self.assertEqual(matched["measurements"][0]["source_index"], 9)

    def create(self):
        for kind in ("entry", "entity", "edge"):
            fields = ({"kind": "metric", "title": "Unrelated trial", "summary": "A related experiment."}
                      if kind == "entity" else {"kind": "task", "title": "Lexical needle", "summary": "A package check."})
            if kind == "edge":
                fields = {"kind": "informs", "from_ref": "entry:shared", "to_ref": "entity:shared", "description": "Evidence"}
            self.put(kind, dict(fields, id="shared", sources=[self.source], knowledge_state="confirmed"))

    def legacy_edit(self, kind, **edits):
        # A pre-annotation Richi reads only the base columns. Its normal CAS write
        # replaces those columns and records the before/after it saw in history.
        table = {"entry": "entries", "entity": "entities", "edge": "graph_edges"}[kind]
        history, key = measurements.HISTORY[kind]
        before = self.get(kind)
        raw = self.conn.execute("SELECT sources FROM " + table + " WHERE id = 'shared'").fetchone()[0]
        before["sources"] = json.loads(raw)
        self.assertTrue(all("measurements" not in source for source in before["sources"]))
        after = dict(before, updated_at=memory.next_updated_at(before["updated_at"]), **edits)
        fields = list(edits) + ["updated_at"]
        with memory.transaction(self.conn):
            self.conn.execute("UPDATE " + table + " SET " + ",".join(field + " = ?" for field in fields) +
                              " WHERE id = ? AND updated_at = ?",
                              [memory.dumps(after[field]) if field == "sources" else after[field] for field in fields] +
                              ["shared", before["updated_at"]])
            self.conn.execute("INSERT INTO " + history + "(" + key + ",changed_at,before_json,after_json) "
                              "VALUES (?, ?, ?, ?)", ("shared", after["updated_at"], memory.dumps(before), memory.dumps(after)))

    def test_rollback_can_edit_without_erasing_or_transferring_observations(self):
        self.create()
        for kind in ("entry", "entity", "edge"):
            with self.subTest(kind=kind):
                before = self.get(kind)
                self.legacy_edit(kind, **{("description" if kind == "edge" else "title"): "Editorial change"})
                self.assertEqual(self.get(kind)["sources"], [self.source])
                fields = {k: v for k, v in before.items() if k not in ("updated_at", "created_at")}
                with self.assertRaisesRegex(memory.MemoryError, "conflict"):
                    self.put(kind, dict(fields, expected_updated_at=before["updated_at"]))
                self.legacy_edit(kind, sources=[{"reference": "test://other-calculation"}])
                self.legacy_edit(kind, sources=[self.citation])
                current = self.get(kind, history=True)
                self.assertEqual(current["sources"], [self.citation])
                self.assertEqual(current["history"][0]["after"]["sources"], [self.source])
                with memory.transaction(self.conn, write=False):
                    headers = [dict(self.citation)]
                    measurements.restore(self.conn, kind, dict(current, sources=headers), counts_only=True)
                    measurements.preview_rows(self.conn, kind, "shared", headers)
                    self.assertEqual(headers, [self.citation])

    def test_compact_summaries_keep_exact_hit_and_cited_neighbor(self):
        self.create()
        args = SimpleNamespace(query="Lexical needle", project=None, limit=8, max_chars=16000,
                               include_hypotheses=False, include_superseded=False)
        witness = dict(self.citation, measurements_omitted=len(self.rows))
        output = recall.recall(self.conn, args, memory)
        self.assertEqual({card["ref"] for card in output["results"]}, {"entry:shared", "entity:shared"})
        self.assertEqual(output["edges"][0]["sources"], [witness])
        self.assertTrue(output["truncated"])
        for card in output["results"]:
            self.assertEqual(card["sources"], [witness])
        view = compact.fit_response({"entry": compact.card(self.get("entry"), "entry:shared")}, 16000)
        self.assertEqual(view["entry"]["sources"], [witness])
        result = task_brief.brief(self.conn, args, memory, self.db)
        self.assertEqual({card["ref"] for card in result["results"]}, {"entry:shared", "entity:shared"})
        for card in result["results"]:
            row = card["measurements"][0]
            self.assertEqual(row["source"], self.citation)
            self.assertEqual(card["connections"][0]["sources"], [witness])

    def test_development_inline_source_is_read_and_normalized_on_unchanged_put(self):
        self.create()
        with memory.transaction(self.conn):
            self.conn.execute("DELETE FROM metadata WHERE key IN (?, ?)", (measurements.KEY_PREFIX + "entry:shared",
                                                                          measurements.INFO_PREFIX + "entry:shared"))
            self.conn.execute("UPDATE entries SET sources = ? WHERE id = 'shared'", (memory.dumps([self.source]),))
        before = self.get("entry")
        self.assertEqual(before["sources"], [self.source])
        payload = {k: v for k, v in before.items() if k not in ("updated_at", "created_at")}
        self.assertEqual(self.put("entry", payload)["status"], "unchanged")
        self.legacy_edit("entry", title="Edited after rollback")
        self.assertEqual(self.get("entry")["sources"], [self.source])

    def test_preview_reads_once_and_uses_one_limit_across_late_sources(self):
        long_row = dict(self.rows[0], sample="x" * 1000)
        sources = [{"reference": "test://trial/" + str(i), "measurements": [long_row]} for i in range(11)]
        sources[9]["measurements"].append(self.rows[0])
        sources[10]["measurements"].extend(self.rows[1:3])
        self.put("entry", {"id": "shared", "kind": "experiment", "title": "Trial",
                           "summary": "Recorded observations", "sources": sources})

        def without_json(sql, params):
            if "json_each" in sql:
                raise sqlite3.OperationalError("no such table: json_each")
            return self.conn.execute(sql, params)

        formats = ["fallback", "inline"]
        try:
            self.conn.execute("SELECT 1 FROM json_each('[]')")
        except sqlite3.OperationalError as exc:
            if "no such " not in str(exc):
                raise
        else:
            formats.append("json1")

        for storage in formats:
            with self.subTest(storage=storage), memory.transaction(self.conn, write=False):
                conn = SimpleNamespace(execute=without_json) if storage == "fallback" else self.conn
                headers = ([dict(source) for source in sources] if storage == "inline" else
                           memory.entry_get(self.conn, "shared", counts_only=True)["sources"])
                statements = []
                self.conn.set_trace_callback(statements.append)
                try:
                    measurements.preview_rows(conn, "entry", "shared", headers)
                finally:
                    self.conn.set_trace_callback(None)
                reads = [sql for sql in statements if measurements.KEY_PREFIX in sql]
                self.assertEqual(len(reads), 0 if storage == "inline" else 1)
                if storage == "json1":
                    self.assertIn("json_each", reads[0])
                self.assertFalse(any("measurements" in source for source in headers))
                self.assertEqual([source["measurements_omitted"] for source in headers], [1] * 9 + [2, 3])
                self.assertEqual([(i, s["measurement_preview"]) for i, s in enumerate(headers)
                                  if s.get("measurement_preview")], [(9, self.rows[:1]), (10, self.rows[1:2])])

    def test_full_graph_keeps_measurements_once_per_owner_for_both_storage_formats(self):
        self.create()
        projects = ["first", "second"]
        entry = {key: value for key, value in self.get("entry").items() if key not in {"created_at", "updated_at"}}
        sources = [{"reference": "test://background"}, {"reference": "test://notes"}, self.source]
        with memory.transaction(self.conn):
            for project in projects:
                memory.project_put(self.conn, {"id": project, "name": project})
            memory.entry_put(self.conn, dict(entry, sources=sources, project_ids=projects))
        for inline in (False, True):
            if inline:
                with memory.transaction(self.conn):
                    self.conn.execute("DELETE FROM metadata WHERE key IN (?, ?)",
                                      (measurements.KEY_PREFIX + "entry:shared", measurements.INFO_PREFIX + "entry:shared"))
                    self.conn.execute("UPDATE entries SET sources = ? WHERE id = 'shared'", (memory.dumps(sources),))
            with self.subTest(inline=inline), patch.object(memory, "entry_record", wraps=memory.entry_record) as read:
                exported = graph.export(self.conn, SimpleNamespace(action="export"), memory)
                self.assertEqual(read.call_count, 1)
                nodes = {node["id"]: node for node in exported["nodes"]}
                self.assertEqual(nodes["entry:shared"]["sources"], sources)
                self.assertEqual(nodes["entity:shared"]["sources"], [self.source])
                explicit, = [edge for edge in exported["edges"] if edge["origin"] == "explicit"]
                self.assertEqual(explicit["sources"], [self.source])
                memberships = [edge for edge in exported["edges"] if edge["origin"] == "entry_project"]
                self.assertEqual(len(memberships), len(projects))
                for edge in memberships:
                    self.assertEqual(edge["sources_ref"], "entry:shared")
                    self.assertEqual(edge["sources"], sources[:2] + [dict(self.citation, measurements_omitted=100)])

    def test_full_graph_preserves_plain_membership_payload_across_upgrade(self):
        memory.project_put(self.conn, {"id": "local", "name": "Local"})
        entry = {"id": "plain", "kind": "task", "title": "Trial", "summary": "No measurements",
                 "knowledge_state": "confirmed", "sources": [self.citation], "project_ids": ["local"]}
        self.put("entry", entry)
        for args in (SimpleNamespace(action="export"),
                     SimpleNamespace(action="neighbors", ref="entry:plain", depth=1, limit=8)):
            with self.subTest(action=args.action):
                edge, = graph.export(self.conn, args, memory)["edges"]
                self.assertEqual(edge["sources"], [self.citation])
                self.assertNotIn("sources_ref", edge)

    def test_fetch_measures_detached_observations_before_decoding_any_owner(self):
        self.rows[0]["sample"] = "x" * 900000
        self.create()
        refs = [kind + ":shared" for kind in ("entry", "entity", "edge")]
        args = SimpleNamespace(command="fetch", refs=refs, max_chars=4000)
        with patch.object(memory, "entry_get", side_effect=AssertionError("loaded oversized entry")), \
             patch.object(graph, "get", side_effect=AssertionError("loaded oversized graph record")):
            results = retrieval_tools.run(self.conn, args, memory)["results"]
        self.assertEqual([r["status"] for r in results], ["read_limit"] * 3)
        self.assertTrue(all(r["stored_chars"] > 900000 for r in results))
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            args = SimpleNamespace(query="Lexical needle", project=None, limit=8, max_chars=4000,
                                   include_hypotheses=False, include_superseded=False)
            response = recall.recall(self.conn, args, memory)
            self.assertTrue(response["results"])
            compact_record = memory.entry_get(self.conn, "shared", counts_only=True)
            self.assertEqual(compact_record["sources"][0]["measurements_omitted"], 100)
        finally:
            self.conn.set_trace_callback(None)
        self.assertFalse(any("SELECT value FROM metadata" in sql and measurements.KEY_PREFIX in sql
                             for sql in statements))
        self.legacy_edit("entry", sources=[{"reference": "test://replacement"}])
        result = retrieval_tools.run(self.conn, SimpleNamespace(command="fetch", refs=["entry:shared"], max_chars=4000), memory)
        self.assertEqual(result["results"][0]["status"], "found")
        self.assertEqual(result["results"][0]["record"]["sources"], [{"reference": "test://replacement"}])

    def test_fetch_accounts_for_history_read_after_rollback(self):
        self.create()
        self.legacy_edit("entry", title="z" * 900000)
        self.legacy_edit("entry", title="Short again")
        args = SimpleNamespace(command="fetch", refs=["entry:shared"], max_chars=4000)
        with patch.object(memory, "entry_get", side_effect=AssertionError("decoded oversized history")):
            result, = retrieval_tools.run(self.conn, args, memory)["results"]
        self.assertEqual(result["status"], "read_limit")
        self.assertGreater(result["stored_chars"], 900000)
        self.assertEqual(self.get("entry")["sources"], [self.source])
