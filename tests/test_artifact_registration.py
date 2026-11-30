"""Regression tests for the lifecycle of the independent workspace registration."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from cli_environment import cli_environment, free_port, stop_test_map
from richi import artifact_backup, artifact_workspace as workspace, memory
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

    def installed(self, *args):
        result = subprocess.run([sys.executable, "-I", "-m", "richi", "--db", str(self.db), *map(str, args)],
                                cwd=self.root, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def legacy_store(self, path):
        with closing(memory.connect(path, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
            memory.execute_script(conn, (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", ""))
            conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
            conn.execute("PRAGMA user_version=3")

    def test_live_legacy_map_guards_first_migration(self):
        self.legacy_store(self.db)
        self.assertFalse(workspace.registry_path().exists())
        started = self.installed("map", "--port", free_port(), "--no-open")
        try:
            with self.assertRaises(workspace.ArtifactError) as caught:
                self.run_cli("migrate")
            self.assertEqual(caught.exception.code, "busy")
            self.assertFalse(workspace.registry_path().exists())
            with closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
        finally:
            stop_test_map(started, str(self.db))
        self.assertEqual(self.run_cli("migrate")["status"], "migrated")

    def test_foreign_database_rejected_before_reserving_path(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE example(id INTEGER)")
        with self.assertRaisesRegex(memory.MemoryError, "nonempty database"):
            self.run_cli("init")
        self.assertEqual(workspace.registry(), {})
        self.db.rename(self.root / "original.sqlite3")
        self.assertEqual(self.run_cli("init")["status"], "created")
        self.assertEqual(len(workspace.registry()), 1)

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
        self.run_cli("init")
        bundle = self.root / "bundle"
        self.run_cli("artifact", "backup", "--output", bundle)
        with closing(memory.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        self.db.rename(self.root / "original.sqlite3")
        for suffix in ("-shm", "-wal", "-journal"):
            sidecar = Path(str(self.db) + suffix)
            if sidecar.exists():
                sidecar.rename(self.root / ("original.sqlite3" + suffix))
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
