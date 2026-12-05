"""Acceptance tests for FTS5 WHEN hygiene, O(1) blob dirty queue, and deep `richi check`."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import unittest

import test_artifact_storage
from richi import artifact_shortlinks, index_check, memory, search_index, semantic_index, source_anchors


OLD_FTS_UPDATE = """CREATE TRIGGER entries_fts_update AFTER UPDATE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, id, title, summary, jira_key, tags, aliases)
    VALUES ('delete', old.rowid, old.id, old.title, old.summary, old.jira_key, old.tags, old.aliases);
    INSERT INTO entries_fts(rowid, id, title, summary, jira_key, tags, aliases)
    VALUES (new.rowid, new.id, new.title, new.summary, new.jira_key, new.tags, new.aliases);
END"""


class IndexHygieneAndCheckTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def test_status_and_source_updates_do_not_rewrite_fts_segments_and_cut_wal_growth(self):
        body = ("Подробный технический отчёт о производительности индексов и потоков записи. " * 120).strip()

        def run_workload(db_path, install_legacy_trigger):
            with closing(memory.connect(db_path, create=True)) as conn:
                memory.initialize(conn, db_path)
                if memory.backend(conn) != "fts5":
                    self.skipTest("FTS5 unavailable")
                with memory.transaction(conn):
                    memory.project_put(conn, {"id": "p", "name": "P"})
                    memory.entry_put(
                        conn,
                        {
                            "id": "task:bench",
                            "kind": "task",
                            "title": "Benchmark write amplification",
                            "summary": body,
                            "work_state": "planned",
                            "knowledge_state": "confirmed",
                            "project_ids": ["p"],
                            "sources": [{"reference": "https://example.org/spec"}],
                        },
                    )
                    if install_legacy_trigger:
                        conn.execute("DROP TRIGGER entries_fts_update")
                        conn.execute(OLD_FTS_UPDATE)
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                fts_before = [
                    (row[0], bytes(row[1]))
                    for row in conn.execute("SELECT id, block FROM entries_fts_data ORDER BY id")
                ]
                states = ("in_progress", "implemented", "merged", "done", "planned")
                for step in range(100):
                    current = memory.entry_get(conn, "task:bench")
                    for drop in ("created_at", "updated_at", "history"):
                        current.pop(drop, None)
                    current["expected_updated_at"] = conn.execute(
                        "SELECT updated_at FROM entries WHERE id='task:bench'"
                    ).fetchone()[0]
                    current["work_state"] = states[step % len(states)]
                    current["verified_at"] = "2026-12-%02d" % ((step % 28) + 1)
                    with memory.transaction(conn):
                        memory.entry_put(conn, current)
                fts_after = [
                    (row[0], bytes(row[1]))
                    for row in conn.execute("SELECT id, block FROM entries_fts_data ORDER BY id")
                ]
                wal_bytes = Path(str(db_path) + "-wal").stat().st_size
                return fts_before, fts_after, wal_bytes

        old_before, old_after, old_wal = run_workload(self.store.root / "legacy_fts.sqlite3", True)
        new_before, new_after, new_wal = run_workload(self.store.root / "when_fts.sqlite3", False)
        self.assertNotEqual(old_before, old_after)
        self.assertEqual(new_before, new_after)
        self.assertLess(new_wal, old_wal)

        # Text edits must still update FTS5 immediately and pass richi check.
        db_new = self.store.root / "when_fts.sqlite3"
        with closing(memory.connect(db_new)) as conn, memory.transaction(conn):
            rec = memory.entry_get(conn, "task:bench")
            expected = rec["updated_at"]
            for drop in ("created_at", "updated_at", "history"):
                rec.pop(drop, None)
            rec["expected_updated_at"] = expected
            rec["title"] = "Updated uniquequasar title"
            memory.entry_put(conn, rec)
        found = self.store.run_cli("recall", "uniquequasar", db=db_new)
        self.assertEqual([r["id"] for r in found["results"]], ["task:bench"])
        self.assertEqual(self.store.run_cli("check", db=db_new)["derived_indexes"]["entries_fts"], "ok")

    def test_migrate_upgrades_legacy_fts_trigger_on_schema_7_and_preserves_backup_restore(self):
        with closing(memory.connect(self.store.db)) as conn:
            if memory.backend(conn) != "fts5":
                self.skipTest("FTS5 unavailable")
            with memory.transaction(conn):
                conn.execute("DROP TRIGGER entries_fts_update")
                conn.execute(OLD_FTS_UPDATE)
        migrated = self.store.run_cli("migrate")
        self.assertEqual((migrated["status"], migrated["from_version"], migrated["schema_version"]), ("migrated", 7, 7))
        self.assertTrue(Path(migrated["backup"]).is_file())
        self.assertEqual(self.store.run_cli("migrate")["status"], "existing")
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='entries_fts_update'").fetchone()[0]
            self.assertEqual(sql, memory.FTS_UPDATE_TRIGGER_SQL)
        bundle = self.store.root / "bundle"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        self.assertEqual(self.store.art("restore", bundle)["status"], "restored")
        self.assertEqual(self.store.run_cli("check")["status"], "ok")

    def test_artifact_blob_dirty_queue_is_o1_and_deduplicates_unchanged_versions(self):
        self.store.run_cli("search-index", "build")
        first = self.store.publish()
        status_v1 = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(status_v1["artifact_blobs_dirty"], 2)
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + source_anchors.BLOB_DIRTY)
        self.assertEqual(self.store.run_cli("search-index", "status")["source_anchors"]["artifact_blobs_dirty"], 0)

        # Republishing v2 with one unchanged file and one changed file enqueues only the 1 new digest.
        (self.store.source / "notes.md").write_text("Updated v2 notes")
        self.store.art(
            "put", self.store.source, "--id", "bench", "--project", "search",
            "--base", first["version_uid"], "--request-id", "v2-dirty",
        )
        status_v2 = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(status_v2["artifact_blobs_dirty"], 1)
        expected_sha = hashlib.sha256(b"Updated v2 notes").hexdigest()
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            queued = [r[0] for r in conn.execute("SELECT sha256 FROM " + source_anchors.BLOB_DIRTY)]
        self.assertEqual(queued, [expected_sha])
        self.assertEqual(self.store.run_cli("check")["derived_indexes"]["search_index"], "ok")

    def test_check_detects_silent_drift_and_corrupt_derived_indexes_without_writing(self):
        self.store.publish()
        self.store.run_cli("search-index", "build")
        healthy = self.store.run_cli("check")
        self.assertEqual(healthy["status"], "ok")
        self.assertEqual(healthy["derived_indexes"]["search_index"], "ok")
        self.assertEqual(healthy["derived_indexes"]["artifact_catalog"], "ok")

        # 1. Silent external-content FTS5 drift (same token count word swap outside triggers).
        with closing(memory.connect(self.store.db)) as conn:
            has_fts = memory.backend(conn) == "fts5"
        if has_fts:
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("DROP TRIGGER entries_fts_update")
                conn.execute("UPDATE entries SET title='Swapped' WHERE id='task:compare'")
                conn.execute(memory.FTS_UPDATE_TRIGGER_SQL)
            before_bytes = self.store.db.read_bytes()
            with self.assertRaisesRegex(memory.MemoryError, "entries_fts postings differ"):
                self.store.run_cli("check")
            # Restore valid FTS state, then verify multiplicity/phantom and swapped-order detection.
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("INSERT INTO entries_fts(entries_fts) VALUES('rebuild')")
            self.assertEqual(self.store.run_cli("check")["status"], "ok")
            _ = before_bytes

            # 1b. Same-docsize multiplicity/phantom drift ('alpha beta' -> 'alpha alpha') and token-order swap.
            fts_probe = self.store.root / "fts_probe.sqlite3"
            with closing(memory.connect(fts_probe, create=True)) as conn:
                memory.initialize(conn, fts_probe)
                with memory.transaction(conn):
                    memory.project_put(conn, {"id": "p", "name": "P"})
                    memory.entry_put(conn, {
                        "id": "note:pair", "kind": "note", "title": "alpha beta",
                        "summary": "gamma delta", "knowledge_state": "confirmed",
                        "project_ids": ["p"], "sources": [{"reference": "https://example.org"}],
                    })
                    conn.execute("DROP TRIGGER entries_fts_update")
                    conn.execute("UPDATE entries SET title='alpha alpha' WHERE id='note:pair'")
                    conn.execute(memory.FTS_UPDATE_TRIGGER_SQL)
            with self.assertRaisesRegex(memory.MemoryError, "entries_fts postings differ"):
                self.store.run_cli("check", db=fts_probe)
            with closing(memory.connect(fts_probe)) as conn, memory.transaction(conn):
                conn.execute("INSERT INTO entries_fts(entries_fts) VALUES('rebuild')")
                conn.execute("DROP TRIGGER entries_fts_update")
                conn.execute("UPDATE entries SET summary='delta gamma' WHERE id='note:pair'")
                conn.execute(OLD_FTS_UPDATE)
            with self.assertRaisesRegex(memory.MemoryError, "entries_fts postings differ"):
                self.store.run_cli("check", db=fts_probe)
            with self.assertRaises(memory.MemoryError):
                self.store.run_cli("migrate", db=fts_probe)

        # 2. Deleted record retained in search_index without dirty marker.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO " + search_index.RECORDS + " (record, family, id) VALUES (9999, 1, 'ghost')")
        with self.assertRaisesRegex(memory.MemoryError, "search_index retains deleted entry"):
            self.store.run_cli("check")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + search_index.RECORDS + " WHERE record = 9999")

        # 3. Invalid sha256 in artifact blob dirty queue.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO " + source_anchors.BLOB_DIRTY + " VALUES ('not-a-sha', 'write')")
        with self.assertRaisesRegex(memory.MemoryError, "invalid sha256"):
            self.store.run_cli("check")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + source_anchors.BLOB_DIRTY + " WHERE sha256 = 'not-a-sha'")

        # 4. Malformed semantic_index fragment vector or inverted span.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute(
                "CREATE TABLE " + semantic_index.TABLE + " (ref TEXT NOT NULL, position INTEGER NOT NULL, "
                "start INTEGER NOT NULL, end_char INTEGER, content_hash TEXT NOT NULL, vector BLOB NOT NULL, "
                "PRIMARY KEY (ref, position)) WITHOUT ROWID"
            )
            for k, v in (("version", semantic_index.VERSION), ("endpoint", "http://127.0.0.1:9/v1"),
                         ("model", "m"), ("template", "plain"), ("dims", "4")):
                conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", ("richi_semantic_" + k, v))
            conn.execute(
                "INSERT INTO " + semantic_index.TABLE + " VALUES ('entry:task:compare', 0, 10, 5, 'h', ?)",
                (b"\x00" * 16,),
            )
        with self.assertRaisesRegex(memory.MemoryError, "malformed fragment row"):
            self.store.run_cli("check")
        with closing(memory.connect(self.store.db)) as conn:
            semantic_index.drop(conn, memory)

        # 5. Corrupt short link in metadata.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO metadata VALUES (?, 'richi://artifact/broken')",
                         (artifact_shortlinks.KEY_PREFIX + "A" * 16,))
        with self.assertRaisesRegex(memory.MemoryError, "artifact short links invalid"):
            self.store.run_cli("check")

    def test_check_handles_schema_1_to_7_migration_and_unowned_source_anchors(self):
        v1_db = self.store.root / "v1_mig.sqlite3"
        with closing(memory.connect(v1_db, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
            conn.execute("PRAGMA user_version = 1")
            conn.execute(
                "INSERT INTO entries (id, kind, title, summary, knowledge_state, created_at, updated_at) "
                "VALUES ('note:v1', 'note', 'Title', 'Summary', 'confirmed', '2026-12-01', '2026-12-01')"
            )
            with memory.transaction(conn):
                search_index.build(conn, memory)
            conn.commit()
        self.store.run_cli("migrate", db=v1_db)
        post_mig = self.store.run_cli("check", db=v1_db)
        self.assertEqual(post_mig["status"], "ok")
        self.assertEqual(post_mig["derived_indexes"]["search_index"], "incomplete")
        self.assertEqual(post_mig["derived_indexes"]["source_anchors"], "ok")

        # Unowned source_anchors table is caught even when search_index is absent.
        clean_db = self.store.root / "unowned_anc.sqlite3"
        with closing(memory.connect(clean_db, create=True)) as conn:
            memory.initialize(conn, clean_db)
            with memory.transaction(conn):
                conn.execute("CREATE TABLE " + source_anchors.ANCHORS + " (x INT)")
        with self.assertRaisesRegex(memory.MemoryError, "source_anchors objects exist without version marker"):
            self.store.run_cli("check", db=clean_db)


if __name__ == "__main__":
    unittest.main()
