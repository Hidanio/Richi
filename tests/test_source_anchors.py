"""Acceptance tests for O(log N) technical source anchors across entries, entities, and artifacts."""

from contextlib import closing
import hashlib
import sqlite3
import unittest

import test_artifact_storage
from richi import artifact_shortlinks, memory, recall, source_anchors


class SourceAnchorRecallTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def test_recall_finds_file_paths_symbols_commits_and_short_links_in_o_log_n(self):
        unicode_file = self.store.source / "отчёт" / "метрики_сжатия.json"
        unicode_file.parent.mkdir(parents=True, exist_ok=True)
        unicode_file.write_text('{"gain": 64}')
        pub = self.store.publish()
        file_uri = next(f["uri"] for f in pub["files"] if f["path"].endswith("метрики_сжатия.json"))
        file_sha = hashlib.sha256('{"gain": 64}'.encode("utf-8")).hexdigest()
        short_uri = self.store.art("shorten", file_uri)["short_uri"]
        commit_sha = "8762bf2a47a9a8881360929323fcf7e87546d23a"

        long_path = "packages/analytics/services/compression_worker/internal/handlers/ArtifactDispatcher.py"
        cpp_sym = "Staging::install"
        all_digit_commit = "90184726" + "c" * 32
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            for idx in range(2000):
                memory.entry_put(
                    conn,
                    {
                        "id": "note:noise-%04d" % idx,
                        "kind": "note",
                        "title": "Routine observation card",
                        "summary": "General background note without the target file name.",
                        "knowledge_state": "confirmed",
                        "project_ids": ["search"],
                        "sources": [{"reference": "https://example.org/item/%d" % idx}],
                    },
                )
            memory.entry_put(
                conn,
                {
                    "id": "decision:compression-threshold",
                    "kind": "decision",
                    "title": "Порог адаптивного сжатия объектов",
                    "summary": "Кодируем только объекты от 1024 байт при экономии от 64 байт и 2 процентов.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [
                        {
                            "type": "code",
                            "reference": "search:src/richi/artifact_objects.py",
                            "locator": "Staging.install, " + cpp_sym,
                            "observed_at": "2026-12-05T00:00:00Z",
                            "revision": "git:" + commit_sha,
                            "sha256": "a" * 64,
                            "git": {
                                "version": 1,
                                "repo_id": "search",
                                "path": "src/richi/artifact_objects.py",
                                "commit": commit_sha,
                                "blob": "b" * 40,
                                "mode": "commit",
                                "dirty": False,
                            },
                        },
                        {
                            "type": "code",
                            "reference": long_path,
                            "revision": "git:" + all_digit_commit,
                        },
                        {
                            "type": "code",
                            "reference": "src/richi/foo__x__bar.py",
                        },
                        {
                            "type": "artifact",
                            "reference": file_uri,
                            "sha256": file_sha,
                        },
                    ],
                },
            )

        queries = (
            ("artifact_objects.py", {"entry:decision:compression-threshold"}),
            ("src/richi/artifact_objects.py", {"entry:decision:compression-threshold"}),
            ("Staging.install", {"entry:decision:compression-threshold"}),
            (cpp_sym, {"entry:decision:compression-threshold"}),
            (long_path, {"entry:decision:compression-threshold"}),
            ("foo__x__bar.py", {"entry:decision:compression-threshold"}),
            (file_uri, {"entry:decision:compression-threshold", "entity:artifact:bench"}),
            ("a" * 64, {"entry:decision:compression-threshold"}),
            ("git:90184726", {"entry:decision:compression-threshold"}),
            ("8762bf2a", {"entry:decision:compression-threshold"}),
            (short_uri, {"entry:decision:compression-threshold", "entity:artifact:bench"}),
            ("метрики_сжатия.json", {"entry:decision:compression-threshold", "entity:artifact:bench"}),
        )

        # Parity before index build (scan fallback) and O(log N) after index build.
        before = {
            q: [item["ref"] for item in self.store.run_cli("recall", q, "--explain")["results"]]
            for q, _ in queries
        }
        self.store.run_cli("search-index", "build")
        for q, expected_refs in queries:
            with self.subTest(query=q):
                explained = self.store.run_cli("recall", q, "--explain")
                got = [item["ref"] for item in explained["results"]]
                self.assertEqual(got, before[q])
                self.assertTrue(expected_refs.issubset(set(got)), (q, got))
                scan_cap = recall.CANDIDATE_LIMIT + 3 if "%" in q else 3
                self.assertLessEqual(explained["explain"]["counts"]["entries_scanned"], scan_cap)
                top_reasons = explained["results"][0]["match_reasons"]
                self.assertTrue(any(r.startswith("source_anchor:") for r in top_reasons), top_reasons)

        # Older SQL writers modifying `sources` mark dirty and remain searchable immediately.
        with closing(sqlite3.connect(str(self.store.db))) as legacy_writer, legacy_writer:
            legacy_writer.execute(
                "UPDATE entries SET sources = ? WHERE id = 'note:noise-0001'",
                ('[{"reference": "/work/richi/src/richi/custom_driver.rs"}]',),
            )
        dirty_hit = self.store.run_cli("recall", "custom_driver.rs", "--explain")
        self.assertEqual([r["ref"] for r in dirty_hit["results"]], ["entry:note:noise-0001"])
        self.assertEqual(self.store.run_cli("check")["status"], "ok")

        # Substring `extra:artifact_objects.py` and rate/prose slashes (`5 MB/s`, `CI/CD`) are not source anchors.
        extra_anchors = source_anchors.query_anchors(None, "extra:artifact_objects.py")
        self.assertFalse(any(a["label"].startswith("ra:") for a in extra_anchors), extra_anchors)
        for non_path in ("5 MB/s", "5MB/s", "CI/CD", "read/write"):
            self.assertEqual(source_anchors.query_anchors(None, non_path), [], non_path)

        # Cross-project `--project-path` must not expand foreign `ra:...` short links.
        other_path = self.store.root / "other"
        scoped_foreign = self.store.run_cli("--project-path", other_path, "recall", short_uri)
        scoped_absent = self.store.run_cli("--project-path", other_path, "recall", "ra:" + "0" * 16)
        self.assertTrue(scoped_foreign["no_match"])
        self.assertEqual(scoped_foreign["results"], scoped_absent["results"])

        # Base64url token containing `__z` must not fail short_subject_guard.
        first_uri = pub["files"][0]["uri"]
        with unittest.mock.patch.object(artifact_shortlinks, "_fingerprint", return_value="abcdefghijklm__z" + "q" * 27):
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                tricky_short = artifact_shortlinks.shorten(conn, first_uri)
            self.assertEqual(tricky_short, "ra:abcdefghijklm__z")
            tricky_recall = self.store.run_cli("recall", tricky_short)
            self.assertIn("entity:artifact:bench", [r["ref"] for r in tricky_recall["results"]])
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("DELETE FROM metadata WHERE key = ?", (artifact_shortlinks.KEY_PREFIX + "abcdefghijklm__z",))


if __name__ == "__main__":
    unittest.main()
