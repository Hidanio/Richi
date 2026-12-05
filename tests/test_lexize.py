"""Acceptance tests for `richi search-index lexize` and `(start_char, end_char)` spans."""

from contextlib import closing
import unittest

import test_artifact_storage
import test_semantic_index
from richi import memory, semantic_index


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
        anchor_keys = {a["key"] for a in q_report["query"]["source_anchors"]}
        self.assertIn("connection_pool.py", anchor_keys)
        self.assertIn(pub["files"][0]["uri"].casefold(), anchor_keys)
        self.assertTrue(any(t["stopword"] for t in q_report["query"]["tokens"] if t["token"] == "почему"))

        # Guard verdict on an excluded record must match `recall --expect` 1-to-1.
        query = "прогрев UnrecordedEngineX"
        recalled = self.store.run_cli("recall", query, "--expect", "entry:note:guarded")
        inspected = self.store.run_cli("search-index", "lexize", query, "--ref", "entry:note:guarded")
        self.assertEqual(
            inspected["record"]["guards"]["direct_rejection"],
            recalled["explain"]["expected"]["outcome"],
        )
        self.assertEqual(inspected["record"]["guards"]["direct_rejection"], "subject_guard")
        self.assertTrue(inspected["record"]["in_search_index"])

        # Anchor match clears subject_guard on the card that cites connection_pool.py.
        hit_inspect = self.store.run_cli(
            "search-index", "lexize", "прогрев connection_pool.py", "--ref", "entry:task:DEMO-17"
        )
        self.assertIsNone(hit_inspect["record"]["guards"]["direct_rejection"])
        self.assertIn("connection_pool.py", hit_inspect["record"]["matched_anchors"])
        self.assertEqual(hit_inspect["record"]["fields"]["title"]["points"], 12.0)
        self.assertGreater(hit_inspect["record"]["scoring"]["score"], 35)

        # Foreign `--project-path` must not disclose canonical URIs or private artifact files via lexize.
        other_path = self.store.root / "other"
        foreign_lex = self.store.run_cli("--project-path", other_path, "search-index", "lexize", short_file)
        self.assertEqual(
            foreign_lex["query"]["source_anchors"],
            [{"label": short_file, "key": short_file.casefold(), "hex_prefix": False}],
        )
        foreign_entity_lex = self.store.run_cli(
            "--project-path", other_path, "search-index", "lexize", "bench", "--ref", "entity:artifact:bench"
        )
        self.assertEqual(foreign_entity_lex["record"]["source_anchors"], [])

        # Tight budget bounds output cleanly; unknown ref raises not_found.
        tight = self.store.run_cli(
            "search-index", "lexize", "прогрев connection_pool.py",
            "--ref", "entry:task:DEMO-17", "--max-chars", 2000,
        )
        self.assertLessEqual(tight["budget"]["output_chars"], 2000)
        self.store.assertCode("not_found", self.store.run_cli, "search-index", "lexize", "test", "--ref", "entry:absent")

    def test_fragment_spans_record_exact_end_char_and_upgrade_existing_v2_table(self):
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
        long_summary = ("Вводный блок. " * 150) + "Кэш прогревается ночью перед пиком. " + ("Хвостовой текст. " * 40)
        sem.put("entry", [sem.entry("fact:span", title="Расписание", summary=long_summary)])

        # Simulate an older v2 semantic table without `end_char` column, then incrementally build.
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
        res = sem.recall("quiet cache warm at night")
        cand = next(c for c in res["candidates"] if c["ref"] == "entry:fact:span")
        self.assertLess(cand["fragment_start"], cand["fragment_end"])
        self.assertLessEqual(cand["fragment_end"], len(long_summary))
        self.assertEqual(
            len(long_summary[cand["fragment_start"]:cand["fragment_end"]]),
            cand["fragment_end"] - cand["fragment_start"],
        )
        self.assertEqual(sem.cli("check")["derived_indexes"]["semantic_index"], "ok")


if __name__ == "__main__":
    unittest.main()
