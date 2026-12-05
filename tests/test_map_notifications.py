"""Workspace notifications through the HTTP handler of a plain, non-editing map."""

from contextlib import closing
from http.client import parse_headers
import io
import json
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cli_environment import isolate_cli
from richi import graph, map_access, memory, punisher, serve
from richi_launcher.config import resolve_settings


class MapNotificationTests(unittest.TestCase):
    port = 24740
    host = "127.0.0.1:24740"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        isolate_cli(self, self.root)
        self.settings = resolve_settings(db=self.root / "trial store.sqlite3")
        self.db = self.settings.database
        # The shipped tracker/board layout predates the artifact catalog.
        with closing(memory.connect(self.db, create=True)) as conn:
            for filename in ("schema.sql", "graph_schema.sql", "tracker_schema.sql", "board_schema.sql"):
                sql = (memory.BASE / filename).read_text()
                if filename == "graph_schema.sql":
                    sql = sql.replace(", 'artifact'", "")
                memory.execute_script(conn, sql)
            graph.index_tracker_sources(conn)
            conn.execute("INSERT INTO metadata VALUES ('search_backend', 'scan')")
            conn.execute("PRAGMA user_version=5")
        self.handler = self.new_handler()

    def new_handler(self):
        return serve.handler_for(self.db, config_file=self.settings.config_file, workspace=self.settings.workspace,
                                 store=["--workspace", "default", "--db", str(self.db)], settings=self.settings)

    def cli(self, *args):
        parser = memory.parser()
        return memory.run(parser.parse_args(["--db", str(self.db), *args]), parser)

    def request(self, method="GET", path="/api/notifications", *, body=None, headers=None, handler=None):
        # Feed the exact HTTP request through the real request parser and response writer, without a socket.
        raw = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
        fields = {"Host": self.host}
        if method == "POST":
            fields.update({"Origin": "http://" + self.host, "Sec-Fetch-Site": "same-origin",
                           "Content-Type": "application/json", "Content-Length": str(len(raw))})
        fields.update(headers or {})
        request = method + " " + path + " HTTP/1.1\r\n" + "".join(
            key + ": " + value + "\r\n" for key, value in fields.items() if value is not None)
        page = object.__new__(handler or self.handler)
        page.server = SimpleNamespace(server_address=("127.0.0.1", self.port))
        page.rfile = io.BytesIO(request.encode("iso-8859-1") + b"\r\n" + raw)
        page.wfile = io.BytesIO()
        page.handle_one_request()
        response = io.BytesIO(page.wfile.getvalue())
        status = int(response.readline().split()[1])
        fields = parse_headers(response)
        payload = response.read()
        if fields.get_content_type() == "application/json" and payload:
            payload = json.loads(payload)
        return status, fields, payload

    def snapshot(self):
        status, _, snapshot = self.request()
        self.assertEqual(status, 200, snapshot)
        return snapshot

    def read(self, snapshot, ids, *, headers=None, handler=None):
        fields = {serve.NOTIFICATION_TOKEN_HEADER: snapshot["read_token"]}
        fields.update(headers or {})
        return self.request("POST", "/api/notifications/read", headers=fields, handler=handler,
                            body={"store_key": snapshot["store_key"], "ids": ids})

    def test_map_and_cli_share_receipts_without_an_edit_ticket(self):
        with patch.object(serve, "_run_report") as worker:
            before = self.snapshot()
            worker.assert_not_called()
        migration, = before["active"]
        self.assertEqual((migration["action"], before["storage"]["schema_version"]), ("migration", 5))
        self.assertFalse(before["storage"]["can_publish"])
        commands = [shlex.split(line) for line in migration["details"]["commands"]]
        scope = ["env", "RICHI_DATA_DIR=" + str(self.settings.data_dir), "richi",
                 "--workspace", "default", "--db", str(self.db)]
        self.assertEqual(commands, [scope + args for args in (
            ["map", "stop", "--port", str(self.port)], ["migrate"], ["map", "--port", str(self.port), "--no-open"])])
        self.assertEqual(before["source_status"]["punisher"], "unknown")

        # A check finishes after the user opened the panel. Its new receipt was never on that page.
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {"id": "fact:demo", "kind": "fact", "title": "Trial",
                                    "summary": "Trial result", "knowledge_state": "confirmed",
                                    "sources": [{"reference": "trial.md"}], "expected_updated_at": None})
            report = punisher.map_report(conn, memory)
        self.assertGreater(report["actionable"], 0)
        with patch.object(serve, "_run_report", return_value=(200, report)) as worker:
            self.assertEqual(self.request(path="/api/punisher?refresh=1")[2]["report"], report)
            status, _, after = self.read(before, [migration["id"]])
            self.assertEqual(status, 200, after)
            self.assertEqual(worker.call_count, 1)
        self.assertEqual(after["unread_count"], 1)
        fresh, = [item for item in after["active"] if item["source"] == "punisher"]
        self.assertIsNone(fresh["read_at"])
        terminal = self.cli("notifications", "list")
        self.assertEqual(terminal["store_key"], after["store_key"])
        self.assertEqual({i["id"]: i["read_at"] for i in terminal["active"]},
                         {i["id"]: i["read_at"] for i in after["active"]})
        self.assertNotIn("read_token", terminal)
        self.cli("notifications", "read", fresh["id"])
        self.assertEqual(self.snapshot()["unread_count"], 0)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_migration_result_reaches_next_map_and_clears_the_badge(self):
        before = self.snapshot()
        migration, = before["active"]
        self.assertEqual(self.cli("migrate")["status"], "migrated")
        self.handler = self.new_handler()
        after = self.snapshot()
        self.assertEqual(after["storage"]["state"], "ready")
        self.assertTrue(after["storage"]["can_publish"])
        self.assertEqual((after["active"], after["unread_count"]), ([], 0))
        resolved, = after["history"]
        self.assertEqual(resolved["id"], migration["id"])
        self.assertIsNotNone(resolved["resolved_at"])
        self.assertNotEqual(before["read_token"], after["read_token"])

    def use_schema_seven_draft(self):
        from artifact_legacy_fixture import previous_artifact_layout

        self.cli("migrate")
        fixture = Path(__file__).parent / "fixtures" / "artifact_task_schema_7_draft.sql"
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 7)
            conn.execute("DROP VIEW artifact_projected_links")
            conn.execute("DROP VIEW artifact_active_tasks")
            conn.execute("DROP TABLE artifact_task_events")
            memory.execute_script(conn, fixture.read_text(encoding="utf-8"))

    def test_early_schema_seven_can_publish_before_task_link_migration(self):
        self.use_schema_seven_draft()
        before = self.snapshot()
        storage = before["storage"]
        self.assertEqual((storage["state"], storage["schema_version"], storage["migration_scope"]),
                         ("migration_required", 7, "task_corrections"))
        self.assertTrue(storage["catalog_available"])
        self.assertTrue(storage["can_publish"])
        warning, = before["active"]
        self.assertEqual(warning["action"], "migration")
        self.assertEqual(shlex.split(warning["details"]["commands"][1])[-1], "migrate")
        self.assertIn("связи файлов с задачами", warning["message"])
        self.assertEqual(self.cli("artifact", "list")["rows"], [])
        self.cli("project", "add", str(self.root), "--id", "sample")
        source = self.root / "report.txt"
        source.write_text("Trial report")
        self.cli("artifact", "put", str(source), "--id", "result", "--type", "report",
                 "--project", "sample", "--base", "0", "--title", "Trial", "--request-id", "trial")
        self.assertTrue(self.snapshot()["storage"]["has_artifacts"])

        result = self.cli("migrate")
        self.assertEqual((result["status"], result["from_version"], result["schema_version"]), ("migrated", 7, memory.SCHEMA))
        after = self.snapshot()
        self.assertEqual(after["active"], [])
        self.assertEqual(after["history"][0]["id"], warning["id"])
        self.assertNotIn("migration_scope", after["storage"])
        self.assertTrue(after["storage"]["can_publish"])
        self.assertEqual(self.cli("artifact", "list")["rows"][0]["artifact_id"], "result")

    def test_final_schema_seven_can_publish_before_scenario_migration(self):
        from artifact_legacy_fixture import previous_artifact_layout

        self.cli("migrate")
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 7)
        before = self.snapshot()
        storage = before["storage"]
        self.assertEqual((storage["state"], storage["schema_version"]), ("migration_required", 7))
        self.assertNotIn("migration_scope", storage)
        self.assertTrue(storage["catalog_available"])
        self.assertTrue(storage["can_publish"])
        warning, = before["active"]
        self.assertEqual(warning["action"], "migration")
        self.assertIn("сценариями", warning["message"])
        result = self.cli("migrate")
        self.assertEqual((result["status"], result["from_version"], result["schema_version"]), ("migrated", 7, memory.SCHEMA))
        self.assertEqual(self.snapshot()["active"], [])

    def test_schema_eight_probe_and_backup_validate_the_same_columns_with_trust_disabled(self):
        from richi import artifact_backup, artifact_workspace
        from richi.errors import ArtifactError

        self.cli("migrate")
        with closing(memory.connect(self.db)) as conn:
            store = artifact_workspace.metadata(conn, "artifact_store_uuid")
            original = graph.require_artifact_views

            def check_trust(connection, api):
                self.assertEqual(connection.execute("PRAGMA trusted_schema").fetchone()[0], 0)
                return original(connection, api)

            with patch.object(graph, "require_artifact_views", side_effect=check_trust) as check_views:
                conn.execute("PRAGMA trusted_schema=ON")
                artifact_backup.validate_db(conn, store, memory)
                self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 1)
                self.assertTrue(self.snapshot()["storage"]["can_publish"])
                self.assertGreaterEqual(check_views.call_count, 2)
                conn.execute("ALTER TABLE scenario_runs RENAME COLUMN origin_unowned TO missing_origin")
                with self.assertRaises(ArtifactError):
                    artifact_backup.validate_db(conn, store, memory)
                self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 1)
        self.assertEqual(self.snapshot()["storage"]["code"], "invalid_schema")

    def test_tracker_refuses_a_direct_write_before_opening_the_store(self):
        from richi import project_page

        with patch.object(memory, "connect_workspace") as connect:
            response = project_page.handle_tracker_http(self.db, [], "default", self.settings,
                                                        body={"action": "add"}, require_edit_key=lambda: False)
        self.assertIsNone(response)
        connect.assert_not_called()

    def test_incomplete_early_schema_seven_reports_a_storage_error(self):
        self.use_schema_seven_draft()
        with closing(memory.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER artifact_task_events_update")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["storage"]["code"], "invalid_schema")
        self.assertFalse(snapshot["storage"]["can_publish"])
        self.assertFalse(snapshot["receipts_available"])

    def test_unreadable_sanitizer_state_preserves_other_sources_and_read_receipts(self):
        from richi import sanitizer

        before = self.snapshot()
        warning, = before["active"]
        path = sanitizer._path(self.settings)
        for malformed in ([], {"growth_history": None}):
            with self.subTest(state=malformed):
                path.write_text(json.dumps(malformed))
                snapshot = self.snapshot()
                self.assertEqual(snapshot["source_status"]["sanitizer"], "error")
                self.assertIn("sanitizer", snapshot["source_errors"])
                self.assertTrue(snapshot["receipts_available"])
                self.assertEqual(snapshot["active"][0]["id"], warning["id"])
                status, _, receipt = self.read(snapshot, [warning["id"]])
                self.assertEqual((status, receipt["unread_count"]), (200, 0))
                self.assertEqual(json.loads(path.read_text()), malformed)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to exercise the notification panel")
    def test_panel_shows_copyable_migration_steps_and_saved_growth_measurements(self):
        older = self.snapshot()
        self.use_schema_seven_draft()
        early_seven = self.snapshot()
        runner = Path(__file__).with_name("notification_panel_ui.cjs")
        result = subprocess.run([shutil.which("node"), str(runner), str(serve.BASE / "notification-panel.js")],
                                input=json.dumps([older, early_seven]), text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cached_punisher_clears_notification_error_after_sidecar_recovers(self):
        with closing(memory.connect(self.db, readonly=True)) as conn, memory.transaction(conn, write=False):
            report = punisher.workspace_map_report(conn, memory)
        directory = self.settings.data_dir / "notifications"
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.write_text("Simulate an unavailable notifications directory")
        with patch.object(serve, "_run_report", return_value=(200, report)) as worker:
            failed = self.request(path="/api/punisher?refresh=1")[2]
            self.assertIn("notification_error", failed)
            self.assertEqual(self.request(path="/api/punisher?cached=1")[2]["notification_error"],
                             failed["notification_error"])
            directory.unlink()
            self.assertEqual(self.snapshot()["source_status"]["punisher"], "ok")
            recovered = self.request(path="/api/punisher?cached=1")[2]
            self.assertNotIn("notification_error", recovered)
            self.assertEqual(recovered["report"], report)
            worker.assert_called_once()

    def test_loopback_origin_token_and_store_scope(self):
        snapshot = self.snapshot()
        ids = [snapshot["active"][0]["id"]]
        for headers in ({"Host": "invalid.test"}, {"Origin": None}, {"Origin": "http://invalid.test"},
                        {"Origin": "http://localhost:24740"}, {"Sec-Fetch-Site": "same-site"},
                        {"Sec-Fetch-Site": "cross-site"}, {serve.NOTIFICATION_TOKEN_HEADER: None},
                        {serve.NOTIFICATION_TOKEN_HEADER: "invalid"}, {serve.NOTIFICATION_TOKEN_HEADER: "é"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.read(snapshot, ids, headers=headers)[0], 403)
        self.assertEqual(self.request(headers={"Host": "invalid.test"})[0], 403)
        self.assertEqual(self.request(headers={"Origin": "http://invalid.test"})[0], 403)
        for endpoint in ("/api/tracker", "/api/rules", "/api/writing-skill"):
            status, _, problem = self.request("POST", endpoint, body={}, headers={
                serve.NOTIFICATION_TOKEN_HEADER: snapshot["read_token"], map_access.HEADER: snapshot["read_token"]})
            self.assertEqual((status, problem["code"]), (403, "not_editing"))
        status, _, problem = self.read(dict(snapshot, store_key="0" * 64), ids)
        self.assertEqual((status, problem["code"]), (409, "store_changed"))
        status, _, problem = self.read(snapshot, ids, handler=self.new_handler())
        self.assertEqual((status, problem["code"]), (403, "notification_token_invalid"))
        self.assertEqual(self.snapshot()["unread_count"], 1)

    def test_inputs_and_unknown_receipts_leave_read_state_unchanged(self):
        snapshot = self.snapshot()
        ids = [snapshot["active"][0]["id"]]
        key = snapshot["store_key"]
        auth = {serve.NOTIFICATION_TOKEN_HEADER: snapshot["read_token"]}
        for body in (b"null", b"{bad", {"store_key": key}, {"ids": ids, "store_key": key, "all": True},
                     {"ids": ids, "store_key": False}, {"ids": ids, "store_key": "wrong"},
                     *({"ids": bad, "store_key": key} for bad in (True, [], [True], [{}], ["other"], ids * 2, ids * 101))):
            with self.subTest(body=body):
                status, _, problem = self.request("POST", "/api/notifications/read", headers=auth, body=body)
                self.assertEqual((status, problem["code"]), (400, "invalid_request"))
        self.assertEqual(self.read(snapshot, ids, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.read(snapshot, ids, headers={"Content-Length": "999999"})[0], 413)
        self.assertEqual(self.request(path="/api/notifications?workspace=other")[0], 400)
        self.assertEqual(self.request("POST", "/api/notifications/read?workspace=other", headers=auth, body={})[0], 405)
        status, _, problem = self.read(snapshot, ids + ["0" * 32])
        self.assertEqual((status, problem["code"]), (404, "not_found"))
        self.assertEqual(self.snapshot()["unread_count"], 1)

    def test_replaced_database_invalidates_open_map(self):
        snapshot = self.snapshot()
        self.db.rename(self.root / "previous.sqlite3")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE TABLE replacement (id INTEGER)")
        status, _, problem = self.read(snapshot, [snapshot["active"][0]["id"]])
        self.assertEqual((status, problem["code"]), (409, "store_changed"))
        status, _, problem = self.request()
        self.assertEqual((status, problem["code"]), (409, "store_changed"))

    def test_static_files_are_packaged_same_origin_assets(self):
        for path, mime in serve.NOTIFICATION_ASSETS.items():
            with self.subTest(path=path):
                status, headers, body = self.request(path=path)
                self.assertEqual((status, headers["Content-Type"]), (200, mime))
                self.assertTrue(body)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(self.request("HEAD", path)[2], b"")
        self.assertEqual(self.request(path="/notification-unknown.webp")[0], 404)
        self.assertEqual(self.request(path="/notification-panel.js/../serve.py")[0], 404)
        self.assertEqual(self.request("HEAD")[2], b"")
        self.assertEqual(self.request()[1]["Cache-Control"], "no-store")
