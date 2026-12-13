"""Regression tests for the lifecycle of the independent workspace registration."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
import errno
import hashlib
import io
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import urlopen

from cli_environment import cli_environment, free_port, stop_test_map
from artifact_legacy_fixture import previous_artifact_layout
from richi import artifact_backup, artifact_workspace as workspace, graph, memory
from richi_launcher.config import resolve_settings


class ArtifactRegistrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        environment = patch.dict(os.environ, cli_environment(self.root), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.parser = memory.parser()
        self.db = self.root / "memory.sqlite3"

    def run_cli(self, *args, db=None):
        argv = ["--db", str(db or self.db), *map(str, args)]
        return memory.run(self.parser.parse_args(argv), self.parser)

    def installed(self, *args, db=None):
        result = subprocess.run([sys.executable, "-I", "-m", "richi", "--db", str(db or self.db), *map(str, args)],
                                cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def legacy_store(self, path):
        with closing(memory.connect(path, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
            memory.execute_script(conn, (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", ""))
            conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
            conn.execute("PRAGMA user_version=3")

    def displace_database(self, destination, db=None):
        db = db or self.db
        with closing(memory.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        for suffix in ("", "-wal", "-shm", "-journal"):
            old = Path(str(db) + suffix)
            if old.exists():
                old.rename(self.root / (destination + suffix))

    def test_live_legacy_map_guards_first_migration(self):
        from richi_launcher.config import resolve_settings
        from urllib.request import urlopen

        self.legacy_store(self.db)
        self.assertFalse(workspace.registry_path().exists())
        # A live non-map reader still blocks first migration before touching registration.
        with workspace.operation_lock(resolve_settings(db=str(self.db))):
            with self.assertRaises(workspace.ArtifactError) as caught:
                self.run_cli("migrate")
            self.assertEqual(caught.exception.code, "busy")
            self.assertFalse(workspace.registry_path().exists())
            with closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)

        # A background richi map on the unregistered legacy store is paused, migrated and resumed automatically.
        started = self.installed("map", "--port", free_port(), "--no-open")
        try:
            self.assertEqual(self.installed("migrate")["status"], "migrated")
            self.assertTrue(workspace.registry_path().exists())
            with urlopen(started["url"].rstrip("/") + "/api/health", timeout=10) as response:
                resumed = json.load(response)
            self.assertEqual(resumed["database"], str(self.db))
            self.assertNotEqual(resumed["pid"], started["pid"])
        finally:
            stop_test_map(started, str(self.db))

    def test_foreign_database_rejected_before_reserving_path(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE example(id INTEGER)")
        with self.assertRaisesRegex(memory.MemoryError, "nonempty database"):
            self.run_cli("init")
        self.assertEqual(workspace.registry(), {})
        self.db.rename(self.root / "original.sqlite3")
        self.assertEqual(self.run_cli("init")["status"], "created")
        self.assertEqual(len(workspace.registry()), 1)

    def test_registered_metadata_readers_require_the_expected_uuid(self):
        from richi import map_preflight, serve, status

        self.run_cli("init")
        copy = self.root / "diagnostic.sqlite3"
        self.run_cli("backup", "--output", copy)
        records = workspace.registry()
        record, = records.values()
        record["uuid"] = "1488eaed-2719-446a-aec7-3df23e8ca593"
        workspace.persist(records)

        for args in (("graph", "export"), ("query", "select", "--family", "entity"),
                     ("project", "add", self.root, "--id", "sample")):
            with self.subTest(args=args), self.assertRaises(workspace.ArtifactError) as refused:
                self.run_cli(*args)
            self.assertEqual(refused.exception.code, "workspace_mismatch")
        report = status.inspect(self.db, all_projects=True)
        self.assertEqual(report["database"]["status"], "workspace_mismatch")
        self.assertIsNone(report["projects"]["total"])
        with self.assertRaises(workspace.ArtifactError) as refused:
            map_preflight.check_database(self.db)
        self.assertEqual(refused.exception.code, "workspace_mismatch")
        error = io.StringIO()
        with redirect_stderr(error), patch.object(serve, "LoopbackHTTPServer", side_effect=AssertionError("listened")):
            self.assertEqual(serve.main(["--db", str(self.db)]), 1)
        self.assertIn("UUID", json.loads(error.getvalue())["error"])
        self.assertEqual(self.run_cli("check", db=copy)["status"], "ok")
        self.assertEqual(serve.database_schema(copy), memory.SCHEMA)
        record["state"] = "pending"
        workspace.persist(records)
        with self.assertRaises(workspace.ArtifactError) as refused:
            self.run_cli("graph", "export")
        self.assertEqual(refused.exception.code, "workspace_mismatch")

    def test_artifact_layout_with_missing_identity_cannot_be_read_as_a_legacy_backup(self):
        self.run_cli("init")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM metadata WHERE key='artifact_store_uuid'")
        for version in (7, 6, 4):
            with self.subTest(version=version):
                with closing(sqlite3.connect(self.db)) as conn:
                    conn.execute("PRAGMA user_version=" + str(version))
                with self.assertRaises(workspace.ArtifactError) as refused:
                    self.run_cli("graph", "export")
                self.assertEqual(refused.exception.code, "workspace_mismatch")

    def test_restore_pre_artifact_backup_with_owner_triggers_named_like_tables(self):
        self.legacy_store(self.db)
        with closing(memory.connect(self.db)) as conn:
            for schema in ("tracker_schema.sql", "board_schema.sql"):
                memory.execute_script(conn, (memory.BASE / schema).read_text())
            graph.index_tracker_sources(conn)
            conn.execute("PRAGMA user_version=5")
            for name in ("artifact_catalog", "Artifact_Versions"):
                conn.execute("CREATE TRIGGER " + name + " AFTER INSERT ON projects BEGIN SELECT 1; END")
        saved = self.run_cli("migrate")["backup"]
        self.displace_database("upgraded")
        self.run_cli("backup", "--output", self.db, db=saved)
        self.assertEqual(self.run_cli("check")["schema_version"], 5)
        self.assertEqual(self.run_cli("migrate")["status"], "migrated")

    def test_flat_recovery_renews_artifact_draft_and_schema_6_generation_before_migration(self):
        for schema in (4, 6):
            with self.subTest(schema=schema):
                db = self.root / f"catalog-{schema}.sqlite3"
                self.run_cli("init", db=db)
                with closing(memory.connect(db)) as conn, memory.transaction(conn):
                    previous_artifact_layout(conn, schema)
                    original = workspace.metadata(conn, "artifact_generation")
                saved = self.run_cli("migrate", db=db)["backup"]
                alias = db.with_name(db.name.swapcase())
                destination = alias if alias.exists() else db
                self.displace_database(f"before-{schema}", db)
                restored = self.run_cli("backup", "--output", destination, db=saved)
                self.assertEqual(restored["backup"], str(db))
                with closing(memory.connect(db)) as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], schema)
                    generation = workspace.metadata(conn, "artifact_generation")
                    self.assertNotEqual(generation, original)
                self.assertEqual(self.run_cli("migrate", db=db)["schema_version"], memory.SCHEMA)
                with closing(memory.connect(db)) as conn:
                    self.assertEqual(workspace.metadata(conn, "artifact_generation"), generation)

    def test_flat_recovery_respects_destination_uuid_lock_and_pending_restore(self):
        self.run_cli("init")
        snapshot = self.root / "saved.sqlite3"
        self.run_cli("backup", "--output", snapshot)
        foreign = self.root / "foreign.sqlite3"
        self.run_cli("init", db=foreign)
        self.displace_database("original")
        settings = resolve_settings(db=str(self.db))
        with self.assertRaises(workspace.ArtifactError) as refused:
            self.run_cli("backup", "--output", self.db, db=foreign)
        self.assertEqual(refused.exception.code, "workspace_mismatch")
        with workspace.operation_lock(settings, create=True), self.assertRaises(workspace.ArtifactError) as busy:
            self.run_cli("backup", "--output", self.db, db=snapshot)
        self.assertEqual(busy.exception.code, "busy")
        attempt = "72c394f0-f3f4-4604-a850-a33e5ff935fe"
        artifact_backup.persist(settings, dict(phase="pending", attempt_uuid=attempt))
        with self.assertRaises(workspace.ArtifactError) as busy:
            self.run_cli("backup", "--output", self.db, db=snapshot)
        self.assertEqual((busy.exception.code, busy.exception.details["attempt_uuid"]), ("busy", attempt))
        self.assertFalse(self.db.exists())

    def test_failed_migration_can_retry_after_restoring_its_verified_copy(self):
        for prior_state in ("new", "active", "pending"):
            with self.subTest(prior_state=prior_state):
                folder = self.root / prior_state
                folder.mkdir()
                db = folder / "memory.sqlite3"
                self.legacy_store(db)
                if prior_state == "active":
                    migration = self.run_cli("migrate", db=db)
                    db.rename(folder / "schema4.sqlite3")
                    self.run_cli("backup", "--output", db, db=migration["backup"])
                records = workspace.registry()
                if prior_state == "pending":
                    # The first process disappeared after reserving the legacy inode.
                    settings = resolve_settings(db=str(db))
                    stat = db.stat()
                    interrupted = dict(
                        uuid="72c394f0-f3f4-4604-a850-a33e5ff935fe", state="pending",
                        data_dir=str(settings.data_dir), database=str(db), identity=[stat.st_dev, stat.st_ino],
                    )
                    workspace.persist({**records, workspace.key_for(settings): interrupted})
                previous_backups = set((folder / "backups").glob("*.sqlite3"))
                with patch.object(memory.graph, "_migrate_entities_v3", side_effect=sqlite3.OperationalError("disk full")):
                    with self.assertRaisesRegex(memory.MemoryError, "rolled back.*disk full") as failure:
                        self.run_cli("migrate", db=db)
                self.assertEqual(workspace.registry(), records)
                backup, = set((folder / "backups").glob("*.sqlite3")) - previous_backups
                self.assertIn(str(backup), str(failure.exception))
                db.rename(folder / "rolled-back.sqlite3")
                self.run_cli("backup", "--output", db, db=backup)
                self.assertEqual(self.run_cli("migrate", db=db)["status"], "migrated")
                self.assertEqual(self.run_cli("artifact", "list", db=db)["rows"], [])
                if prior_state == "active":
                    self.assertEqual(workspace.registry(), records)

    def test_installed_restore_help_locates_offline_recovery_steps(self):
        help_text = subprocess.check_output(
            [sys.executable, "-I", "-m", "richi", "help", "artifact", "restore"],
            cwd=self.root, text=True, timeout=30,
        )
        local = Path(next(line.removeprefix("local copy: ") for line in help_text.splitlines()
                          if line.startswith("local copy: ")))
        for guide in (local, local.with_name("ARTIFACTS.ru.md")):
            steps = guide.read_text().split('<a id="pending-legacy-copy"></a>', 1)[1]
            self.assertIn("PRAGMA user_version", steps)
            self.assertIn("artifact_store_uuid", steps)

    def test_owner_can_recover_replaced_legacy_file_after_first_migration_stops(self):
        settings = resolve_settings(db=str(self.db))
        settings.config_file.parent.mkdir(parents=True, exist_ok=True)
        settings.config_file.write_text(json.dumps({"database": str(self.db), "data_dir": str(settings.data_dir)}))
        settings.config_file.chmod(0o600)
        other = self.root / "other.sqlite3"
        self.run_cli("init", db=other)
        original_records = workspace.registry()
        self.legacy_store(self.db)
        with closing(memory.connect(self.db)) as conn:
            memory.project_put(conn, {"id": "known", "name": "Original project"})

        child = """
