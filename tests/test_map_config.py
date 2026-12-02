"""Explicit configuration must survive both detached map and graph workers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import hashlib
import http.client
import html
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urlsplit

from richi import memory, serve

from cli_environment import SCRUBBED_AGENT_VARS, free_port, isolate_cli, stop_test_map


@unittest.skipIf(sys.platform == "win32", "Detached launcher currently uses flock")
class MapConfigTests(unittest.TestCase):
    def test_foreground_startup_and_health_do_not_require_reverse_dns(self):
        with tempfile.TemporaryDirectory(prefix="richi-map-dns-") as temporary:
            root = Path(temporary).resolve()
            isolate_cli(self, root)
            database = root / "memory.sqlite3"
            config = root / "config.json"
            config.write_text("{}", encoding="utf-8")
            with closing(memory.connect(database, create=True)) as connection, connection:
                memory.initialize(connection, database)
            port = free_port()
            connect = sqlite3.connect
            schema_connections = []

            def track_schema_connection(*args, **kwargs):
                connection = connect(*args, **kwargs)
                schema_connections.append(connection)
                self.addCleanup(connection.close)
                return connection

            def check_health(server):
                self.assertEqual(len(schema_connections), 1)
                with self.assertRaises(sqlite3.ProgrammingError):
                    schema_connections[0].execute("PRAGMA user_version")
                worker = threading.Thread(target=server.handle_request, daemon=True)
                server.timeout = 5
                worker.start()
                client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    client.request("GET", "/api/health")
                    response = client.getresponse()
                    health = json.loads(response.read())
                    self.assertEqual(response.status, 200, health)
                    self.assertTrue(serve.compatible_health(health, database, config_file=config))
                    self.assertEqual(server.server_name, "127.0.0.1")
                    self.assertEqual(server.server_port, port)
                finally:
                    client.close()
                    worker.join(timeout=5)
                self.assertFalse(worker.is_alive())

            with mock.patch("socket.getfqdn", side_effect=AssertionError("DNS must not delay startup")), \
                    mock.patch.object(serve.sqlite3, "connect", side_effect=track_schema_connection), \
                    mock.patch("richi.serve.ThreadingHTTPServer.serve_forever", autospec=True,
                               side_effect=check_health) as running, redirect_stdout(io.StringIO()):
                self.assertEqual(serve.main(["--db", str(database), "--config", str(config),
                                             "--port", str(port)]), 0)
                running.assert_called_once()

    def test_explicit_config_overrides_bad_environment_in_all_workers(self):
        with tempfile.TemporaryDirectory(prefix="richi-map-config-") as temporary:
            root = Path(temporary).resolve()
            database = root / "memory.sqlite3"
            good_config = root / "good config.json"
            good_config.write_text(json.dumps({"database": str(database), "data_dir": str(root)}))
            bad_config = root / "invalid.json"
            bad_config.write_text("this deliberately is not JSON")
            environment = {key: value for key, value in os.environ.items()
                           if not key.startswith("RICHI_") and key not in SCRUBBED_AGENT_VARS}
            # Running maps register in their installation's data directory.
            environment.update(HOME=str(root / "home"), XDG_CONFIG_HOME=str(root / "config"),
                               XDG_DATA_HOME=str(root / "data"))
            environment["RICHI_CONFIG"] = str(bad_config)
            command = [sys.executable, "-B", "-m", "richi", "--config", str(good_config)]
            initialized = subprocess.run(command + ["init"], capture_output=True, text=True,
                                         timeout=10, env=environment)
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            seeded = subprocess.run(command + ["project", "upsert", "--json", "-"],
                                    input=json.dumps({"id": "demo", "name": "Demo"}),
                                    capture_output=True, text=True, timeout=10, env=environment)
            self.assertEqual(seeded.returncode, 0, seeded.stderr)
            port = free_port()
            started = None
            try:
                launched = subprocess.run(command + ["map", "--no-open", "--port", str(port)],
                                          capture_output=True, text=True, timeout=20, env=environment)
                self.assertEqual(launched.returncode, 0, launched.stderr)
                result = json.loads(launched.stdout)
                self.assertEqual(result["status"], "started")
                started = result
                address = urlsplit(result["url"])
                connection = http.client.HTTPConnection(address.hostname, address.port, timeout=10)
                try:
                    connection.request("GET", "/api/health")
                    health_response = connection.getresponse()
                    health = json.loads(health_response.read())
                    self.assertEqual(health_response.status, 200, health)
                    self.assertEqual(health["database"], str(database))
                    identity = json.dumps([health["workspace"], str(database)], separators=(",", ":"))
                    self.assertEqual(health["punisher_store_key"], hashlib.sha256(identity.encode("ascii")).hexdigest())
                    self.assertIn("standalone_runtime", health["capabilities"])
                    connection.request("GET", "/api/graph")
                    graph_response = connection.getresponse()
                    graph = json.loads(graph_response.read())
                    self.assertEqual(graph_response.status, 200, graph)
                    self.assertEqual([node["id"] for node in graph["nodes"]], ["project:demo"])
                    def audit(query=""):
                        connection.request("GET", "/api/punisher" + query,
                                           headers={"X-Richi-Punisher-Store": health["punisher_store_key"]})
                        response = connection.getresponse()
                        data = json.loads(response.read())
                        self.assertEqual(response.status, 200, data)
                        self.assertEqual(data["database"], str(database))
                        self.assertIsNone(data["error"])
                        return data["report"]

                    self.assertIsNone(audit("?cached=1"))
                    first = audit()
                    self.assertEqual(first["actionable"], 0)
                    self.assertEqual(audit(), first)
                    self.assertNotEqual(audit("?refresh=1")["checked_at"], first["checked_at"])
                    for expected in ("absent", "ready"):
                        connection.request("GET", "/api/search-indexes")
                        response = connection.getresponse()
                        indexes = json.loads(response.read())
                        self.assertEqual(response.status, 200, indexes)
                        self.assertEqual(indexes["search"]["status"], expected)
                        self.assertEqual(indexes["semantic"]["status"], "absent")
                        if expected == "absent":
                            subprocess.run(command + ["search-index", "build"], env=environment,
                                           capture_output=True, timeout=15, check=True)
                    connection.request("GET", "/guides/search-indexes")
                    response = connection.getresponse()
                    guide = html.unescape(response.read().decode())
                    self.assertEqual(response.status, 200)
                    prefix = shlex.join(["richi", *health["store_arguments"]])
                    self.assertIn(prefix + " semantic-index build --endpoint", guide)
                    self.assertIn(prefix + " search-index status", guide)
                finally:
                    connection.close()
                self.assertEqual(bad_config.read_text(), "this deliberately is not JSON")
            finally:
                if started is not None:
                    stop_test_map(started, database)


class PunisherCacheTests(unittest.TestCase):
    def setUp(self):
        self.handler = serve.handler_for("/synthetic-punisher-cache.sqlite3", store=[], runtime=mock.Mock())

    def request(self, query="", headers=None, expected_status=200):
        page = object.__new__(self.handler)
        page.headers = headers or {}
        page.send_data = lambda status, data: (status, data)
        status, data = page.punisher_report(query)
        self.assertEqual(status, expected_status, data)
        return data

    def test_tab_from_previous_store_cannot_start_or_read_a_scan(self):
        previous_handler = serve.handler_for("/synthetic-previous.sqlite3", store=[], runtime=mock.Mock())
        page = object.__new__(previous_handler)
        page.allowed_origin = lambda: True
        page.path = "/api/health"
        page.send_data = lambda status, data: data
        previous_key = page.get()["punisher_store_key"]
        with mock.patch.object(serve, "_run_report") as worker:
            for query in ("", "refresh=1", "cached=1"):
                with self.subTest(query=query):
                    data = self.request(query, {"X-Richi-Punisher-Store": previous_key}, expected_status=409)
                    self.assertEqual(data["code"], "store_changed")
                    self.assertNotIn("report", data)
            worker.assert_not_called()

    def test_waiting_refresh_shares_failed_attempt_and_later_manual_retry_recovers(self):
        started, queued = threading.Event(), threading.Event()
        now = 10

        def clock():
            value = now
            if started.is_set():
                queued.set()  # The second request has taken its arrival timestamp.
            return value

        def fail(*args):
            nonlocal now
            started.set()
            self.assertTrue(queued.wait(5))
            now = 20
            return 503, {"error": "Punisher timed out", "code": "timeout"}

        with mock.patch.object(serve, "time", time=clock), \
                mock.patch.object(serve, "_run_report", side_effect=fail) as worker, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.request)
            self.assertTrue(started.wait(5))
            waiting = pool.submit(self.request, "refresh=1")
            failure = first.result(timeout=5)
            self.assertEqual(waiting.result(timeout=5), failure)
            self.assertIsNone(failure["report"])
            self.assertEqual(failure["error"], "Punisher timed out")
            self.assertEqual(failure["check_after_seconds"], serve.PUNISHER_RETRY_INTERVAL)
            now = 21
            self.assertEqual(self.request()["error"], failure["error"])
            self.assertEqual(self.request("cached=1")["error"], failure["error"])
            worker.assert_called_once()

            worker.side_effect = None
            worker.return_value = (200, {"checked_at": "new"})
            recovered = self.request("refresh=1")
            self.assertEqual(recovered["report"], {"checked_at": "new"})
            self.assertIsNone(recovered["error"])
            self.assertEqual(recovered["check_after_seconds"], serve.PUNISHER_INTERVAL)
            self.assertEqual(worker.call_count, 2)

    def test_schedule_changes_use_the_last_scan_and_manual_checks_restart_the_interval(self):
        now = 100
        daily = {"X-Richi-Punisher-Interval": "86400"}
        weekly = 7 * 86400
        with mock.patch.object(serve, "time", time=lambda: now, monotonic=lambda: 100), \
                mock.patch.object(serve, "_run_report", return_value=(200, {"checked_at": "new"})) as worker:
            self.assertEqual(self.request()["check_after_seconds"], weekly)
            now += 86400 - 1
            self.assertEqual(self.request(headers=daily)["check_after_seconds"], 1)
            now += 1
            self.assertEqual(self.request("cached=1", daily)["check_after_seconds"], 0)
            self.assertEqual(self.request()["check_after_seconds"], weekly - 86400)
            worker.assert_called_once()
            self.assertEqual(self.request(headers=daily)["check_after_seconds"], 86400)
            now += 1
            self.assertEqual(self.request("refresh=1", daily)["check_after_seconds"], 86400)
            self.assertEqual(self.request()["check_after_seconds"], weekly)
            self.assertEqual(worker.call_count, 3)

    def test_interval_boundaries_and_shared_retry_after_failure(self):
        with mock.patch.object(serve, "time", time=lambda: 100), \
                mock.patch.object(serve, "_run_report", return_value=(503, {"error": "failed"})) as worker:
            for value in ("0", "59", "-1", "1.5", "nan", "31536001", "9" * 100):
                with self.subTest(value=value):
                    self.request(headers={"X-Richi-Punisher-Interval": value}, expected_status=400)
            worker.assert_not_called()
            for value in ("60", "31536000"):
                result = self.request(headers={"X-Richi-Punisher-Interval": value})
                self.assertEqual(result["check_after_seconds"], serve.PUNISHER_RETRY_INTERVAL)
            worker.assert_called_once()

    def test_failed_automatic_refresh_keeps_report_until_next_eligible_attempt(self):
        now = 100
        previous, current = {"checked_at": "previous"}, {"checked_at": "current"}
        outcomes = [(200, previous), (503, {"error": "Punisher unavailable"}), (200, current)]
        with mock.patch.object(serve, "time", time=lambda: now), \
                mock.patch.object(serve, "_run_report", side_effect=outcomes) as worker:
            self.assertIsNone(self.request("cached=1")["report"])
            self.assertEqual(self.request()["report"], previous)
            now += serve.PUNISHER_INTERVAL
            failed = self.request()
            self.assertEqual((failed["report"], failed["error"]), (previous, "Punisher unavailable"))
            now += serve.PUNISHER_RETRY_INTERVAL - 1
            self.assertEqual(self.request()["check_after_seconds"], 1)
            now += 1
            cached = self.request("cached=1")
            self.assertEqual((cached["report"], cached["error"], cached["check_after_seconds"]),
                             (previous, failed["error"], 0))
            self.assertEqual(worker.call_count, 2)
            recovered = self.request()
            self.assertEqual((recovered["report"], recovered["error"]), (current, None))
            self.assertEqual(worker.call_count, 3)


if __name__ == "__main__":
    unittest.main()
