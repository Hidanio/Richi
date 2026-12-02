"""Workspace locks and cold recovery on Linux directories with different case semantics."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi import artifact_paths, artifact_workspace as workspace, memory, private_files
from richi_launcher.config import resolve_settings
import test_artifact_registration


class LinuxDatabaseAliasTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_registration.ArtifactRegistrationTests()
        self.store.setUp()
        self.addCleanup(self.store.doCleanups)
        # Also exercise the Linux branch on a case-insensitive macOS CI volume.
        for module in (workspace, artifact_paths):
            platform = patch.object(module, "sys", SimpleNamespace(platform="linux"))
            platform.start()
            self.addCleanup(platform.stop)
        self.directory = self.store.root / "Databases"
        self.directory.mkdir()
        self.primary = self.directory / "Legacy.sqlite3"
        self.alias = self.directory / "LEGACY.SQLITE3"
        self.store.legacy_store(self.primary)

    def test_existing_legacy_lock_and_cold_restore(self):
        primary = resolve_settings(db=str(self.primary))
        alias = resolve_settings(db=str(self.alias))
        case_alias = self.alias.exists()
        if case_alias:
            self.assertTrue(self.primary.samefile(self.alias))
            self.assertEqual(workspace.guard_path(primary), workspace.guard_path(alias))
            with memory.database_guard(self.alias):
                with self.assertRaises(workspace.ArtifactError) as busy:
                    self.store.run_cli("migrate", db=self.primary)
                self.assertEqual(busy.exception.code, "busy")
        else:
            self.store.legacy_store(self.alias)
            self.assertNotEqual(workspace.guard_path(primary), workspace.guard_path(alias))
            self.store.run_cli("migrate", db=self.alias)
        self.store.run_cli("migrate", db=self.primary)
        bundle = self.store.root / "bundle"
        self.store.run_cli("artifact", "backup", "--output", bundle, db=self.primary)
        actual = workspace.guard_path(primary)
        with closing(sqlite3.connect(self.primary)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        self.primary.rename(self.store.root / "saved.sqlite3")
        if case_alias:
            self.assertEqual(workspace.guard_path(alias), actual)
            restored = self.store.run_cli("artifact", "restore", bundle, db=self.alias)
            self.assertEqual(restored["status"], "restored")
        else:
            self.assertNotEqual(workspace.guard_path(alias), actual)
            with self.assertRaises(workspace.ArtifactError) as other:
                self.store.run_cli("artifact", "restore", bundle, db=self.alias)
            self.assertEqual(other.exception.code, "workspace_mismatch")
            self.assertEqual(self.store.run_cli("artifact", "restore", bundle, db=self.primary)["status"], "restored")

    def test_old_registration_without_evidence_requires_its_spelling(self):
        self.primary.rename(self.store.root / "saved.sqlite3")
        before = {"database": str(self.primary)}
        with self.assertRaises(workspace.ArtifactError) as uncertain:
            workspace.database_registration(self.alias, {"legacy": before})
        self.assertEqual(uncertain.exception.code, "workspace_mismatch")
        self.assertEqual(workspace.database_registration(self.primary, {"legacy": before}), ("legacy", before))
        alternate = {"database": str(self.alias)}
        records = {"legacy": before, "other": alternate}
        self.assertEqual(workspace.database_registration(self.primary, records), ("legacy", before))
        self.assertEqual(workspace.database_registration(self.alias, records), ("other", alternate))

    def test_first_reads_after_restore_use_the_installed_snapshot(self):
        if not self.alias.exists():
            self.skipTest("requires a case-insensitive directory")
        for move_parent in (False, True):
            folder = self.directory / ("Catalog%d" % move_parent)
            folder.mkdir()
            db = folder / "Measurements.sqlite3"
            alias = (folder.with_name(folder.name.upper()) / db.name if move_parent
                     else db.with_name(db.name.upper()))
            with self.subTest(directory_alias=move_parent):
                command = self.store.run_cli
                command("init", db=db)
                project = self.store.root / "project.json"
                project.write_text(json.dumps({"id": "p", "name": "Snapshot project"}))
                command("project", "upsert", "--json", project, db=db)
                source = self.store.root / "metric.txt"
                source.write_text("snapshot bytes")
                receipt = command("artifact", "put", source, "--id", "m", "--title", "M", "--type", "report",
                                  "--project", "p", "--base", "0", "--request-id", "r", db=db)
                uri = receipt["files"][0]["uri"]
                bundle = self.store.root / ("backup%d" % move_parent)
                command("artifact", "backup", "--output", bundle, db=alias)
                project.write_text(json.dumps({"id": "p", "name": "Later project"}))
                command("project", "upsert", "--json", project, db=db)
                self.assertEqual(command("project", "list", db=alias)["projects"][0]["name"], "Later project")
                with closing(sqlite3.connect(db)) as conn:
                    conn.execute("PRAGMA journal_mode=DELETE").fetchone()
                offline = self.store.root / ("offline%d" % move_parent)
                if move_parent:
                    folder.rename(offline)
                else:
                    for suffix in ("", "-wal", "-shm", "-journal"):
                        old = Path(str(db) + suffix)
                        if old.exists():
                            old.rename(Path(str(offline) + suffix))
                command("artifact", "restore", bundle, db=db if move_parent else alias)
                self.assertEqual(command("project", "list", db=alias)["projects"][0]["name"], "Snapshot project")
                self.assertEqual(command("artifact", "cat", uri, db=alias)["text"], "snapshot bytes")

    def test_exact_existing_files_with_different_case_keep_separate_data(self):
        if self.alias.exists():
            self.skipTest("requires a case-sensitive directory")
        command = self.store.run_cli
        command("migrate", db=self.primary)
        self.store.legacy_store(self.alias)
        self.assertEqual(workspace.canonical_database(self.alias), self.alias)
        command("migrate", db=self.alias)
        project = self.store.root / "project.json"
        for path in (self.primary, self.alias):
            project.write_text(json.dumps({"id": "p", "name": path.name}))
            command("project", "upsert", "--json", project, db=path)
        for path in (self.primary, self.alias):
            self.assertEqual(command("project", "list", db=path)["projects"][0]["name"], path.name)

    def test_unproven_live_alias_requires_registered_spelling(self):
        registered = self.directory / "r"
        selected = self.directory / "R"
        registered.touch()
        # Model a cached alias with a different inode. This one-letter name
        # has no third spelling that can prove the live mount's lookup rules.
        original = Path.samefile
        def samefile(path, other):
            return False if {path, other} == {registered, selected} else original(path, other)
        records = {"db": {"database": str(registered)}}
        def identity(path):
            return (1, 2 if path == registered else 3, "")
        with patch.object(Path, "samefile", samefile), patch.object(workspace, "location_identity", identity):
            with self.assertRaisesRegex(workspace.ArtifactError, "registered spelling"):
                workspace.database_registration(selected, records)
            with patch.object(artifact_paths.os, "scandir", side_effect=PermissionError):
                with self.assertRaisesRegex(workspace.ArtifactError, "registered spelling"):
                    workspace.database_registration(selected, records)
                self.assertEqual(workspace.database_registration(registered, records)[0], "db")

    def test_loss_of_directory_does_not_allow_init_via_unknown_spelling(self):
        self.store.run_cli("migrate", db=self.primary)
        bundle = self.store.root / "backup"
        self.store.run_cli("artifact", "backup", "--output", bundle, db=self.primary)
        alternate = self.directory.with_name("DATABASES") / self.primary.name
        if alternate.exists():
            self.store.run_cli("project", "list", db=alternate)
        self.directory.rename(self.store.root / "offline")
        with self.assertRaises(workspace.ArtifactError) as refused:
            self.store.run_cli("init", db=alternate)
        self.assertEqual(refused.exception.code, "workspace_mismatch")
        self.assertFalse(self.primary.exists())
        self.assertEqual(self.store.run_cli("artifact", "restore", bundle, db=self.primary)["status"], "restored")

    def test_first_registry_lock_contends_with_the_next_opener(self):
        registry = self.directory / "artifact-stores.json"
        with private_files.locked(registry):
            with self.assertRaises(TimeoutError), private_files.locked(registry, timeout=0):
                self.fail("Both registration writers acquired the lock")

    def test_two_first_inits_share_the_new_inode_before_reserving(self):
        if not self.alias.exists():
            self.skipTest("requires a case-insensitive directory")
        for fail in (False, True):
            with self.subTest(sqlite_busy=fail):
                db = self.directory / ("First%d.sqlite3" % fail)
                alias = db.with_name(db.name.upper())
                before_open, after_open = threading.Barrier(2), threading.Barrier(2)
                reserved, competitor_done = threading.Event(), threading.Event()
                open_db, initialize = memory.connect, memory.initialize

                def open_together(path, **options):
                    before_open.wait(10)
                    conn = open_db(path, **options)
                    after_open.wait(10)
                    if path == alias:
                        self.assertTrue(reserved.wait(10))
                    return conn

                def first_writer(conn, path, store_uuid):
                    self.assertEqual(path, db, "Two writers entered the same pending reservation")
                    reserved.set()
                    self.assertTrue(competitor_done.wait(10))
                    if fail:
                        with closing(sqlite3.connect(path)) as other:
                            other.execute("BEGIN IMMEDIATE")
                            conn.execute("PRAGMA busy_timeout=1")
                            return initialize(conn, path, store_uuid)
                    return initialize(conn, path, store_uuid)

                with patch.object(memory, "connect", open_together), patch.object(memory, "initialize", first_writer):
                    with ThreadPoolExecutor(2) as pool:
                        writer = pool.submit(self.store.run_cli, "init", db=db)
                        second = pool.submit(self.store.run_cli, "init", db=alias)
                        try:
                            with self.assertRaises(workspace.ArtifactError) as busy:
                                second.result(15)
                            self.assertEqual(busy.exception.code, "busy")
                        finally:
                            competitor_done.set()
                        if fail:
                            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                                writer.result(15)
                        else:
                            self.assertEqual(writer.result(15)["status"], "created")
                if fail:
                    self.assertIsNone(workspace.database_registration(db, workspace.registry())[1])
                    self.assertEqual(self.store.run_cli("init", db=db)["status"], "created")
                self.assertEqual(self.store.run_cli("init", db=alias)["status"], "existing")
                record = workspace.database_registration(db, workspace.registry())[1]
                with closing(sqlite3.connect(db)) as conn:
                    self.assertEqual(workspace.metadata(conn, "artifact_store_uuid"), record["uuid"])
                    self.assertEqual(record["state"], "active")
