"""Schema 7 upgrades, journal constraints and recovery on disposable catalogs."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from artifact_legacy_fixture import previous_artifact_layout
import test_artifact_storage
from richi import artifact_backup, artifact_workspace, memory


class ArtifactTaskEventSchemaTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.version = self.store.publish()
        self.key = ("artifact:bench", self.version["version_uid"], "search", "task:compare", "used")
        self.store.art("link", self.version["version_uri"], "--project", "search", "--task", "task:compare",
                       "--role", "used")
        self.generation = self.store.art("show", self.version["version_uri"], "--section", "tasks")["generation"]
        self.at = "2026-01-15T12:34:56.123456Z"

    def append(self, conn, revision, state, *, key=None, reason="Checked input", at=None):
        conn.execute("INSERT INTO artifact_task_events VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (*(key or self.key), revision, state, reason, self.at if at is None else at, self.generation))

    def test_sql_requires_an_existing_use_and_consecutive_immutable_transitions(self):
        with closing(memory.connect(self.store.db)) as conn:
            for key, revision, state in (
                (self.key, 2, "reinstated"), (self.key, 0, "reinstated"), (self.key, 1, "reinstated"),
                (self.key, 1.5, "revoked"), ((*self.key[:-1], "produced"), 1, "revoked"),
                ((*self.key[:3], "missing", "used"), 1, "revoked"),
            ):
                with self.subTest(key=key, revision=revision, state=state), self.assertRaises(sqlite3.IntegrityError):
                    self.append(conn, revision, state, key=key)
            for reason in ("", " ", " x", "x\u00a0", "a\x00b", "a\nb", "a\u0085b", "a" * 301):
                with self.subTest(reason=reason), self.assertRaises(sqlite3.IntegrityError):
                    self.append(conn, 1, "revoked", reason=reason)
            for at in ("", "later", "2026-01-15T12:34:56", "2026-01-15T24:34:56Z", "2026-03-32T01:23:45Z",
                       self.at + "\x00extra"):
                with self.subTest(at=at), self.assertRaises(sqlite3.IntegrityError):
                    self.append(conn, 1, "revoked", at=at)

            def active():
                return [tuple(r) for r in conn.execute(
                    "SELECT role,revision FROM artifact_active_tasks ORDER BY role")]

            self.assertEqual(active(), [("produced", None), ("used", 0)])
            old_insert = """INSERT INTO artifact_task_events
                (entity_id,version_uid,project_id,task_id,role,revision,state,reason,at) VALUES (?,?,?,?,?,?,?,?,?)"""
            values = (*self.key, 1, "revoked", "Reviewed evidence", self.at)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "generation"):
                conn.execute(old_insert, values)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "generation"):
                conn.execute("INSERT INTO artifact_task_events VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (*values, "299df16a-ca92-4263-8cee-c3f1fa75ad0a"))
            self.append(conn, 1, "revoked")
            self.assertEqual(active(), [("produced", None)])
            for sql in ("UPDATE artifact_task_events SET reason='different'", "DELETE FROM artifact_task_events",
                        "INSERT OR REPLACE INTO artifact_task_events SELECT * FROM artifact_task_events",
                        "DELETE FROM entries WHERE id='task:compare'",
                        "DELETE FROM entry_projects WHERE entry_id='task:compare'"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql)
            self.append(conn, 2, "reinstated", at="2026-01-14T00:00:00Z")
            self.assertEqual(active(), [("produced", None), ("used", 2)])

    def test_upgrade_6_is_atomic_and_preserves_fact_ids_uuid_and_generation(self):
        def originals(conn):
            return ([tuple(row) for row in conn.execute("SELECT rowid,* FROM artifact_tasks ORDER BY rowid")],
                    dict(conn.execute("SELECT key,value FROM metadata")))

        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 6)
            before = originals(conn)
            conn.execute("""CREATE TRIGGER owner_log INSTEAD OF DELETE ON artifact_projected_links
                BEGIN SELECT RAISE(ABORT,'owner notification'); END""")

        install = artifact_workspace.install_task_events

        def interrupted(conn, api):
            install(conn, api)
            raise sqlite3.OperationalError("interrupted after DDL")

        with patch.object(artifact_workspace, "install_task_events", interrupted):
            with self.assertRaisesRegex(memory.MemoryError, "rolled back.*interrupted after DDL"):
                self.store.run_cli("migrate")
        with closing(memory.connect(self.store.db)) as conn:
            self.assertEqual(originals(conn), before)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='artifact_task_events'").fetchone())
            conn.execute("SELECT * FROM artifact_projected_links").fetchall()
        result = self.store.run_cli("migrate")
        self.assertEqual((result["status"], result["from_version"], result["schema_version"]), ("migrated", 6, memory.SCHEMA))
        with closing(memory.connect(Path(result["backup"]), readonly=True)) as old:
            self.assertEqual(originals(old), before)
            self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 6)
        with closing(memory.connect(self.store.db)) as conn:
            self.assertEqual(originals(conn), before)
            self.assertEqual(conn.execute("SELECT count(*) FROM artifact_task_events").fetchone()[0], 0)
            self.assertEqual([r[0] for r in conn.execute("SELECT membership_id FROM artifact_active_tasks ORDER BY 1")],
                             [r[0] for r in before[0]])
            self.assertEqual(conn.execute("SELECT revision FROM artifact_active_tasks WHERE role='used'").fetchone()[0], 0)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "owner notification"):
                conn.execute("DELETE FROM artifact_projected_links")
        self.assertEqual(self.store.run_cli("migrate")["status"], "existing")

    def test_schema_7_draft_migration_and_restore_preserve_history_without_claiming_untracked_receipts(self):
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 7)
            conn.execute("DROP VIEW artifact_projected_links")
            conn.execute("DROP VIEW artifact_active_tasks")
            conn.execute("DROP TABLE artifact_task_events")
            fixture = Path(__file__).parent / "fixtures" / "artifact_task_schema_7_draft.sql"
            memory.execute_script(conn, fixture.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO artifact_task_events VALUES (?,?,?,?,?,?,?,?,?)",
                         (*self.key, 1, "revoked", "Wrong run", self.at))
        show = ("show", self.version["version_uri"], "--project", "search", "--section", "task-history")
        flags = (self.version["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        original = ("unlink", *flags, "--expected-revision", 0, "--expected-generation", self.generation,
                    "--reason", "Wrong run")
        history = self.store.art(*show)["task-history"]
        self.store.assertCode("migration_required", self.store.art, *original)
        bundle = self.store.root / "draft-7"
        self.store.art("backup", "--output", bundle)
        for operation in ("migrate", "restore"):
            with self.subTest(operation=operation):
                if operation == "migrate":
                    result = self.store.run_cli("migrate")
                    self.assertEqual((result["status"], result["from_version"], result["schema_version"]),
                                     ("migrated", 7, memory.SCHEMA))
                else:
                    self.store.lose_db()
                    self.assertEqual(self.store.art("restore", bundle)["status"], "restored")
                page = self.store.art(*show)
                self.assertEqual(page["task-history"], history)
                self.store.assertCode("revision_conflict", self.store.art, *original)
                result = self.store.art("reinstate", *flags, "--expected-revision", 1,
                                        "--expected-generation", page["generation"], "--reason", "Checked source")
                self.assertEqual((result["revision"], result["state"]), (2, "reinstated"))

    def test_schema_6_bundle_prepare_resume_at_6_and_completed_replay(self):
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 6)
        bundle = self.store.root / "before-migration"
        self.store.art("backup", "--output", bundle)
        self.assertEqual(json.loads((bundle / "manifest.json").read_text())["database_schema"], 6)
        self.store.lose_db()
        # The previous release had installed exactly this schema before its completion callback failed.
        with patch.object(memory, "SCHEMA", 6), patch.object(artifact_backup, "finish", side_effect=InterruptedError):
            with self.assertRaises(artifact_backup.ArtifactError) as failure:
                self.store.art("restore", bundle)
        attempt = failure.exception.details["attempt_uuid"]
        resumed = self.store.art("restore", "--resume-pending", attempt)
        self.assertEqual((resumed["status"], resumed["schema_version"], resumed["next_command"]),
                         ("restored", 6, "richi migrate"))
        self.assertEqual(self.store.art("restore", bundle), dict(resumed, status="replayed"))
        self.store.run_cli("migrate")
        replay = self.store.art("restore", bundle)
        self.assertEqual(replay, dict(status="replayed", attempt_uuid=attempt, bundle_id=resumed["bundle_id"]))
        self.assertEqual(self.store.art("cat", self.version["files"][0]["uri"])["text"], '{"p95_ms":8.4}')

    def test_new_bundle_roundtrip_preserves_every_event_and_its_active_state(self):
        for revision, state in ((1, "revoked"), (2, "reinstated")):
            with closing(memory.connect(self.store.db)) as conn:
                self.append(conn, revision, state)
                events = [tuple(row) for row in conn.execute("SELECT * FROM artifact_task_events ORDER BY revision")]
            bundle = self.store.root / state
            self.store.art("backup", "--output", bundle)
            self.store.lose_db()
            self.assertEqual(self.store.art("restore", bundle)["status"], "restored")
            self.assertEqual(self.store.art("restore", bundle)["status"], "replayed")
            self.generation = self.store.art("show", self.version["version_uri"], "--section", "tasks")["generation"]
            with closing(memory.connect(self.store.db)) as conn:
                self.assertEqual([tuple(row) for row in conn.execute(
                    "SELECT * FROM artifact_task_events ORDER BY revision")], events)
                active = conn.execute("SELECT revision FROM artifact_active_tasks WHERE role='used'").fetchall()
                self.assertEqual([row[0] for row in active], [] if state == "revoked" else [revision])

    def test_resealed_bundle_with_missing_append_guard_is_refused(self):
        self.assert_resealed_bundle_refused("constraints", "invalid_bundle")

    def test_resealed_bundle_with_revision_gap_is_refused(self):
        self.assert_resealed_bundle_refused("gap", "integrity_error")

    def test_resealed_bundle_with_orphaned_events_is_refused(self):
        self.assert_resealed_bundle_refused("foreign_key", "integrity_error")

    def test_resealed_bundle_disguised_as_schema_6_is_refused(self):
        self.assert_resealed_bundle_refused("false_legacy", "invalid_bundle")

    def test_resealed_bundle_with_incorrect_projection_is_refused(self):
        self.assert_resealed_bundle_refused("projection", "invalid_bundle")

    def assert_resealed_bundle_refused(self, change, code):
        with closing(memory.connect(self.store.db)) as conn:
            self.append(conn, 1, "revoked")
            self.append(conn, 2, "reinstated")
        bundle = self.store.root / "broken"
        self.store.art("backup", "--output", bundle)
        snapshot = bundle / "database.sqlite3"
        manifest_path = bundle / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        self.store.lose_db()
        with closing(sqlite3.connect(snapshot)) as conn, conn:
            if change == "constraints":
                conn.execute("DROP TRIGGER artifact_task_events_append")
                conn.execute("""CREATE TRIGGER artifact_task_events_append BEFORE INSERT ON artifact_task_events
                    BEGIN SELECT 1; END""")
            elif change == "false_legacy":
                conn.execute("PRAGMA user_version=6")
                manifest["database_schema"] = 6
            elif change == "projection":
                conn.execute("DROP VIEW artifact_active_tasks")
                conn.execute("""CREATE VIEW artifact_active_tasks AS
                    SELECT t.*,t.rowid AS membership_id,0 AS revision FROM artifact_tasks t""")
            else:
                table = "artifact_task_events" if change == "gap" else "artifact_tasks"
                name = table + "_delete"
                trigger = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
                conn.execute("DROP TRIGGER " + name)
                conn.execute("DELETE FROM " + table + (" WHERE revision=1" if change == "gap" else " WHERE role='used'"))
                conn.execute(trigger)
        size, sha = artifact_backup.size_digest(snapshot)
        manifest["database"].update(size_bytes=size, sha256=sha)
        manifest_path.write_text(json.dumps(manifest))
        self.store.assertCode(code, self.store.art, "restore", bundle)
        self.assertFalse(self.store.db.exists())
