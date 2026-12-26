"""Acceptance tests for FTS5 WHEN hygiene, O(1) blob dirty queue, restore fallback, and `richi check`."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import unittest

import test_artifact_storage
from richi import artifact_shortlinks, index_check, measurements, memory, search_index, semantic_index, source_anchors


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
                # A checkpoint can recycle WAL frames during the 100 commits.
                # Start with an empty log and keep every frame until we measure it.
                conn.execute("PRAGMA wal_autocheckpoint=0")
                checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(tuple(checkpoint), (0, 0, 0))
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

        # Every FTS-indexed column (title, summary, jira_key, tags, aliases) must still fire entries_fts_update.
        db_new = self.store.root / "when_fts.sqlite3"
        field_mutations = (
            ("title", "Updated uniquequasar title", "uniquequasar"),
            ("summary", "Updated uniquesupernova summary", "uniquesupernova"),
            ("jira_key", "UNIQ-731", "UNIQ-731"),
            ("tags", ["uniquetachyon"], "uniquetachyon"),
            ("aliases", ["uniquepulsar phrase"], "uniquepulsar"),
        )
        for field_name, new_val, probe_query in field_mutations:
            with closing(memory.connect(db_new)) as conn, memory.transaction(conn):
                rec = memory.entry_get(conn, "task:bench")
                expected = rec["updated_at"]
                for drop in ("created_at", "updated_at", "history"):
                    rec.pop(drop, None)
                rec["expected_updated_at"] = expected
                rec[field_name] = new_val
                memory.entry_put(conn, rec)
            found = self.store.run_cli("recall", probe_query, db=db_new)
            self.assertEqual([r["id"] for r in found["results"]], ["task:bench"], field_name)
        self.assertEqual(self.store.run_cli("check", db=db_new)["derived_indexes"]["entries_fts"], "ok")

    def test_migrate_and_restore_handle_clean_and_drifted_fts_triggers(self):
        with closing(memory.connect(self.store.db)) as conn:
            if memory.backend(conn) != "fts5":
                self.skipTest("FTS5 unavailable")
            with memory.transaction(conn):
                conn.execute("DROP TRIGGER entries_fts_update")
                conn.execute(OLD_FTS_UPDATE)

        # 1. Pre-migration store with OLD_FTS_UPDATE passes richi check before migrate.
        self.assertEqual(self.store.run_cli("check")["status"], "ok")

        # 2. Clean current-schema bundle with OLD_FTS_UPDATE upgrades trigger on restore without next_command.
        legacy_bundle = self.store.root / "legacy_clean_bundle"
        self.store.art("backup", "--output", legacy_bundle)
        self.store.lose_db()
        restored_clean = self.store.art("restore", legacy_bundle)
        self.assertEqual(restored_clean["status"], "restored")
        self.assertNotIn("next_command", restored_clean)
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='entries_fts_update'").fetchone()[0]
            self.assertEqual(sql, memory.FTS_UPDATE_TRIGGER_SQL)

        # 3. Registered workspace with silent FTS drift: migrate refuses (rank=1 integrity-check),
        #    whereas artifact backup + restore succeeds via savepoint fallback and sets next_command.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DROP TRIGGER entries_fts_update")
            conn.execute("UPDATE entries SET title='Silent drifted title' WHERE id='task:compare'")
            conn.execute(OLD_FTS_UPDATE)
        with self.assertRaisesRegex(memory.MemoryError, "Migration failed and was rolled back"):
            self.store.run_cli("migrate")

        drifted_bundle = self.store.root / "drifted_bundle"
        self.store.art("backup", "--output", drifted_bundle)
        self.store.lose_db()
        restored_drifted = self.store.art("restore", drifted_bundle)
        self.assertEqual(restored_drifted["status"], "restored")
        self.assertEqual(restored_drifted.get("next_command"), "richi storage optimize --apply")
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            sql_after = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='entries_fts_update'"
            ).fetchone()[0]
            self.assertEqual(sql_after, memory.FTS_UPDATE_TRIGGER_SQL)
        repaired_fts = self.store.run_cli("storage", "optimize", "--apply")
        self.assertEqual(repaired_fts["actions"][0]["action"], "fts_rebuild")
        self.assertEqual(self.store.run_cli("migrate")["status"], "existing")
        self.assertEqual(self.store.run_cli("check")["status"], "ok")

        # 4. R2-T1 (M2): `restored_receipt` flags missing `SCENARIO_TABLES` even when `user_version == SCHEMA`.
        from richi import artifact_backup

        partial_v8 = self.store.root / "partial_v8.sqlite3"
        with closing(memory.connect(partial_v8, create=True)) as conn:
            memory.initialize(conn, partial_v8)
            with memory.transaction(conn):
                conn.execute("DROP TABLE scenario_events")
            receipt = artifact_backup.restored_receipt(
                "restored", {"bundle_id": "b" * 64, "attempt_uuid": "00000000-0000-4000-8000-000000000001"}, conn, memory
            )
            self.assertEqual(receipt.get("next_command"), "richi migrate")
            self.assertEqual(receipt.get("schema_version"), memory.SCHEMA)

    def test_artifact_blob_dirty_queue_seeds_existing_preserves_undrained_and_deduplicates(self):
        # Publish v1 BEFORE first search-index build: first build must seed existing artifact_blobs!
        first = self.store.publish()
        self.store.run_cli("search-index", "build")
        status_seeded = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(status_seeded["artifact_blobs_dirty"], 2)

        # Drain 1 of the 2 blobs, then rebuild search-index: only the 1 undrained blob stays queued.
        first_sha = first["files"][0]["sha256"]
        second_sha = first["files"][1]["sha256"]
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + source_anchors.BLOB_DIRTY + " WHERE sha256 = ?", (first_sha,))
        self.store.run_cli("search-index", "build")
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            preserved = [r[0] for r in conn.execute("SELECT sha256 FROM " + source_anchors.BLOB_DIRTY)]
        self.assertEqual(preserved, [second_sha])

        # Drain remaining blob and publish v2 with 1 unchanged + 1 changed file -> only 1 new digest queued.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + source_anchors.BLOB_DIRTY)
        self.assertEqual(self.store.run_cli("search-index", "status")["source_anchors"]["artifact_blobs_dirty"], 0)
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
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(
                conn,
                {
                    "id": "note:measured",
                    "kind": "note",
                    "title": "Measured card",
                    "summary": "Latency observation.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [
                        {
                            "reference": "src/richi/storage.py",
                            "measurements": [{"metric": "p99", "value": "12", "unit": "ms", "sample": "1000 req"}],
                        }
                    ],
                },
            )
        self.store.run_cli("search-index", "build")
        healthy = self.store.run_cli("check")
        self.assertEqual(healthy["status"], "ok")
        self.assertEqual(healthy["derived_indexes"]["search_index"], "ok")
        self.assertEqual(healthy["derived_indexes"]["source_anchors"], "ok")
        self.assertEqual(healthy["derived_indexes"]["artifact_catalog"], "ok")

        # 1. Silent external-content FTS5 drift, including 7-word De Bruijn permutation preserving bigrams,
        #    and byte-identical database file after read-only failed check.
        with closing(memory.connect(self.store.db)) as conn:
            has_fts = memory.backend(conn) == "fts5"
        if has_fts:
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("DROP TRIGGER entries_fts_update")
                conn.execute("UPDATE entries SET title='Swapped' WHERE id='task:compare'")
                conn.execute(memory.FTS_UPDATE_TRIGGER_SQL)
            with closing(sqlite3.connect(str(self.store.db))) as conn_ckpt:
                conn_ckpt.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            before_bytes = self.store.db.read_bytes()
            with self.assertRaisesRegex(memory.MemoryError, "entries_fts"):
                self.store.run_cli("check")
            self.assertEqual(self.store.db.read_bytes(), before_bytes)
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("INSERT INTO entries_fts(entries_fts) VALUES('rebuild')")
            self.assertEqual(self.store.run_cli("check")["status"], "ok")

            # 1b. 7-word Euler/De Bruijn permutation with identical docsize, unigrams, first word, and bigram set!
            fts_probe = self.store.root / "fts_debruijn.sqlite3"
            with closing(memory.connect(fts_probe, create=True)) as conn:
                memory.initialize(conn, fts_probe)
                with memory.transaction(conn):
                    memory.project_put(conn, {"id": "p", "name": "P"})
                    memory.entry_put(conn, {
                        "id": "note:debruijn", "kind": "note",
                        "title": "alpha beta gamma alpha delta alpha beta",
                        "summary": "steady summary", "knowledge_state": "confirmed",
                        "project_ids": ["p"], "sources": [{"reference": "https://example.org"}],
                    })
                    conn.execute("DROP TRIGGER entries_fts_update")
                    conn.execute(
                        "UPDATE entries SET title='alpha delta alpha beta gamma alpha beta' WHERE id='note:debruijn'"
                    )
                    conn.execute(memory.FTS_UPDATE_TRIGGER_SQL)
            with self.assertRaisesRegex(memory.MemoryError, "entries_fts inverted postings are out of sync"):
                self.store.run_cli("check", db=fts_probe)

        # 2. Raw SQL DELETE marks dirty queues and remains valid in richi check (M07),
        #    while hollowed-out RECORDS/KEYS or ANCHORS without dirty markers fail richi check!
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO entries (id, kind, title, summary, knowledge_state, created_at, updated_at) "
                         "VALUES ('note:temp-del', 'note', 'Temp', 'Temp', 'confirmed', '2026-12-01', '2026-12-01')")
        self.store.run_cli("search-index", "build")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM graph_nodes WHERE entry_id = 'note:temp-del'")
            conn.execute("DELETE FROM entries WHERE id = 'note:temp-del'")
        self.assertEqual(self.store.run_cli("check")["status"], "ok")
        self.store.run_cli("search-index", "build")

        # 2b. Hollowed-out search_index record without dirty marker fails check.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            rec_num = conn.execute(
                "SELECT record FROM " + search_index.RECORDS + " WHERE family = 1 AND id = 'note:measured'"
            ).fetchone()[0]
            conn.execute("DELETE FROM " + search_index.KEYS + " WHERE record = ?", (rec_num,))
        with self.assertRaisesRegex(memory.MemoryError, "has no indexed keys"):
            self.store.run_cli("check")
        self.store.run_cli("search-index", "build")

        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            rec_num = conn.execute(
                "SELECT record FROM " + search_index.RECORDS + " WHERE family = 1 AND id = 'note:measured'"
            ).fetchone()[0]
            conn.execute("DELETE FROM " + search_index.KEYS + " WHERE record = ?", (rec_num,))
            conn.execute("DELETE FROM " + search_index.RECORDS + " WHERE record = ?", (rec_num,))
        with self.assertRaisesRegex(memory.MemoryError, "search_index is missing live entry"):
            self.store.run_cli("check")
        self.store.run_cli("search-index", "build")

        # 2c. Hollowed-out source_anchors for a sourced entry without dirty marker fails check.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + source_anchors.ANCHORS + " WHERE family = 1 AND id = 'note:measured'")
        with self.assertRaisesRegex(memory.MemoryError, "source_anchors keys out of sync"):
            self.store.run_cli("check")
        self.store.run_cli("search-index", "build")

        # 2d. Orphan brief prefix sidecar row fails check (M06).
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute(
                "INSERT INTO " + search_index.ANNOTATIONS + " (prefix, sidecar) VALUES ('lat', ?)",
                (measurements.KEY_PREFIX + "entry:ghost-missing",),
            )
        with self.assertRaisesRegex(memory.MemoryError, "brief prefix index retains a deleted metadata sidecar"):
            self.store.run_cli("check")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute(
                "DELETE FROM " + search_index.ANNOTATIONS + " WHERE sidecar = ?",
                (measurements.KEY_PREFIX + "entry:ghost-missing",),
            )

        # 3. Invalid sha256 in artifact blob dirty queue.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO " + source_anchors.BLOB_DIRTY + " VALUES ('not-a-sha', 'write')")
        with self.assertRaisesRegex(memory.MemoryError, "invalid sha256"):
            self.store.run_cli("check")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DELETE FROM " + source_anchors.BLOB_DIRTY + " WHERE sha256 = 'not-a-sha'")

        # 4. Malformed semantic_index fragment vector, inverted span, or non-integer position/start,
        #    whereas legacy NULL end_char passes.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute(
                "CREATE TABLE " + semantic_index.TABLE + " (ref TEXT NOT NULL, position, "
                "start, end_char, content_hash TEXT NOT NULL, vector BLOB NOT NULL, "
                "PRIMARY KEY (ref, position)) WITHOUT ROWID"
            )
            for k, v in (("version", semantic_index.VERSION), ("endpoint", "http://127.0.0.1:9/v1"),
                         ("model", "m"), ("template", "plain"), ("dims", "4")):
                conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", ("richi_semantic_" + k, v))
            conn.execute(
                "INSERT INTO " + semantic_index.TABLE + " VALUES ('entry:task:compare', 0, 0, NULL, 'h', ?)",
                (b"\x00" * 16,),
            )
        self.assertEqual(self.store.run_cli("check")["derived_indexes"]["semantic_index"], "ok")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute(
                "INSERT INTO " + semantic_index.TABLE + " VALUES ('entry:task:compare', 'bad_pos', 0, 10, 'h', ?)",
                (b"\x00" * 16,),
            )
        with self.assertRaisesRegex(memory.MemoryError, "malformed fragment row"):
            self.store.run_cli("check")
        with closing(memory.connect(self.store.db)) as conn:
            semantic_index.drop(conn, memory)

        # 5. Unsafe view referencing a virtual table under PRAGMA trusted_schema = OFF is rejected by richi check.
        if has_fts and sqlite3.sqlite_version_info >= (3, 31):
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                canonical_view = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='view' AND name='graph_links'"
                ).fetchone()[0]
                conn.execute("DROP VIEW graph_links")
                conn.execute(canonical_view.replace("CREATE VIEW graph_links", "CREATE VIEW owner_links", 1))
                conn.execute(
                    "CREATE VIEW graph_links AS SELECT * FROM owner_links "
                    "WHERE native_id IN (SELECT id FROM entries_fts WHERE entries_fts MATCH 'compare')"
                )
            with self.assertRaisesRegex(memory.MemoryError, "unsafe use"):
                self.store.run_cli("check")
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("DROP VIEW graph_links")
                conn.execute("DROP VIEW owner_links")
                conn.execute(canonical_view)

        # 6. Corrupt short link in metadata.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO metadata VALUES (?, 'richi://artifact/broken')",
                         (artifact_shortlinks.KEY_PREFIX + "A" * 16,))
        with self.assertRaisesRegex(memory.MemoryError, "artifact short links invalid"):
            self.store.run_cli("check")

    def test_check_handles_schema_1_to_7_migration_and_schema_3_user_artifact_tables(self):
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

        # Schema 3 database with user-created `artifact_*` tables must stay isolated (B-2).
        v3_db = self.store.root / "v3_user_tables.sqlite3"
        with closing(memory.connect(v3_db, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text(encoding="utf-8"))
            memory.execute_script(conn, (memory.BASE / "graph_schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
            conn.execute("PRAGMA user_version = 3")
            conn.execute("CREATE TABLE artifact_blobs (custom_col TEXT)")
            conn.execute("CREATE TABLE artifact_catalog (custom_id TEXT)")
            conn.execute("CREATE TABLE artifact_projects (custom_proj TEXT)")
            conn.execute("CREATE TABLE artifact_versions (custom_ver TEXT)")
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "p3", "name": "P3", "repo_path": str(self.store.root / "repo")})
                memory.entry_put(conn, {
                    "id": "note:s3", "kind": "note", "title": "Schema 3 note",
                    "summary": "Works alongside user tables.", "knowledge_state": "confirmed",
                    "project_ids": ["p3"], "sources": [{"reference": "src/richi/memory.py"}],
                })
        self.store.run_cli("search-index", "build", db=v3_db)
        self.assertEqual(self.store.run_cli("check", db=v3_db)["status"], "ok")
        s3_hit = self.store.run_cli("--project-path", self.store.root / "repo", "recall", "memory.py", db=v3_db)
        self.assertEqual([r["ref"] for r in s3_hit["results"]], ["entry:note:s3"])
        with closing(memory.connect(v3_db)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO artifact_blobs VALUES ('still_writable')")

        # Unowned source_anchors table is caught even when search_index is absent.
        clean_db = self.store.root / "unowned_anc.sqlite3"
        with closing(memory.connect(clean_db, create=True)) as conn:
            memory.initialize(conn, clean_db)
            with memory.transaction(conn):
                conn.execute("CREATE TABLE " + source_anchors.ANCHORS + " (x INT)")
        with self.assertRaisesRegex(memory.MemoryError, "source_anchors objects exist without version marker"):
            self.store.run_cli("check", db=clean_db)

        # R2-T2 (M3): Schema 7 -> Schema 8 `upgrade_artifact_schema` installs missing artifact hooks on `source_anchors`.
        with closing(memory.connect(self.store.db)) as conn:
            with memory.transaction(conn):
                search_index.build(conn, memory)
                for tbl in ("scenario_steps", "scenario_events", "scenario_runs"):
                    conn.execute("DROP TABLE IF EXISTS " + tbl)
                conn.execute("DROP TRIGGER IF EXISTS " + source_anchors.VERSION_CLOSE_TRIGGER)
                conn.execute("DROP TRIGGER IF EXISTS " + source_anchors.BLOB_TRIGGER)
                conn.execute("DROP TABLE IF EXISTS " + source_anchors.BLOB_DIRTY)
                conn.execute("PRAGMA user_version = 7")
        mig_s7 = self.store.run_cli("migrate")
        self.assertEqual((mig_s7["status"], mig_s7["from_version"], mig_s7["schema_version"]), ("migrated", 7, 8))
        self.assertEqual(self.store.run_cli("check")["derived_indexes"]["source_anchors"], "ok")

        # R2-F4 & R2-A2(3) & R2-F7(a):
        # 1) Dropping `richi_search_entities_*` triggers on a 0-entity Schema 8 store fails `check` (not masked as Schema 1).
        zero_ent_db = self.store.root / "zero_ent.sqlite3"
        with closing(memory.connect(zero_ent_db, create=True)) as conn:
            memory.initialize(conn, zero_ent_db)
            with memory.transaction(conn):
                search_index.build(conn, memory)
                for tname in search_index._trigger_names("entities"):
                    conn.execute("DROP TRIGGER " + tname)
        with self.assertRaisesRegex(memory.MemoryError, "search_index schema or triggers are incomplete"):
            self.store.run_cli("check", db=zero_ent_db)

        # 2) `BLOB_DIRTY` missing `reason` column fails `source_anchors` status and `check`.
        bad_blob_db = self.store.root / "bad_blob_cols.sqlite3"
        with closing(memory.connect(self.store.db, readonly=True)) as src_conn, closing(
            sqlite3.connect(str(bad_blob_db))
        ) as dst_conn:
            src_conn.backup(dst_conn)
        with closing(memory.connect(bad_blob_db)) as conn, memory.transaction(conn):
            conn.execute("DROP TRIGGER " + source_anchors.BLOB_TRIGGER)
            conn.execute("DROP TABLE " + source_anchors.BLOB_DIRTY)
            conn.execute("CREATE TABLE " + source_anchors.BLOB_DIRTY + " (sha256 TEXT PRIMARY KEY)")
            conn.execute(
                "CREATE TRIGGER " + source_anchors.BLOB_TRIGGER + " AFTER INSERT ON artifact_blobs BEGIN "
                "SELECT 1; END"
            )
        with self.assertRaisesRegex(memory.MemoryError, "artifact blob dirty queue is missing required columns"):
            self.store.run_cli("check", db=bad_blob_db)

        # 3) Timeout `interrupted` and `SQLITE_BUSY` inside `validate_links` / `inspect_fts` propagate cleanly (`R3-F2`).
        with unittest.mock.patch.object(
            artifact_shortlinks, "validate_links", side_effect=sqlite3.OperationalError("interrupted")
        ):
            with self.assertRaisesRegex(memory.MemoryError, "sqlite_error"):
                self.store.run_cli("check")
        with unittest.mock.patch.object(
            artifact_shortlinks, "validate_links", side_effect=sqlite3.OperationalError("database is locked")
        ):
            with self.assertRaises(memory.MemoryError) as busy_ctx:
                self.store.run_cli("check")
            self.assertTrue(memory._store_busy(busy_ctx.exception))
        with closing(memory.connect(self.store.db, readonly=True)) as ro_conn:
            with unittest.mock.patch.object(
                index_check, "inspect_fts", side_effect=sqlite3.OperationalError("database is locked")
            ):
                with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                    from richi import storage

                    storage._fts_action(ro_conn, "fts5", memory)

        # 4) R3-F7 & R3-T6 (M6): hollowed-out `richi_brief_prefixes_v1`, tampered derived trigger SQL,
        #    absent 64-hex `BLOB_DIRTY` digest, oversized record missing `ANCHOR_DIRTY`, `artifact_files`
        #    missing `artifact_blobs`, and Schema-6 corrupt short link all fail `richi check`.
        self.store.publish()
        check_copy = self.store.root / "r3_check_copy.sqlite3"
        with closing(memory.connect(self.store.db, readonly=True)) as src_conn, closing(
            sqlite3.connect(str(check_copy))
        ) as dst_conn:
            src_conn.backup(dst_conn)
        with closing(memory.connect(check_copy)) as conn, memory.transaction(conn):
            memory.entry_put(
                conn,
                {
                    "id": "note:r3-meas",
                    "kind": "note",
                    "title": "Measured card",
                    "summary": "Latency probe.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [
                        {
                            "reference": "src/r3_probe.py",
                            "measurements": [{"metric": "p99", "value": "12", "unit": "ms", "sample": "ci"}],
                        }
                    ],
                },
            )
            search_index.build(conn, memory)
            conn.execute(
                "DELETE FROM " + search_index.ANNOTATIONS + " WHERE prefix != ?",
                (search_index.ANNOTATION_COMPLETE,),
            )
        with self.assertRaisesRegex(memory.MemoryError, "brief prefix index keys out of sync"):
            self.store.run_cli("check", db=check_copy)

        self.store.run_cli("search-index", "build", db=check_copy)
        with closing(memory.connect(check_copy)) as conn, memory.transaction(conn):
            conn.execute("DROP TRIGGER richi_source_anchors_entries_update")
            conn.execute(
                "CREATE TRIGGER richi_source_anchors_entries_update AFTER UPDATE ON entries BEGIN SELECT 1; END"
            )
        with self.assertRaisesRegex(memory.MemoryError, "source_anchors trigger .* is invalid"):
            self.store.run_cli("check", db=check_copy)

        self.store.run_cli("search-index", "build", db=check_copy)
        with closing(memory.connect(check_copy)) as conn, memory.transaction(conn):
            conn.execute("INSERT INTO " + source_anchors.BLOB_DIRTY + " VALUES (?, 'write')", ("f" * 64,))
        with self.assertRaisesRegex(memory.MemoryError, "absent catalog blob"):
            self.store.run_cli("check", db=check_copy)

        self.store.run_cli("search-index", "build", db=check_copy)
        with unittest.mock.patch.object(source_anchors, "MAX_ANCHORS_PER_RECORD", 1):
            with self.assertRaisesRegex(memory.MemoryError, "missing dirty fallback marker"):
                self.store.run_cli("check", db=check_copy)

        with closing(sqlite3.connect(str(check_copy))) as raw_conn, raw_conn:
            raw_conn.execute("PRAGMA foreign_keys = OFF")
            raw_conn.execute("DELETE FROM " + source_anchors.BLOB_DIRTY + " WHERE sha256 = ?", ("f" * 64,))
            prev_ver, prev_uid = raw_conn.execute(
                "SELECT version, version_uid FROM artifact_versions WHERE entity_id = 'artifact:bench' ORDER BY version DESC LIMIT 1"
            ).fetchone()
            orphan_uid = "00000000-0000-4000-8000-000000000077"
            raw_conn.execute(
                "INSERT INTO artifact_versions (entity_id, version, version_uid, parent_uid, request_id, digest, "
                "project_id, created_at, closed) VALUES ('artifact:bench', ?, ?, ?, 'req-orphan-99', 'd99', "
                "'search', '2026-12-07T00:00:00Z', 0)",
                (prev_ver + 1, orphan_uid, prev_uid),
            )
            raw_conn.execute(
                "INSERT INTO artifact_files VALUES ('artifact:bench', ?, 'orphan.txt', ?, 'text/plain')",
                (orphan_uid, "e" * 64),
            )
        with self.assertRaisesRegex(memory.MemoryError, "artifact_files references a digest missing from artifact_blobs"):
            self.store.run_cli("check", db=check_copy)

        from artifact_legacy_fixture import previous_artifact_layout

        s6_copy = self.store.root / "r3_s6_shortlink.sqlite3"
        with closing(memory.connect(self.store.db, readonly=True)) as src_conn, closing(
            sqlite3.connect(str(s6_copy))
        ) as dst_conn:
            src_conn.backup(dst_conn)
        with closing(sqlite3.connect(str(s6_copy))) as raw_conn, raw_conn:
            for tbl in ("scenario_events", "scenario_steps", "scenario_runs"):
                raw_conn.execute("DROP TABLE IF EXISTS " + tbl)
            previous_artifact_layout(raw_conn, 6)
            raw_conn.execute("PRAGMA user_version = 6")
            raw_conn.execute(
                "INSERT INTO metadata VALUES (?, 'richi://artifact/corrupt')",
                (artifact_shortlinks.KEY_PREFIX + "B" * 16,),
            )
        with self.assertRaisesRegex(memory.MemoryError, "artifact short links invalid"):
            self.store.run_cli("check", db=s6_copy)

        # 5) R3-T1 (M1): `storage-panel.js` optimize plan/apply UI sends `{ apply: false/true }` and renders `fts_rebuild`.
        import shutil
        import test_storage_panel

        if shutil.which("node"):
            panel_tester = test_storage_panel.StoragePanelLogicTests("test_full_storage_panel_renders_diff_task_history_and_admin_contracts")
            panel_tester.run_storage_panel_script(r"""
              const baseFetch = globalThis.fetch;
              globalThis.fetch = async (url, init = {}) => {
                const u = new URL(url, 'http://127.0.0.1');
                if ((init.method || 'GET') === 'POST' && u.pathname === '/api/storage/optimize') {
                  const parsedBody = init.body ? JSON.parse(init.body) : {};
                  recordedPosts.push({ path: u.pathname, headers: init.headers || {}, body: parsedBody });
                  const isApply = Boolean(parsedBody.apply);
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                      status: isApply ? 'applied' : 'plan',
                      backup: isApply ? '/tmp/backups/memory-test.sqlite3' : null,
                      actions: [
                        { action: 'fts_rebuild', status: isApply ? 'completed' : 'planned', reason: 'repair_fts_drift' },
                        { action: 'planner_optimize', status: isApply ? 'completed' : 'planned' },
                      ],
                    }),
                  };
                }
                return baseFetch(url, init);
              };
              location.hash = '#storage?tab=admin';
              await globalThis.RichiStorage.activate(location.hash);
              const planOptBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent === 'План');
              await planOptBtn.dispatchAsync('click', {});
              assert.equal(recordedPosts.at(-1).path, '/api/storage/optimize');
              assert.deepEqual(recordedPosts.at(-1).body, { apply: false });
              assert.match(mount.textContent, /fts_rebuild: planned/);
              const applyOptBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Применить с бэкапом');
              await applyOptBtn.dispatchAsync('click', {});
              assert.equal(recordedPosts.at(-1).path, '/api/storage/optimize');
              assert.deepEqual(recordedPosts.at(-1).body, { apply: true });
              assert.match(mount.textContent, /fts_rebuild: completed/);
              assert.match(mount.textContent, /memory-test\.sqlite3/);
            """)


if __name__ == "__main__":
    unittest.main()
