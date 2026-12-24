"""Exercise real launcher processes with disposable databases and local ports."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
from socketserver import BaseRequestHandler, TCPServer
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError

from richi_launcher import maps
from richi_launcher.runtime import bootstrap_command
from richi.launch_map import read_health

from cli_environment import cli_environment, free_port, stop_test_map



class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="map-launcher-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name).resolve() / "memory.sqlite3"
        self.config = self.db.parent / "config.json"
        self.config.write_text(json.dumps({"database": str(self.db), "dev": False}))
        subprocess.run(bootstrap_command(["--config", str(self.config), "init"]),
                       capture_output=True, check=True, env=cli_environment(self.db.parent))
        self.port = free_port()

    def launch(self, db=None):
        result = subprocess.run(bootstrap_command(["--config", str(self.config), "--db", str(db or self.db),
                                                  "map", "--port", str(self.port), "--no-open"]),
                                capture_output=True, text=True, timeout=20, env=cli_environment(self.db.parent))
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)
        if record["status"] == "started":
            self.addCleanup(stop_test_map, record, db or self.db)
        return record

    def test_concurrent_clicks_start_once_then_reuse(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = list(executor.map(lambda _: self.launch(), [1, 2]))
        self.assertEqual({first["status"], second["status"]}, {"started", "existing"})
        self.assertEqual(first["url"], second["url"])
        third = self.launch()
        self.assertEqual(third["status"], "existing")
        self.assertEqual(third["url"], first["url"])
        self.assertEqual([record["status"] for record in (first, second, third) if "pid" in record], ["started"])

    def test_busy_port_uses_another_without_touching_owner(self):
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", self.port))
            occupied.listen()
            result = self.launch()
            self.assertEqual(result["status"], "started")
            self.assertNotEqual(result["url"], "http://127.0.0.1:%d/" % self.port)
            self.assertEqual(occupied.getsockname()[1], self.port)

    def test_non_http_listener_is_kept_and_map_uses_another_port(self):
        banner = b"SSH-2.0-synthetic-test\r\n"

        class BannerHandler(BaseRequestHandler):
            def handle(self):
                self.request.settimeout(2)
                self.request.recv(4096)
                self.request.sendall(banner)

        foreign = TCPServer(("127.0.0.1", self.port), BannerHandler)
        worker = threading.Thread(target=foreign.serve_forever, daemon=True)
        worker.start()
        def stop_foreign():
            foreign.shutdown()
            foreign.server_close()
            worker.join(timeout=3)
        self.addCleanup(stop_foreign)
        self.assertIsNone(read_health(self.port))
        result = self.launch()
        self.assertEqual(result["status"], "started")
        self.assertNotEqual(result["url"], "http://127.0.0.1:%d/" % self.port)
        # Skipping an unknown protocol must leave the original service alive.
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as client:
            client.sendall(b"synthetic probe\n")
            self.assertEqual(client.recv(4096), banner)

    def test_missing_database_does_not_create_one(self):
        missing = self.db.parent / "missing.sqlite3"
        result = subprocess.run(bootstrap_command(["--config", str(self.config), "--db", str(missing), "map", "--no-open"]),
                                 capture_output=True, timeout=10, env=cli_environment(self.db.parent))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())

    def assert_old_server_kept(self, **health_fields):
        health = {"application": "project-memory-map", "database": str(self.db), **health_fields}

        class OldHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                data = json.dumps(health).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        old_server = ThreadingHTTPServer(("127.0.0.1", self.port), OldHandler)
        worker = threading.Thread(target=old_server.serve_forever, daemon=True)
        worker.start()
        def stop_old():
            old_server.shutdown()
            old_server.server_close()
            worker.join(timeout=3)
        self.addCleanup(stop_old)
        result = self.launch()
        self.assertEqual(result["status"], "started")
        self.assertNotEqual(result["url"], "http://127.0.0.1:%d/" % self.port)
        self.assertTrue(worker.is_alive())
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request("GET", "/api/health")
            self.assertEqual(json.loads(connection.getresponse().read()), health)
        finally:
            connection.close()

    def test_old_server_is_kept_and_new_capability_starts_on_next_port(self):
        self.assert_old_server_kept()

    def test_api4_flat_runtime_is_not_reused_even_for_the_same_database(self):
        self.assert_old_server_kept(api_version=4,
                                   capabilities=["git_source_viewer", "legacy_git_source_viewer"])


class ReadHealthTests(unittest.TestCase):
    def test_error_response_from_another_service_is_closed(self):
        # Another HTTP service on the port answers with an error page; its
        # response must be closed explicitly, not left to a finalizer. The
        # runtime and the launcher each have their own reader.
        for reader in (read_health, maps.read_health):
            body = io.BytesIO(b"not found")
            opener = mock.Mock()
            opener.open.side_effect = HTTPError("http://127.0.0.1:9/api/health", 404, "Not Found", {}, body)
            with self.subTest(reader=reader.__module__), \
                    mock.patch("urllib.request.build_opener", return_value=opener):
                self.assertIsNone(reader(9))
                self.assertTrue(body.closed)

    def test_probe_health_retries_with_longer_timeout_when_port_is_busy(self):
        from richi import launch_map
        calls = []

        def slow_reader(port, timeout=0.5):
            calls.append((port, timeout))
            return {"application": "project-memory-map"} if timeout > 1.0 else None

        with mock.patch.object(launch_map, "read_health", side_effect=slow_reader), \
                mock.patch.object(launch_map, "available", return_value=False):
            self.assertEqual(launch_map._probe_health(8765), {"application": "project-memory-map"})
        self.assertEqual(calls, [(8765, 0.5), (8765, 2.5)])
        # Free ports never trigger the longer timeout retry.
        calls.clear()
        with mock.patch.object(launch_map, "read_health", side_effect=slow_reader), \
                mock.patch.object(launch_map, "available", return_value=True):
            self.assertIsNone(launch_map._probe_health(8765))
        self.assertEqual(calls, [(8765, 0.5)])


if __name__ == "__main__":
    unittest.main()
