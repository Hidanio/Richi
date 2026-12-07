"""Acceptance tests for `richi search-index lexize` and `(start_char, end_char)` spans."""

from contextlib import closing
import json
from urllib.request import Request
import unittest
from unittest import mock

import test_artifact_storage
import test_semantic_index
from richi import graph, memory, output, recall, semantic_index


class LexizeAndSpanTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def test_lexize_matches_recall_scoring_guards_stems_issue_keys_and_short_links(self):
        pub = self.store.publish()
        short_file = self.store.art("shorten", pub["files"][0]["uri"])["short_uri"]
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(
                conn,
                {
                    "id": "task:DEMO-17",
                    "kind": "task",
                    "jira_key": "DEMO-17",
                    "title": "Прогрев пула соединений",
                    "summary": "Исследовали кэширование соединений при холодном старте сервиса.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [
                        {
                            "type": "artifact",
                            "reference": pub["files"][0]["uri"],
                            "sha256": pub["files"][0]["sha256"],
                        },
                        {
                            "type": "code",
                            "reference": "src/richi/connection_pool.py",
                            "locator": "PoolManager.warmup",
                        },
                    ],
                },
            )
            memory.entry_put(
                conn,
                {
                    "id": "note:guarded",
                    "kind": "note",
                    "title": "Прогрев кэша",
                    "summary": "Общая заметка про прогрев без нужного модуля.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [{"reference": "https://example.org/notes"}],
                },
            )

        self.store.run_cli("search-index", "build")
        q_report = self.store.run_cli(
            "search-index", "lexize", f"Почему DEMO17 менял connection_pool.py и {short_file}"
        )
        self.assertEqual(q_report["view"], "lexize")
        self.assertEqual([k["key"] for k in q_report["query"]["issue_keys"]], ["demo-17"])
        self.assertNotIn("ra", [t["token"] for t in q_report["query"]["tokens"]])
        anchor_keys = {a["key"] for a in q_report["query"]["source_anchors"]}
        self.assertIn("connection_pool.py", anchor_keys)
        self.assertIn(pub["files"][0]["uri"].casefold(), anchor_keys)
        self.assertTrue(any(t["stopword"] for t in q_report["query"]["tokens"] if t["token"] == "почему"))

        # Guard verdict on an excluded record must match `recall --expect` 1-to-1 (subject_guard AND coverage_guard).
        for query, expected_guard in (
            ("прогрев UnrecordedEngineX", "subject_guard"),
            ("прогрев kubernetes cassandra zookeeper", "coverage_guard"),
        ):
            recalled = self.store.run_cli("recall", query, "--expect", "entry:note:guarded")
            inspected = self.store.run_cli("search-index", "lexize", query, "--ref", "entry:note:guarded")
            self.assertEqual(
                inspected["record"]["guards"]["direct_rejection"],
                recalled["explain"]["expected"]["outcome"],
                query,
            )
            self.assertEqual(inspected["record"]["guards"]["direct_rejection"], expected_guard)

        # R2-A4: Entry beyond `CANDIDATE_LIMIT` shortlist reports `fts_not_shortlisted` identically to `recall --expect`!
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            for idx in (1, 2):
                memory.entry_put(conn, {
                    "id": f"note:shortlist-{idx}",
                    "kind": "note",
                    "title": "Shortlist needleprobe" if idx == 1 else "Other card",
                    "summary": "Contains needleprobe body.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                })
        with mock.patch.object(recall, "CANDIDATE_LIMIT", 1):
            exp_fts = self.store.run_cli("recall", "needleprobe", "--expect", "entry:note:shortlist-2")
            self.assertEqual(exp_fts["explain"]["expected"]["outcome"], "fts_not_shortlisted")
            lex_fts = self.store.run_cli("search-index", "lexize", "needleprobe", "--ref", "entry:note:shortlist-2")
            self.assertEqual(lex_fts["record"]["guards"]["direct_rejection"], "fts_not_shortlisted")

        # Anchor match clears subject_guard and does NOT fabricate prose `term_points`; stemmed word earns 0.75x!
        hit_inspect = self.store.run_cli(
            "search-index", "lexize", "прогрев соединениями connection_pool.py", "--ref", "entry:task:DEMO-17"
        )
        self.assertIsNone(hit_inspect["record"]["guards"]["direct_rejection"])
        self.assertIn("connection_pool.py", hit_inspect["record"]["matched_anchors"])
        self.assertEqual(hit_inspect["record"]["fields"]["title"]["points"], 21.0)
        self.assertEqual(hit_inspect["record"]["scoring"]["term_points"]["соединениями"], 10.5)
        self.assertEqual(hit_inspect["record"]["scoring"]["term_points"]["connection_pool.py"], 0.0)
        self.assertGreater(hit_inspect["record"]["scoring"]["score"], 35)

        # Foreign `--project-path` must not disclose canonical URIs, source_anchors, OR matched_anchors (M18)!
        other_path = self.store.root / "other"
        foreign_lex = self.store.run_cli("--project-path", other_path, "search-index", "lexize", short_file)
        self.assertEqual(
            foreign_lex["query"]["source_anchors"],
            [{"label": short_file, "key": short_file.casefold(), "hex_prefix": False}],
        )
        foreign_file_name = pub["files"][0]["path"]
        foreign_entity_lex = self.store.run_cli(
            "--project-path", other_path, "search-index", "lexize", foreign_file_name, "--ref", "entity:artifact:bench"
        )
        self.assertEqual(foreign_entity_lex["record"]["source_anchors"], [])
        self.assertEqual(foreign_entity_lex["record"]["matched_anchors"], [])
        self.assertFalse(
            any(r.startswith("source_anchor:") for r in foreign_entity_lex["record"]["scoring"]["reasons"])
        )

        # Tight `--max-chars 2000` budget bounds even worst-case 2000-char queries and 50-anchor queries (B-6)!
        for stressful_query in (
            '"' * 2000,
            ("проверка " * 220).strip(),
            " ".join(f"mod_{i:02d}.py" for i in range(60)),
        ):
            tight_q = self.store.run_cli("search-index", "lexize", stressful_query, "--max-chars", 2000)
            self.assertLessEqual(tight_q["budget"]["output_chars"], 2000)
            self.assertEqual(len(output.rendered(tight_q)), tight_q["budget"]["output_chars"])
            self.assertTrue(tight_q["truncated"])
            tight_ref = self.store.run_cli(
                "search-index", "lexize", stressful_query, "--ref", "entry:task:DEMO-17", "--max-chars", 2000
            )
            self.assertLessEqual(tight_ref["budget"]["output_chars"], 2000)
            self.assertEqual(len(output.rendered(tight_ref)), tight_ref["budget"]["output_chars"])
            self.assertTrue(tight_ref["truncated"])
        self.store.assertCode("not_found", self.store.run_cli, "search-index", "lexize", "test", "--ref", "entry:absent")

    def test_fragment_spans_persist_non_null_end_char_and_drive_read_order_passages(self):
        for summary in ("", "Короткий текст.", "АБВГД " * 700):
            spans = semantic_index.fragment_spans(summary)
            self.assertTrue(spans)
            for start, end, body in spans:
                self.assertEqual(summary[start:end], body)
                self.assertGreaterEqual(end, start)
            self.assertEqual(spans[-1][1], len(summary))

        sem = test_semantic_index.SemanticIndexTests()
        self.addCleanup(sem.doCleanups)
        sem.setUp()
        long_summary = ("Вводный блок. " * 10) + "Прогрев кэша ночью перед пиком. " + ("Хвостовой текст. " * 12)
        sem.put("entry", [sem.entry("fact:span", title="Расписание", summary=long_summary)])

        # Simulate an older v2 semantic table without `end_char` column, then build and verify `end_char IS NOT NULL` (M16)!
        with closing(memory.connect(sem.db)) as conn, memory.transaction(conn):
            conn.execute(
                "CREATE TABLE " + semantic_index.TABLE + " (ref TEXT NOT NULL, position INTEGER NOT NULL, "
                "start INTEGER NOT NULL, content_hash TEXT NOT NULL, vector BLOB NOT NULL, "
                "PRIMARY KEY (ref, position)) WITHOUT ROWID"
            )
            for k, v in (("version", semantic_index.VERSION), ("endpoint", sem.endpoint),
                         ("model", "fake-embed"), ("template", "plain"), ("dims", str(test_semantic_index.DIMS))):
                conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", ("richi_semantic_" + k, v))
        sem.build()
        with closing(memory.connect(sem.db, readonly=True)) as conn:
            stored_spans = conn.execute(
                "SELECT start, end_char FROM " + semantic_index.TABLE + " WHERE ref='entry:fact:span' ORDER BY position"
            ).fetchall()
        self.assertTrue(stored_spans)
        self.assertIsNotNone(stored_spans[0][1])
        self.assertEqual((stored_spans[0][0], stored_spans[0][1]), (0, len(long_summary)))

        # Narrow stored `end_char` to 180 (< FRAGMENT_CHARS=1500 and < len(long_summary)) to verify M17:
        # both candidate `fragment_end` AND `/rerank` document + `read_order` passages MUST honor stored `end_char`!
        with closing(memory.connect(sem.db)) as conn, memory.transaction(conn):
            conn.execute(
                "UPDATE " + semantic_index.TABLE + " SET end_char = 180 WHERE ref = 'entry:fact:span' AND position = 0"
            )
        test_semantic_index.FakeEmbeddings.calls.clear()
        res = sem.recall("quiet cache warm at night", read_order=sem.endpoint, where="id = 'fact:span'")
        cand = next(c for c in res["candidates"] if c["ref"] == "entry:fact:span")
        self.assertEqual((cand["fragment_start"], cand["fragment_end"]), (0, 180))
        rerank_call = test_semantic_index.FakeEmbeddings.calls[-1]
        self.assertIn("documents", rerank_call)
        self.assertEqual(len(rerank_call["documents"][0].split("\n", 1)[1]), 180)
        self.assertEqual(res["read_order"][0]["ref"], "entry:fact:span")
        top_passages = res["read_order"][0]["passages"]
        self.assertTrue(top_passages)
        self.assertEqual((top_passages[0]["start"], top_passages[0]["end"]), (0, 180))
        self.assertEqual(len(top_passages[0]["text"]), 180)
        self.assertGreater(len(long_summary), 300)
        self.assertEqual(sem.cli("check")["derived_indexes"]["semantic_index"], "ok")

        # R2-T4 (M5): Semantic `meaning` leads inside `recall` forward `max_edge_dt` to `semantic_index.view`!
        with closing(memory.connect(sem.db)) as conn, memory.transaction(conn):
            memory.project_put(conn, {"id": "svc", "name": "Svc", "repo_path": str(sem.db.parent / "svc")})
            with mock.patch.object(memory, "now", return_value="2026-01-10T00:00:00Z"):
                graph.put(conn, {
                    "id": "concept:warmup-ru", "kind": "concept", "title": "Концепция прогрева",
                    "summary": "Прогрев кэша ночью перед пиком.", "knowledge_state": "confirmed",
                    "sources": [{"reference": "https://example.test/concept"}],
                }, "entity", memory)
            with mock.patch.object(memory, "now", return_value="2026-06-10T00:00:00Z"):
                graph.put(conn, {
                    "id": "edge:concept-svc", "from_ref": "entity:concept:warmup-ru", "to_ref": "project:svc",
                    "kind": "used_in", "description": "Adopted in June.", "knowledge_state": "confirmed",
                    "sources": [{"reference": "https://example.test/concept"}],
                }, "edge", memory)
        sem.build()
        early_res = sem.recall("quiet cache warm at night", max_edge_updated_at="2026-03-01T00:00:00Z")
        late_res = sem.recall("quiet cache warm at night", max_edge_updated_at="2026-09-01T00:00:00Z")
        lead_early = next(c for c in early_res["candidates"] if c["ref"] == "entity:concept:warmup-ru")
        lead_late = next(c for c in late_res["candidates"] if c["ref"] == "entity:concept:warmup-ru")
        self.assertEqual(lead_early["project_ids"], [])
        self.assertEqual(lead_late["project_ids"], ["svc"])

        # R2-F6 & R2-A2(2): `semantic-index build --rebuild` clears stale question vectors even on concurrent title edit,
        # and `semantic-index drop` with kept questions passes `check` as `"absent"` (rejecting non-null vectors).
        q_file = sem.db.parent / "questions.json"
        q_file.write_text(json.dumps({"ref": "entry:fact:span", "questions": ["When does cache warm?"]}))
        sem.cli("semantic-index", "questions", "--json", str(q_file))
        sem.build()
        orig_embed = semantic_index.embed

        def embed_with_concurrent_edit(endpoint, model, texts, timeout):
            vecs = orig_embed(endpoint, model, texts, timeout)
            with closing(memory.connect(sem.db)) as c2, memory.transaction(c2):
                c2.execute("UPDATE entries SET title = 'Изменённый заголовок' WHERE id = 'fact:span'")
            return [v[:4] for v in vecs]

        with mock.patch.object(semantic_index, "embed", side_effect=embed_with_concurrent_edit):
            sem.run_semantic("build", endpoint=sem.endpoint, model="fake-4d", rebuild=True)
        self.assertEqual(sem.cli("check")["derived_indexes"]["semantic_index"], "ok")
        sem.run_semantic("drop")
        self.assertEqual(sem.cli("check")["derived_indexes"]["semantic_index"], "absent")
        with closing(memory.connect(sem.db)) as conn, memory.transaction(conn):
            conn.execute("UPDATE " + semantic_index.QUESTIONS + " SET vector = X'00000000'")
        bad_check = sem.process("check", ok=False)
        self.assertEqual(bad_check.returncode, 1)
        self.assertIn("malformed question vector", bad_check.stderr)

        # R3-F6 & R3-T5 (D2): `semantic_index.local_request` closes `HTTPError.fp` with zero `ResourceWarning`s.
        import gc
        import warnings

        rw_caught = []
        orig_show = warnings.showwarning

        def capture_rw(message, category, filename, lineno, file=None, line=None):
            if issubclass(category, ResourceWarning):
                rw_caught.append(str(message))
            return orig_show(message, category, filename, lineno, file=file, line=line)

        warnings.showwarning = capture_rw
        try:
            warnings.simplefilter("always", ResourceWarning)
            with self.assertRaises(semantic_index.Unavailable) as unavail_ctx:
                semantic_index.local_request(sem.endpoint, "/nonexistent-404", {"x": 1}, 2.0)
            self.assertIsNotNone(unavail_ctx.exception.__cause__)
            del unavail_ctx
            gc.collect()
        finally:
            warnings.showwarning = orig_show
        self.assertEqual(rw_caught, [])


if __name__ == "__main__":
    unittest.main()
