"""Notification occurrences persist independently of the workspace SQLite schema."""
from contextlib import closing
from dataclasses import replace
from functools import partial
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import shlex
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from artifact_legacy_fixture import previous_artifact_layout
from cli_environment import cli_environment
from richi import artifact_workspace, graph, memory, notifications
from richi.errors import ArtifactError
from richi_launcher.config import resolve_settings


class NotificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, cli_environment(self.root), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.settings = resolve_settings(db=self.root / "sample.sqlite3")
        self.parser = memory.parser()
        self.snapshot = partial(notifications.list_notifications, api=memory)
        self.read = partial(notifications.mark_read, api=memory)
        self.report_check = partial(notifications.record_punisher, api=memory)

    def legacy(self, settings=None):
        path = (settings or self.settings).database
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(memory.connect(path, create=True)) as conn:
            for name in ("schema.sql", "graph_schema.sql", "tracker_schema.sql", "board_schema.sql"):
                memory.execute_script(conn, (memory.BASE / name).read_text().replace(", 'artifact'", ""))
            memory.execute_script(conn, memory.FTS_SQL)
            conn.execute("INSERT INTO metadata VALUES ('search_backend','fts5')")
            graph.index_tracker_sources(conn)
            conn.execute("PRAGMA user_version=5")

    def cli(self, *args):
        return memory.run(self.parser.parse_args(["--db", str(self.settings.database), *args]), self.parser)

    def report(self, minute, count=1, signature="a", complete=True):
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minute)
        return {"actionable": count, "signature": signature, "coverage": {"complete": complete},
                "checked_at": stamp.isoformat()}

    def test_explicit_migration_and_resolution_without_clearing_receipt(self):
        self.legacy()
        result = self.snapshot(self.settings)
        self.assertEqual(result["storage"]["state"], "migration_required")
        self.assertFalse(result["storage"]["catalog_available"])
        self.assertIsNone(result["storage"]["has_artifacts"])
        warning, = result["active"]
        read = self.read(self.settings, warning["id"])["active"][0]
        self.assertIsNotNone(read["read_at"])
        with closing(memory.connect(self.settings.database, readonly=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertFalse(artifact_workspace.registry_path().exists())
        self.cli("migrate")
        verified = self.snapshot(self.settings)
        self.assertTrue(verified["storage"]["can_publish"])
        self.assertIs(verified["storage"]["has_artifacts"], False)
        self.assertEqual(self.cli("artifact", "list")["rows"], [])
        self.cli("project", "add", str(self.root), "--id", "sample")
        source = self.root / "report.txt"
        source.write_text("Trial report")
        receipt = self.cli("artifact", "put", str(source), "--id", "result", "--type", "report",
                           "--project", "sample", "--base", "0", "--title", "Result", "--request-id", "trial")
        self.assertEqual(receipt["version"], 1)
        self.assertIs(self.snapshot(self.settings)["storage"]["has_artifacts"], True)
        self.assertEqual(self.cli("artifact", "list")["rows"][0]["artifact_id"], "result")
        self.assertEqual(verified["active"], [])
        saved, = verified["history"]
        self.assertEqual((saved["id"], saved["read_at"]), (warning["id"], read["read_at"]))
        self.assertIsNotNone(saved["resolved_at"])

    def test_catalog_schema_six_can_list_before_publication(self):
        self.cli("init")
        with closing(memory.connect(self.settings.database)) as conn:
            previous_artifact_layout(conn, 6)
        snapshot = self.snapshot(self.settings)
        self.assertTrue(snapshot["storage"]["catalog_available"])
        self.assertFalse(snapshot["storage"]["can_publish"])
        self.assertEqual(snapshot["active"][0]["kind"], "migration_required")
        self.cli("migrate")
        self.assertEqual(self.snapshot(self.settings)["storage"]["state"], "ready")

    def test_no_database_creation_wrong_db_or_artifact_registration(self):
        missing = self.snapshot(self.settings)
        self.assertFalse(self.settings.database.exists())
        self.assertFalse(missing["receipts_available"])
        self.assertEqual(missing["storage"]["state"], "uninitialized")
        self.cli("init")
        self.report_check(self.settings, self.report(0))
        with closing(memory.connect(self.settings.database)) as conn:
            conn.execute("UPDATE metadata SET value='wrong' WHERE key='artifact_store_uuid'")
        broken = self.snapshot(self.settings)
        self.assertEqual(broken["storage"]["code"], "workspace_mismatch")
        self.assertFalse(broken["receipts_available"])
        self.assertEqual([x["source"] for x in broken["active"]], ["storage"])
        self.assertEqual(broken["history"], [])
        with self.assertRaises(ArtifactError) as caught:
            self.read(self.settings, all_active=True)
        self.assertEqual(caught.exception.code, "workspace_mismatch")
        record, = artifact_workspace.registry().values()
        with closing(memory.connect(self.settings.database)) as conn:
            conn.execute("UPDATE metadata SET value=? WHERE key='artifact_store_uuid'", (record["uuid"],))
            conn.execute("PRAGMA user_version=99")
        future = self.snapshot(self.settings)
        warning, = [item for item in future["active"] if item["source"] == "schema"]
        self.assertEqual(warning["kind"], "update_required")
        self.assertFalse(future["storage"]["can_publish"])
        self.assertEqual(shlex.split(future["storage"]["config_command"])[-2:], ["config", "show"])

    def test_observed_all_recurrence_errors_partial_and_stale_report(self):
        self.legacy()
        read = self.snapshot(self.settings, punisher_report=self.report(1))
        first = {x["source"]: x for x in read["active"]}
        self.assertEqual(read["unread_count"], 2)
        refreshed = self.report_check(self.settings, self.report(2))
        self.assertEqual({x["id"] for x in refreshed["active"]}, {x["id"] for x in first.values()})
        changed = self.report_check(self.settings, self.report(3, signature="b"))
        self.assertEqual(changed["history"][0]["id"], first["punisher"]["id"])
        observed = self.read(self.settings, notification_ids=[x["id"] for x in first.values()],
                                           expected_store_key=read["store_key"])
        self.assertEqual(observed["unread_count"], 1)
        self.assertIsNone(next(x for x in observed["active"] if x["source"] == "punisher")["read_at"])
        self.report_check(self.settings, self.report(4, count=0, complete=False))
        invalid = self.report_check(self.settings, {})
        self.assertIn("punisher", invalid["source_errors"])
        self.assertEqual(len(invalid["active"]), 2)
        self.report_check(self.settings, self.report(5, count=0))
        stale = self.report_check(self.settings, self.report(3, signature="b"))
        self.assertEqual([x["source"] for x in stale["active"]], ["schema"])
        recurrence = self.report_check(self.settings, self.report(6))
        reopened = next(x for x in recurrence["active"] if x["source"] == "punisher")
        self.assertNotEqual(reopened["id"], first["punisher"]["id"])
        self.assertIsNone(reopened["read_at"])

    def test_wrong_store_and_batch_fail_without_partial_reads(self):
        self.legacy()
        initial = self.snapshot(self.settings)
        event_id = initial["active"][0]["id"]
        for kwargs, code in (({"notification_ids": [event_id, "missing"]}, "not_found"),
                             ({"notification_id": event_id, "expected_store_key": "wrong"}, "store_changed")):
            with self.assertRaises(ArtifactError) as caught:
                self.read(self.settings, **kwargs)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.snapshot(self.settings)["unread_count"], 1)
        for settings in (replace(self.settings, data_dir=self.root / "other-data"),
                         replace(self.settings, database=self.root / "other" / self.settings.database.name)):
            if not settings.database.exists():
                self.legacy(settings)
            snapshot = self.snapshot(settings)
            self.assertNotEqual(snapshot["store_key"], initial["store_key"])
            self.assertNotEqual(snapshot["active"][0]["id"], event_id)
            self.read(settings, all_active=True)
        self.assertEqual(self.snapshot(self.settings)["unread_count"], 1)

    def test_concurrent_process_acknowledgements_both_survive(self):
        self.legacy()
        events = self.report_check(self.settings, self.report(0))["active"]
        repo = Path(memory.__file__).resolve().parents[2]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (repo / "src", repo / "launcher"))))
        command = ("from richi.notifications import mark_read; from richi_launcher.config import resolve_settings;"
                   "from richi import memory; import sys; mark_read(resolve_settings(db=sys.argv[1]), sys.argv[2], api=memory)")
        jobs = [subprocess.Popen([sys.executable, "-c", command, str(self.settings.database), x["id"]], env=env)
                for x in events]
        for process in jobs:
            self.assertEqual(process.wait(timeout=20), 0)
        self.assertEqual(self.snapshot(self.settings)["unread_count"], 0)

    def test_optional_sanitizer_reads_last_saved_measurement_only(self):
        self.legacy()
        measured = dict(checked_at="2026-01-01T00:00:00+00:00", free_bytes=12, known_bytes=200, partial=False)
        saved = dict(enabled=False, last_check=measured, alert=dict(id="alert-1", reasons=["large_leftovers"]),
                     min_free_bytes=1, leftover_bytes=100)
        provider = SimpleNamespace(status=lambda settings: saved)
        with patch.dict(sys.modules, {"richi.sanitizer": provider}):
            notice = next(x for x in self.snapshot(self.settings)["active"] if x["source"] == "sanitizer")
            self.assertEqual(notice["details"]["known_bytes"], 200)
            measured.update(partial=True, known_bytes=0)
            saved["alert"]["confirmed_leftover_bytes"] = 200
            current = next(x for x in self.snapshot(self.settings)["active"] if x["source"] == "sanitizer")
            self.assertEqual((current["details"]["known_bytes"], current["details"]["confirmed_leftover_bytes"]), (0, 200))
            with patch.dict(sys.modules, {"richi.sanitizer": None}):
                hidden = self.read(self.settings, all_active=True)
                self.assertEqual(hidden["source_status"]["sanitizer"], "absent")
                self.assertEqual(hidden["unread_count"], 0)
            shown = self.snapshot(self.settings)
            self.assertEqual(shown["unread_count"], 1)
            self.assertIsNone(next(x for x in shown["active"] if x["source"] == "sanitizer")["read_at"])
            self.read(self.settings, notice["id"])
            saved["alert"] = None
            saved["last_check"] = {}
            failed = self.snapshot(self.settings)
            self.assertIn("sanitizer", failed["source_errors"])
            self.assertEqual(next(x for x in failed["active"] if x["source"] == "sanitizer")["id"], notice["id"])
            saved["last_check"] = measured
            measured["partial"] = True
            partial = self.snapshot(self.settings)
            self.assertEqual(next(x for x in partial["active"] if x["source"] == "sanitizer")["id"], notice["id"])
            measured["partial"] = False
            closed = self.snapshot(self.settings)
            self.assertEqual(closed["history"][0]["id"], notice["id"])
        self.assertEqual(self.snapshot(self.settings)["source_status"]["sanitizer"], "unknown")

    def test_foreign_database_and_replacement_are_kept_separate(self):
        with closing(memory.connect(self.settings.database, create=True)) as conn:
            conn.execute("CREATE TABLE unrelated (id)")
            conn.execute("PRAGMA user_version=5")
        foreign = self.snapshot(self.settings)
        self.assertEqual(foreign["storage"]["state"], "unavailable")
        self.assertIsNone(foreign["storage"]["has_artifacts"])
        self.settings.database.rename(self.root / "foreign.sqlite3")
        self.legacy()
        original = self.snapshot(self.settings)
        old_id = original["active"][0]["id"]
        self.read(self.settings, old_id)
        self.settings.database.rename(self.root / "first.sqlite3")
        missing = self.snapshot(self.settings)
        self.assertEqual(missing["storage"]["state"], "unavailable")
        self.assertEqual(missing["history"], [])
        self.legacy()
        replaced = self.snapshot(self.settings)
        self.assertNotEqual(replaced["active"][0]["id"], old_id)
        self.assertEqual(replaced["unread_count"], 1)
        self.assertEqual(replaced["history"], [])

    def test_history_retention_and_incompatible_sidecar(self):
        self.legacy()
        with patch.object(notifications, "HISTORY_LIMIT", 2):
            for minute in range(5):
                snapshot = self.report_check(self.settings, self.report(minute, signature=str(minute)))
            self.assertEqual(snapshot["history_limit"], 2)
            self.assertEqual(snapshot["history_omitted"], 2)
            self.assertEqual([x["signature"] for x in snapshot["history"]], ["3", "2"])
        path, = (self.settings.data_dir / "notifications").glob("*.json")
        state = json.loads(path.read_text())
        state["active"]["schema"]["details"] = "corrupt"
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        with self.assertRaises(ArtifactError) as caught:
            self.snapshot(self.settings)
        self.assertEqual(caught.exception.code, "invalid_state")
        self.assertEqual(path.read_bytes(), before)

    def test_slow_report_cannot_overwrite_a_newer_observation(self):
        self.legacy()
        old_check = self.report(5)
        old_check["observed_at"] = self.report(1)["checked_at"]
        newer_check = self.report(4, count=0)
        newer_check["observed_at"] = self.report(2)["checked_at"]
        self.report_check(self.settings, newer_check)
        snapshot = self.report_check(self.settings, old_check)
        self.assertEqual([x["source"] for x in snapshot["active"]], ["schema"])

    def test_registered_hardlink_reuses_canonical_receipts(self):
        self.cli("init")
        original = self.report_check(self.settings, self.report(0))
        alias = self.settings.database.with_name("another-name.sqlite3")
        os.link(self.settings.database, alias)
        alias_settings = replace(self.settings, database=alias)
        # Compare the CLI selection to the canonical settings used by the running map.
        canonical = artifact_workspace.canonical_settings(alias_settings)
        self.assertEqual(self.snapshot(canonical)["store_key"], original["store_key"])
        opened = self.snapshot(alias_settings)
        self.assertEqual(opened["store_key"], original["store_key"])
        event, = opened["active"]
        self.read(alias_settings, event["id"])
        self.assertEqual(self.snapshot(canonical)["unread_count"], 0)

    def test_partial_catalog_layout_never_advertises_ready(self):
        self.cli("init")
        with closing(memory.connect(self.settings.database)) as conn:
            conn.execute("DROP TABLE artifact_files")
        snapshot = self.snapshot(self.settings)
        self.assertEqual(snapshot["storage"]["code"], "invalid_schema")
        self.assertIsNone(snapshot["storage"]["has_artifacts"])
        self.assertFalse(snapshot["storage"]["can_publish"])
        self.assertFalse(snapshot["receipts_available"])

    def test_list_command_pins_custom_database_and_artifact_directory(self):
        directory = self.root / "artifacts & data"
        db = self.root / "a file's name.sqlite3"
        with patch.dict(os.environ, {"RICHI_DATA_DIR": str(directory)}):
            self.settings = resolve_settings(db=db)
            self.cli("init")
            snapshot = self.snapshot(self.settings)
        words = shlex.split(snapshot["storage"]["list_command"])
        self.assertEqual(words[:3], ["env", "RICHI_DATA_DIR=" + str(directory), "richi"])
        args = self.parser.parse_args(words[3:])
        with patch.dict(os.environ, {"RICHI_DATA_DIR": str(directory)}):
            self.assertEqual(resolve_settings(db=args.db, workspace=args.workspace).database, db)
            self.assertEqual(memory.run(args, self.parser)["rows"], [])