import os, sys
from unittest.mock import patch
from richi import graph, memory
with patch.object(graph, "_migrate_entities_v3", side_effect=lambda *args: os._exit(75)):
    sys.exit(memory.main(["--db", sys.argv[1], "migrate"]))
"""
        interrupted = subprocess.run([sys.executable, "-c", child, str(self.db)], capture_output=True, timeout=20)
        self.assertEqual(interrupted.returncode, 75, interrupted.stderr)
        backup, = (self.db.parent / "backups").glob("*.sqlite3")
        key = workspace.key_for(settings)
        before = workspace.registry()
        pending = before[key]
        self.assertEqual(pending["state"], "pending")
        self.assertEqual((pending["database"], pending["data_dir"]), (str(self.db), str(settings.data_dir)))
        self.assertFalse(workspace.store_root(pending).exists())
        recovery = self.root / "saved-recovery"
        recovery.mkdir(mode=0o700)
        for path in (settings.config_file, workspace.registry_path(), backup):
            shutil.copy2(path, recovery / path.name)
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(str(self.db) + suffix)
            if path.exists():
                path.rename(recovery / path.name)

        self.run_cli("backup", "--output", self.db, db=backup)
        with self.assertRaisesRegex(workspace.ArtifactError, "richi help artifact restore") as caught:
            self.run_cli("migrate")
        self.assertEqual(caught.exception.code, "workspace_mismatch")
        self.assertEqual(workspace.registry(), before)

        # The owner verifies the closed copy and abandons only its never-active reservation.
        with closing(memory.connect(self.db, readonly=True)) as restored:
            self.assertEqual(restored.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIsNone(workspace.metadata(restored, "artifact_store_uuid"))
            self.assertEqual(restored.execute("SELECT id FROM projects").fetchone()[0], "known")
        records = workspace.registry()
        self.assertEqual(records.pop(key), pending)
        workspace.persist(records)
        self.assertEqual(records, original_records)
        self.assertEqual(self.run_cli("migrate")["status"], "migrated")
        current = workspace.registry()
        activated = current.pop(key)
        self.assertEqual(current, original_records)
        self.assertEqual(activated["state"], "active")
        self.assertNotEqual(activated["uuid"], pending["uuid"])
        self.assertEqual(self.run_cli("check")["status"], "ok")
        self.assertEqual(self.run_cli("project", "list")["projects"][0]["id"], "known")
        self.assertEqual(json.loads((recovery / workspace.registry_path().name).read_text()), before)
        for path in (settings.config_file, backup):
            self.assertEqual((recovery / path.name).read_bytes(), path.read_bytes())

    def test_committed_identity_can_activate_after_provisioning_is_interrupted(self):
        initialize = memory.initialize

        def committed_then_interrupted(*args, **kwargs):
            initialize(*args, **kwargs)
            raise InterruptedError("interrupted after commit")

        with patch.object(memory, "initialize", committed_then_interrupted):
            with self.assertRaisesRegex(InterruptedError, "after commit"):
                self.run_cli("init")
        record, = workspace.registry().values()
        self.assertEqual(record["state"], "pending")
        alias = self.root / "pending-alias.sqlite3"
        os.link(self.db, alias)
        self.assertEqual(self.run_cli("init", db=alias)["status"], "existing")
        self.assertEqual(list(workspace.registry().values()), [dict(record, state="active")])

    def test_first_registration_syncs_profile_ancestors_before_sqlite_commit_on_every_retry(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                anchor = self.root / str(existing)
                profile = anchor / "xdg" / "config" / "richi"
                anchor.mkdir()
                if existing:  # A separate launcher setup already made the profile.
                    profile.mkdir(parents=True)
                db = self.root / ("data-" + str(existing)) / "memory.sqlite3"
                real_sync = os.fsync
                reached = []

                def fail_at_anchor(fd):
                    if os.path.samestat(anchor.stat(), os.fstat(fd)):
                        reached.append(profile.is_dir())
                        raise OSError(errno.EIO, "profile ancestor sync failed")
                    real_sync(fd)

                with patch.object(workspace, "registry_path", return_value=profile / "artifact-stores.json"):
                    with patch.object(os, "fsync", fail_at_anchor), patch.object(
                        memory, "initialize", side_effect=AssertionError("committed before profile sync")
                    ):
                        for _ in range(2):
                            with self.assertRaisesRegex(OSError, "profile ancestor sync failed"):
                                self.run_cli("init", db=db)
                    self.assertEqual(reached, [True, True])
                    self.assertEqual(self.run_cli("init", db=db)["status"], "created")
                    self.assertEqual(self.run_cli("check", db=db)["status"], "ok")

    def test_cleanup_failure_preserves_the_provisioning_error(self):
        persist = workspace.persist

        def fail_cleanup(records):
            if not records:
                raise OSError("cleanup failed")
            persist(records)

        with patch.object(workspace, "persist", fail_cleanup), \
                patch.object(memory, "initialize", side_effect=OSError("initialization failed")):
            with self.assertRaisesRegex(OSError, "initialization failed"):
                self.run_cli("init")
        self.assertEqual(self.run_cli("init")["status"], "created")

    def test_explicit_database_can_become_the_configured_database(self):
        self.run_cli("init")
        settings = resolve_settings(db=str(self.db))
        original = workspace.registration(settings)
        settings.config_file.write_text(json.dumps({"database": str(self.db), "data_dir": str(settings.data_dir)}))
        self.assertEqual(self.run_cli("artifact", "list")["rows"], [])
        self.assertEqual(memory.run(self.parser.parse_args(["artifact", "list"]), self.parser)["rows"], [])
        self.assertEqual(workspace.registration(resolve_settings()), original)
        settings.config_file.write_text(json.dumps({"database": str(self.db), "data_dir": str(self.root / "other")}))
        with self.assertRaises(workspace.ArtifactError) as caught:
            self.run_cli("artifact", "list")
        self.assertEqual(caught.exception.code, "workspace_mismatch")

    def test_registration_with_a_launcher_predating_the_environ_option(self):
        import richi_launcher

        config = self.root / "selected.json"
        config.write_text(json.dumps({"database": str(self.db), "data_dir": str(self.root / "data")}))
        # A dev runtime uses the installed launcher's resolver. Model its older
        # signature in a fresh process, before any runtime module imports it.
        runner = """
import sys
sys.path[:0] = sys.argv[1:3]
from richi_launcher import config
current = config.resolve_settings
def legacy(db=None, config_file=None, port=None, workspace=None, config_required=None):
    return current(db, config_file, port, workspace, config_required)
config.resolve_settings = legacy
from richi import memory
sys.exit(memory.main(sys.argv[3:]))
"""
        argv = [sys.executable, "-I", "-B", "-c", runner, str(memory.BASE.parent),
                str(Path(richi_launcher.__file__).resolve().parents[1]), "--config", str(config), "init"]
        override = self.root / "override.sqlite3"
        for env in (dict(os.environ), dict(os.environ, RICHI_DB=str(override))):
            result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "created")
        self.assertEqual(set(workspace.registry()), {"config:" + str(config), "database:" + str(override)})

    def test_database_aliases_preserve_registration_locks_and_recovery(self):
        primary = self.root / "Legacy.sqlite3"
        alias = self.root / "LEGACY.SQLITE3"
        self.legacy_store(primary)
        original = resolve_settings(db=str(primary))
        alternate = resolve_settings(db=str(alias))
        if not alias.exists():
            self.run_cli("migrate", db=primary)
            self.run_cli("init", db=alias)
            self.assertNotEqual(workspace.guard_path(original), workspace.guard_path(alternate))
            self.assertNotEqual(workspace.registration(original)["uuid"], workspace.registration(alternate)["uuid"])
            return
        self.assertTrue(primary.samefile(alias))
        self.assertEqual(workspace.guard_path(original), workspace.guard_path(alternate))
        with memory.database_guard(alias):
            with self.assertRaises(workspace.ArtifactError) as busy:
                self.run_cli("migrate", db=primary)
        self.assertEqual(busy.exception.code, "busy")
        self.run_cli("migrate", db=primary)
        self.assertEqual(self.run_cli("migrate", db=alias)["status"], "existing")
        record = workspace.registration(alternate)
        self.assertEqual(record, workspace.registration(original))
        self.assertEqual(len(workspace.registry()), 1)
        self.run_cli("project", "add", self.root, "--id", "sample", db=primary)
        source = self.root / "result.txt"
        source.write_text("trial")
        receipt = self.run_cli("artifact", "put", source, "--id", "result", "--type", "report",
                               "--project", "sample", "--base", "0", "--title", "Result",
                               "--request-id", "trial", db=primary)
        uri = receipt["files"][0]["uri"]
        self.assertEqual(self.run_cli("artifact", "cat", uri, db=alias)["text"], "trial")
        # A previous runtime may already have durable coordination files under
        # the registered spelling, including a restore journal after a crash.
        old = workspace.registry_path().parent / (
            "artifact-" + hashlib.sha256(os.fsencode(primary)).hexdigest() + ".lock"
        )
        guard = workspace.guard_path(original)
        if guard != old:
            guard.rename(old)
            guard.with_suffix(".inventory.lock").rename(old.with_suffix(".inventory.lock"))
        self.assertEqual(workspace.guard_path(alternate), old)
        bundle = self.root / "bundle"
        self.run_cli("artifact", "backup", "--output", bundle, db=alias)
        with closing(memory.connect(primary)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        primary.rename(self.root / "lost.sqlite3")
        self.assertEqual(workspace.guard_path(alternate), old)
        self.assertEqual(self.run_cli("artifact", "restore", bundle, db=alias)["status"], "restored")
        self.assertEqual(self.run_cli("artifact", "cat", uri, db=primary)["text"], "trial")
        self.assertEqual(workspace.registration(alternate), record)

    def test_hardlink_readers_and_map_share_the_registered_wal(self):
        from richi import map_preflight
        from richi_launcher import runtime

        alias = self.root / "alternate.sqlite3"
        with closing(memory.connect(self.db, create=True)) as legacy:
            with memory.transaction(legacy):
                memory.execute_script(legacy, (memory.BASE / "schema.sql").read_text())
                legacy.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
                legacy.execute("PRAGMA user_version=1")
            legacy.execute("PRAGMA journal_mode=WAL")
            # A reader holds the old snapshot while migration commits to WAL.
            legacy.execute("BEGIN")
            legacy.execute("SELECT value FROM metadata").fetchone()
            self.run_cli("migrate")
            os.link(self.db, alias)
            self.run_cli("project", "add", self.root, "--id", "latest")
            # Keep the connection open. Only the canonical WAL has the new
            # schema and project until SQLite checkpoints the registered DB.
            with closing(sqlite3.connect(self.db.as_uri() + "?immutable=1", uri=True)) as base:
                self.assertEqual(base.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(self.installed("project", "list", db=alias)["projects"][0]["id"], "latest")
            diagnostic = self.installed("status", db=alias)["diagnostics"]
            self.assertEqual((diagnostic["database"]["path"], diagnostic["projects"]["total"]), (str(self.db), 1))
            self.assertTrue(runtime.preflight(runtime.installed_runtime(), str(alias)))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(map_preflight.check_database(alias), 0)
            port = free_port()
            started = self.installed("map", "--port", port, "--no-open", db=alias)
            try:
                url = started["url"].rstrip("/")
                with urlopen(url + "/api/health", timeout=10) as response:
                    self.assertEqual(json.load(response)["database"], str(self.db))
                with urlopen(url + "/api/graph", timeout=10) as response:
                    self.assertIn("project:latest", {node["id"] for node in json.load(response)["nodes"]})
                self.assertEqual(self.installed("map", "--port", port, "--no-open")["status"], "existing")
                self.assertEqual(self.installed("map", "stop", "--port", port, db=alias)["status"], "stopped")
            finally:
                stop_test_map(started, self.db)

    def test_unregistered_hardlinks_are_rejected_before_opening_sqlite(self):
        self.legacy_store(self.db)
        alias = self.root / "alternate.sqlite3"
        with memory.database_guard(self.db):
            os.link(self.db, alias)
            with patch.object(memory, "connect", side_effect=AssertionError("opened SQLite through a hard link")):
                for path in (self.db, alias):
                    for args in (("project", "list"), ("migrate",), ("artifact", "list")):
                        with self.subTest(path=path, args=args), self.assertRaisesRegex(
                            workspace.ArtifactError, "multiple hard links"
                        ) as refused:
                            self.run_cli(*args, db=path)
                        self.assertEqual(refused.exception.code, "workspace_mismatch")
            self.assertEqual(workspace.registry(), {})
            alias.unlink()
            with self.assertRaises(workspace.ArtifactError) as busy:
                self.run_cli("migrate")
            self.assertEqual(busy.exception.code, "busy")
        self.assertEqual(self.run_cli("migrate")["status"], "migrated")

    def test_unavailable_workspace_does_not_block_another_registered_database(self):
        self.run_cli("init")
        other = self.root / "volume" / "other.sqlite3"
        self.run_cli("init", db=other)
        settings = resolve_settings(db=str(self.db))
        record = workspace.registration(settings)
        guard = workspace.guard_path(settings)
        stat = Path.stat

        def offline(path, *args, **kwargs):
            if path == other:
                raise PermissionError(errno.EACCES, "Volume is unavailable", str(path))
            return stat(path, *args, **kwargs)

        with patch.object(Path, "stat", offline):
            self.assertEqual(self.run_cli("project", "list")["projects"], [])
            self.assertTrue(self.run_cli("artifact", "verify")["complete"])
            self.assertEqual(workspace.registration(settings), record)
            self.assertEqual(workspace.guard_path(settings), guard)
            self.assertEqual(workspace.journal_path(settings), guard.with_suffix(".restore.json"))
            with self.assertRaises(workspace.ArtifactError) as denied:
                self.run_cli("artifact", "verify", db=other)
            self.assertEqual((denied.exception.code, denied.exception.details["complete"]), ("io_error", False))

        # An accessible alias really does name the selected file. Detect its
        # duplicate registration even when the exact spelling already matched.
        alias = self.root / "another-name.sqlite3"
        os.link(self.db, alias)
        records = workspace.registry()
        other_key, = [k for k, row in records.items() if row["database"] == str(other)]
        records[other_key]["database"] = str(alias)
        workspace.persist(records)
        with self.assertRaisesRegex(workspace.ArtifactError, "Conflicting artifact registrations") as conflict:
            self.run_cli("artifact", "list")
        self.assertEqual(conflict.exception.code, "workspace_mismatch")

    def test_fresh_guard_and_pending_journal_survive_loss_of_database(self):
        primary = self.root / "Fresh.sqlite3"
        self.run_cli("init", db=primary)
        alias = self.root / "FRESH.SQLITE3"
        selected = alias if alias.exists() else primary
        original = resolve_settings(db=str(primary))
        alternate = resolve_settings(db=str(selected))
        guard = workspace.guard_path(original)
        self.assertEqual(workspace.guard_path(alternate), guard)
        primary.rename(self.root / "removed.sqlite3")
        self.assertEqual(workspace.guard_path(alternate), guard)
        attempt = "72c394f0-f3f4-4604-a850-a33e5ff935fe"
        artifact_backup.persist(original, {"phase": "pending", "attempt_uuid": attempt})
        with self.assertRaises(workspace.ArtifactError) as pending:
            self.run_cli("artifact", "verify", db=selected)
        self.assertEqual((pending.exception.code, pending.exception.details["attempt_uuid"]), ("busy", attempt))

    def test_guard_key_survives_creation_of_nested_workspace_directories(self):
        from richi_launcher import workspaces

        for name in ("default", "named"):
            home = self.root / name / "Mixed Case Home"
            with self.subTest(name=name), patch.dict(os.environ, cli_environment(home), clear=True):
                initial = resolve_settings()
                database = initial.database
                if name != "default":
                    database = initial.data_dir / "workspaces" / name / "memory.sqlite3"
                first = resolve_settings(db=str(database))
                self.assertFalse(database.parent.exists())
                guard = workspace.guard_path(first)
                if name != "default":
                    workspaces.create_workspace(name)
                args = self.parser.parse_args(["--workspace", name, "init"])
                self.assertEqual(memory.run(args, self.parser)["status"], "created")
                settings = resolve_settings(workspace=name)
                self.assertTrue(guard.exists())
                self.assertEqual(workspace.guard_path(settings), guard)
                self.assertEqual(workspace.journal_path(settings), guard.with_suffix(".restore.json"))
                args = self.parser.parse_args(["--workspace", name, "project", "list"])
                self.assertEqual(memory.run(args, self.parser)["projects"], [])
                if sys.platform == "darwin" and os.pathconf(home, 11) == 0:
                    # A previous build initialized this profile when just HOME existed.
                    old_key = home / str(database.relative_to(home)).casefold()
                    digest = hashlib.sha256(os.fsencode(old_key)).hexdigest()
                    old = guard.with_name("artifact-" + digest + ".lock")
                    guard.rename(old)
                    self.assertEqual(workspace.guard_path(settings), old)
                    self.assertEqual(memory.run(args, self.parser)["projects"], [])

    def test_artifact_errors_include_outer_io_and_incomplete_verification(self):
        self.run_cli("init")
        guard = workspace.guard_path(resolve_settings(db=str(self.db)))
        open_file = os.open

        def denied(path, *args, **kwargs):
            if path == guard:
                raise PermissionError(errno.EACCES, "guard access denied")
            return open_file(path, *args, **kwargs)

        def diagnostic(*args):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(memory.main(["--db", str(self.db), "artifact", *args]), 1)
            return json.loads(stderr.getvalue())

        with patch.object(os, "open", side_effect=denied):
            self.assertEqual(diagnostic("list")["code"], "io_error")
            error = diagnostic("verify")
            self.assertEqual((error["code"], error["complete"]), ("io_error", False))
        with closing(sqlite3.connect(self.db, isolation_level=None)) as locker:
            locker.execute("PRAGMA locking_mode=EXCLUSIVE")
            locker.execute("BEGIN EXCLUSIVE")
            connect = memory.connect
            with patch.object(memory, "connect", side_effect=lambda *a, **kw: connect(*a, timeout=0, **kw)):
                error = diagnostic("verify")
            self.assertEqual((error["code"], error["complete"]), ("busy", False))
        bundle = self.root / "bundle"
        self.run_cli("artifact", "backup", "--output", bundle)
        self.displace_database("saved.sqlite3")
        with patch.object(artifact_backup, "finish", side_effect=InterruptedError("interrupted restore")):
            failure = diagnostic("restore", str(bundle))
        error = diagnostic("verify")
        self.assertEqual((error["code"], error["complete"], error["phase"]), ("busy", False, "pending"))
        self.assertEqual(error["attempt_uuid"], failure["attempt_uuid"])

    def test_incomplete_layout_cannot_be_backed_up_or_restored_from_a_sealed_snapshot(self):
        self.run_cli("init")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("CREATE TABLE user_log(message TEXT)")
            conn.execute("CREATE TRIGGER user_project_insert AFTER INSERT ON projects BEGIN "
                         "INSERT INTO user_log VALUES (NEW.name); END")
            backend = conn.execute("SELECT value FROM metadata WHERE key='search_backend'").fetchone()[0]
        bundle = self.root / "healthy"
        self.run_cli("artifact", "backup", "--output", bundle)
        destination = self.root / "incomplete"
        self.displace_database("original.sqlite3")
        snapshot = bundle / "database.sqlite3"
        manifest_path = bundle / "manifest.json"
        good_bytes, good_manifest = snapshot.read_bytes(), manifest_path.read_bytes()
        wrong_uuid = "UPDATE metadata SET value='invalid' WHERE key='artifact_store_uuid'"
        changes = [
            "ALTER TABLE projects RENAME COLUMN description TO former_description",
            "ALTER TABLE entities RENAME COLUMN title TO former_title",
            "ALTER TABLE entries RENAME COLUMN work_state TO former_work_state",
            "ALTER TABLE entry_events RENAME COLUMN payload_hash TO former_hash",
            "DROP TRIGGER graph_entity_insert",
            "DROP TRIGGER artifact_files_sealed",
            "DROP TABLE tracker_board",
            "ALTER TABLE tracker_board RENAME COLUMN revision TO private_field",
            "ALTER TABLE tracker_items RENAME COLUMN source_ref TO private_field",
            "ALTER TABLE artifact_catalog RENAME COLUMN artifact_type TO former_type",
            "ALTER TABLE artifact_versions RENAME COLUMN commit_oid TO former_oid",
            "ALTER TABLE artifact_files RENAME COLUMN mime TO former_mime",
            "DROP VIEW artifact_projected_links",
            "DROP TABLE entry_events",
            "DELETE FROM metadata WHERE key='artifact_generation'",
            "DELETE FROM metadata WHERE key='search_backend'",
            "UPDATE metadata SET value='unknown' WHERE key='search_backend'",
            wrong_uuid,
        ]
        if backend == "fts5":
            changes.append("DROP TABLE entries_fts")
            changes.append("DROP TRIGGER entries_fts_insert")
        for change in changes:
            with self.subTest(change=change):
                snapshot.write_bytes(good_bytes)
                with closing(sqlite3.connect(snapshot)) as conn, conn:
                    conn.execute(change)
                # The bundle snapshot is standalone (DELETE journal mode).
                # Exercise the live backup path using the same damaged schema.
                self.db.write_bytes(snapshot.read_bytes())
                with self.assertRaises(workspace.ArtifactError) as rejected:
                    self.run_cli("artifact", "backup", "--output", destination)
                expected = "workspace_mismatch" if change == wrong_uuid else "integrity_error"
                self.assertEqual(rejected.exception.code, expected)
                self.assertFalse(destination.exists())
                self.db.unlink()
                size, sha = artifact_backup.size_digest(snapshot)
                manifest = json.loads(good_manifest)
                manifest["database"].update(size_bytes=size, sha256=sha)
                manifest_path.write_text(json.dumps(manifest))
                with self.assertRaises(workspace.ArtifactError) as rejected:
                    self.run_cli("artifact", "restore", bundle)
                self.assertEqual(rejected.exception.code, "invalid_bundle")
                self.assertFalse(self.db.exists())
                self.assertFalse(workspace.journal_path(resolve_settings(db=str(self.db))).exists())

        snapshot.write_bytes(good_bytes)
        manifest_path.write_bytes(good_manifest)
        self.assertEqual(self.run_cli("artifact", "restore", bundle)["status"], "restored")
        self.run_cli("project", "add", self.root, "--id", "sample")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM user_log").fetchone()[0], 1)

    def test_draft_bundle_restores_versions_and_upgrades_only_the_private_copy(self):
        self.run_cli("init")
        self.run_cli("project", "add", self.root, "--id", "sample")
        source = self.root / "trial.txt"
        source.write_text("first")
        first = self.run_cli("artifact", "put", source, "--base", "0", "--id", "trial", "--title", "Trial",
                             "--type", "report", "--request-id", "one", "--project", "sample")
        source.write_text("second")
        second = self.run_cli("artifact", "put", source, "--base", first["version_uid"], "--id", "trial",
                              "--request-id", "two", "--project", "sample")
        # The pre-release schema exposed project_id in graph_links. Its own SQL consumers must survive restore.
        with closing(sqlite3.connect(self.db)) as original:
            original.execute("DROP VIEW graph_links")
            original.execute("""CREATE VIEW graph_links AS
                SELECT *, NULL AS project_id FROM artifact_legacy_links UNION ALL
                SELECT id,id,from_ref,to_ref,kind,knowledge_state,origin,project_id FROM artifact_projected_links""")
            original.execute("CREATE VIEW stored_projects AS SELECT project_id FROM graph_links")
        bundle = self.root / "bundle"
        self.run_cli("artifact", "backup", "--output", bundle)
        path, manifest_path = bundle / "database.sqlite3", bundle / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest["database_schema"], memory.SCHEMA)
        with closing(sqlite3.connect(path)) as draft:
            previous_artifact_layout(draft, 4)
        manifest["database_schema"] = 4

        def seal_snapshot():
            data = path.read_bytes()
            manifest["database"].update(size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            manifest_path.write_text(json.dumps(manifest))

        seal_snapshot()
        draft_snapshot = path.read_bytes()
        self.displace_database("displaced.sqlite3")
        # The public tracker release also used schema number 4, without an
        # artifact identity or catalog. Its database cannot stand in for the draft.
        path.unlink()
        with closing(sqlite3.connect(path)) as public, public:
            memory.execute_script(public, (memory.BASE / "schema.sql").read_text())
            memory.execute_script(public, (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", ""))
            memory.execute_script(public, (memory.BASE / "tracker_schema.sql").read_text())
            public.execute("PRAGMA user_version=4")
        with closing(sqlite3.connect(path)) as public:
            self.assertEqual(public.execute("PRAGMA user_version").fetchone()[0], 4)
        seal_snapshot()
        with self.assertRaises(workspace.ArtifactError) as invalid:
            self.run_cli("artifact", "restore", bundle)
        self.assertEqual(invalid.exception.code, "invalid_bundle")
        self.assertFalse(self.db.exists())
        self.assertFalse(workspace.journal_path(resolve_settings(db=str(self.db))).exists())

        path.write_bytes(draft_snapshot)
        seal_snapshot()
        result = self.run_cli("artifact", "restore", bundle)
        self.assertEqual(result["status"], "restored")
        self.assertEqual(path.read_bytes(), draft_snapshot)
        self.assertEqual(self.run_cli("check")["schema_version"], memory.SCHEMA)
        for version, text, key in ((first, "first", "one"), (second, "second", "two")):
            self.assertEqual(self.run_cli("artifact", "cat", version["files"][0]["uri"])["text"], text)
            self.assertEqual(self.run_cli("artifact", "receipt", key)["version_uid"], version["version_uid"])
        with closing(memory.connect(self.db, readonly=True)) as conn:
            self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())
            self.assertEqual(conn.execute("SELECT count(*) FROM tracker_board").fetchone()[0], 0)
            self.assertIn(("sample",), list(map(tuple, conn.execute("SELECT * FROM stored_projects"))))
        self.assertEqual(self.run_cli("artifact", "restore", bundle)["status"], "replayed")

        self.displace_database("upgraded.sqlite3")
        # A draft writer installed a schema-4 snapshot and exited before "done".
        # Its saved digest covers those exact bytes. Recovery must work without the bundle.
        with patch.object(memory, "SCHEMA", 4), patch.object(artifact_backup, "finish", side_effect=InterruptedError):
            with self.assertRaises(workspace.ArtifactError) as interrupted:
                self.run_cli("artifact", "restore", bundle)
        bundle.rename(self.root / "offline-bundle")
        attempt = interrupted.exception.details["attempt_uuid"]
        resumed = self.run_cli("artifact", "restore", "--resume-pending", attempt)
        self.assertEqual((resumed["status"], resumed["schema_version"], resumed["next_command"]),
                         ("restored", 4, "richi migrate"))
        self.assertEqual(self.run_cli("migrate")["schema_version"], memory.SCHEMA)
        self.assertEqual(self.run_cli("artifact", "cat", first["files"][0]["uri"])["text"], "first")

    def test_slow_migration_allows_provisioning_of_other_workspaces(self):
        legacy = self.root / "legacy.sqlite3"
        fresh = self.root / "fresh.sqlite3"
        self.legacy_store(legacy)
        self.run_cli("init")
        entered, release = threading.Event(), threading.Event()
        real_backup = memory.backup

        def slow_backup(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(15))
            return real_backup(*args, **kwargs)

        with patch.object(memory, "backup", slow_backup), ThreadPoolExecutor(2) as pool:
            migration = pool.submit(self.run_cli, "migrate", db=legacy)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(pool.submit(self.run_cli, "init").result(timeout=5)["status"], "existing")
                self.assertEqual(self.run_cli("artifact", "list")["status"], "ok")
                self.assertEqual(pool.submit(self.run_cli, "init", db=fresh).result(timeout=5)["status"], "created")
            finally:
                release.set()
            self.assertEqual(migration.result(timeout=10)["status"], "migrated")
        records = workspace.registry()
        self.assertEqual({v["database"] for v in records.values()}, {str(p) for p in (self.db, legacy, fresh)})
        self.assertTrue(all(v["state"] == "active" for v in records.values()))

    def test_status_reports_pending_with_working_release_and_dev_runtimes(self):
        fresh = self.installed("status")
        self.assertIn("initialize", [a["code"] for a in fresh["next_actions"]])
        self.run_cli("init")
        bundle = self.root / "bundle"
        self.run_cli("artifact", "backup", "--output", bundle)
        self.displace_database("original.sqlite3")
        missing = self.installed("status")
        self.assertEqual(missing["diagnostics"]["database"]["status"], "restore_required")
        actions = {a["code"]: a["argv"] for a in missing["next_actions"]}
        self.assertNotIn("initialize", actions)
        self.assertEqual(actions["restore_required"][-3:], ["help", "artifact", "restore"])
        with patch.object(artifact_backup, "finish", side_effect=InterruptedError("simulated interruption")):
            with self.assertRaisesRegex(workspace.ArtifactError, "simulated interruption"):
                self.run_cli("artifact", "restore", bundle)
        settings = resolve_settings(db=str(self.db))
        attempt = artifact_backup.journal(settings)["attempt_uuid"]
        for mode in ("release", "dev"):
            with self.subTest(mode=mode):
                if mode == "dev":
                    checkout = Path(__file__).resolve().parents[1]
                    settings.config_file.write_text(json.dumps({"dev": True, "development": {"source": str(checkout)}}))
                report = self.installed("status")
                self.assertEqual(report["status"], "attention")
                self.assertTrue(report["runtime"]["available"])
                self.assertEqual(report["runtime"]["mode"], mode)
                self.assertEqual(report["diagnostics"]["database"]["attempt_uuid"], attempt)
                self.assertEqual(report["diagnostics"]["database"]["phase"], "pending")
                self.assertIn("busy", [i["code"] for i in report["diagnostics"]["issues"]])
                self.assertIn("restore_pending", [a["code"] for a in report["next_actions"]])
