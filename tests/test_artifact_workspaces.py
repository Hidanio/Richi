"""Exercise the installed launcher across real chat bindings, a worktree and the HTTP map."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from unittest.mock import patch

from cli_environment import cli_environment, free_port, stop_test_map
import test_artifact_storage


class InstalledArtifactTests(unittest.TestCase):
    def test_restore_separates_stale_corrections_from_saved_receipts(self):
        store = test_artifact_storage.ArtifactTests()
        self.addCleanup(store.doCleanups)
        store.setUp()
        version = store.publish()["version_uri"]
        scope = ("--project", "search", "--task", "task:compare", "--role", "used")
        store.art("link", version, *scope)

        def artifact(*args, ok=True):
            cmd = [sys.executable, "-I", "-m", "richi", "--db", str(store.db), "artifact", *map(str, args)]
            proc = subprocess.run(cmd, capture_output=True, cwd=store.root, timeout=30, text=True)
            self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr + proc.stdout)
            return json.loads(proc.stdout if ok else proc.stderr)

        def history():
            return artifact("show", version, "--project", "search", "--section", "task-history")

        def correction(action, observed, reason):
            return (action, version, *scope, "--expected-generation", observed["generation"],
                    "--expected-revision", observed["task-history"][-1]["revision"], "--reason", reason)

        active = history()
        initial = store.root / "initial"
        artifact("backup", "--output", initial)
        revoke_a = correction("unlink", active, "Wrong input")
        receipt_a = artifact(*revoke_a)
        revoked_a = history()
        saved = store.root / "revoked"
        artifact("backup", "--output", saved)
        pending_a = correction("reinstate", revoked_a, "Verified source")

        store.lose_db()
        self.assertEqual(artifact("restore", initial)["status"], "restored")
        restored = history()
        self.assertNotEqual(restored["generation"], active["generation"])
        artifact(*correction("unlink", restored, "Wrong input"))
        revoked_b = history()
        # A retry cannot claim B's matching receipt, and A's delayed first delivery cannot undo B.
        self.assertEqual(artifact(*revoke_a, ok=False)["code"], "revision_conflict")
        self.assertEqual(artifact(*pending_a, ok=False)["code"], "revision_conflict")
        self.assertEqual(history(), revoked_b)
        self.assertEqual(artifact(*correction("reinstate", revoked_b, "Verified source"))["revision"], 2)

        store.lose_db()
        self.assertEqual(artifact("restore", saved)["status"], "restored")
        recovered = history()
        self.assertNotEqual(recovered["generation"], revoked_a["generation"])
        self.assertEqual(recovered["task-history"], revoked_a["task-history"])
        self.assertEqual(artifact(*revoke_a), receipt_a)
        self.assertEqual(history(), recovered)

    def test_restore_after_relocating_the_saved_registration(self):
        from richi import artifact_workspace, memory
        from richi_launcher.config import resolve_settings

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            parser = memory.parser()
            for selector in ("config", "database", "named"):
                bundle = root / ("bundle-" + selector)
                with self.subTest(selector=selector):
                    for stage in ("old", "new"):
                        profile = root / selector / stage
                        profile.mkdir(parents=True)
                        with patch.dict(os.environ, cli_environment(profile), clear=True):
                            if selector == "named":
                                created = json.loads(subprocess.check_output(
                                    [sys.executable, "-I", "-m", "richi", "workspace", "create", "trial"],
                                    cwd=profile, text=True,
                                ))
                                config = Path(created["config_file"])
                                opts = ["-w", "trial"]
                                if stage == "old":
                                    saved_config = config.read_bytes()
                                else:
                                    config.write_bytes(saved_config)
                                database = config.parent / "memory.sqlite3"
                            else:
                                config = profile / "config.json"
                                opts = ["--config", str(config)]
                                config.write_text(json.dumps({"database": "configured.sqlite3", "data_dir": "data"}))
                                config.chmod(0o600)
                                database = config.parent / "configured.sqlite3"
                            if selector == "database":
                                database = profile / "direct.sqlite3"
                                opts.extend(["--db", str(database)])
                            settings = resolve_settings(workspace="trial") if selector == "named" else resolve_settings(
                                config_file=str(config), db=str(database))
                            key = "database:" + str(database) if selector == "database" else "config:" + str(config)

                            def cli(*args):
                                return memory.run(parser.parse_args([*opts, *map(str, args)]), parser)

                            if stage == "old":
                                cli("init")
                                cli("project", "add", profile, "--id", "trial")
                                metrics = profile / "metrics.json"
                                metrics.write_text('{"ms":8}')
                                publication = cli("artifact", "put", metrics, "--id", "trial", "--base", "0",
                                                  "--title", "Trial", "--type", "benchmark", "--project", "trial",
                                                  "--request-id", "one")
                                uri = publication["files"][0]["uri"]
                                cli("artifact", "backup", "--output", bundle)
                                saved = json.loads(artifact_workspace.registry_path().read_text())
                                old_key = key
                            else:
                                record = saved.pop(old_key)
                                record.update(database=str(settings.database), data_dir=str(settings.data_dir))
                                saved[key] = record
                                artifact_workspace.registry_path().parent.mkdir(parents=True, exist_ok=True)
                                artifact_workspace.persist(saved)
                                self.assertEqual(cli("artifact", "restore", bundle)["status"], "restored")
                                self.assertEqual(cli("artifact", "cat", uri)["text"], '{"ms":8}')

    def test_two_chats_keep_the_original_version_and_map_graph(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            env = cli_environment(root)

            def command(*args, chat=None, data=None, ok=True):
                child = dict(env)
                if chat:
                    child["CODEX_THREAD_ID"] = chat
                cmd = [sys.executable, "-I", "-m", "richi", *map(str, args)]
                proc = subprocess.run(cmd, input=data, capture_output=True, env=child, cwd=root, timeout=30)
                if ok is not None:
                    self.assertEqual(proc.returncode == 0, ok, proc.stderr.decode() + proc.stdout.decode())
                return json.loads(proc.stdout if proc.returncode == 0 else proc.stderr)

            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "-c",
                        "user.name=Fixture",
                        "-c",
                        "user.email=fixture@example.test",
                        *map(str, args),
                    ],
                    capture_output=True,
                    env=env,
                    check=True,
                )

            git("init", "-q")
            git("commit", "-qm", "Synthetic source", "--allow-empty")
            worktree = root / "worktree"
            git("worktree", "add", "--detach", worktree, "HEAD")
            db = None
            for name in ("alpha", "beta"):
                command("workspace", "create", name)
                initialized = command("-w", name, "init")
                if name == "alpha":
                    db = initialized["database"]
                command("-w", name, "project", "add", repo, "--id", "search")
                command(
                    "-w",
                    name,
                    "entry",
                    "put",
                    "--json",
                    "-",
                    data=json.dumps(
                        dict(
                            id="task:compare",
                            kind="task",
                            title="Index comparison",
                            summary="Trial",
                            project_ids=["search"],
                            knowledge_state="confirmed",
                        )
                    ).encode(),
                )
            for chat, name in (("agent-a", "alpha"), ("agent-b", "alpha"), ("agent-c", "beta")):
                command("chat", "bind", name, chat=chat)
            scope = ["--project-path", worktree, "artifact"]

            def put(chat, key, identity, name, data, *args):
                return command(
                    *scope,
                    "put",
                    "-",
                    "--name",
                    name,
                    "--id",
                    identity,
                    "--request-id",
                    key,
                    *args,
                    chat=chat,
                    data=data,
                )

            original = put(
                "agent-a",
                "run",
                "bench",
                "metrics.json",
                b'{"p95_ms":8.4}',
                "--base",
                "0",
                "--type",
                "benchmark",
                "--title",
                "Bench",
                "--task",
                "task:compare",
            )
            source = original["files"][0]["uri"]
            report = put(
                "agent-a",
                "report",
                "report",
                "report.md",
                b"p95 = 8.4 ms",
                "--base",
                "0",
                "--type",
                "report",
                "--title",
                "Report",
                "--task",
                "task:compare",
                "--uses",
                "report.md",
                source,
            )
            latest = put(
                "agent-a",
                "update",
                "bench",
                "metrics.json",
                b'{"p95_ms":7.9}',
                "--base",
                original["version_uid"],
            )
            other_benchmark = put(
                "agent-c",
                "run",
                "bench",
                "metrics.json",
                b"{}",
                "--base",
                "0",
                "--type",
                "benchmark",
                "--title",
                "Bench",
                "--task",
                "task:compare",
            )

            # Two independent launcher processes race for the same head.
            def advance(key):
                arguments = [
                    *scope,
                    "put",
                    "-",
                    "--name",
                    "report.md",
                    "--id",
                    "report",
                    "--base",
                    report["version_uid"],
                    "--request-id",
                    key,
                ]
                child = dict(env, CODEX_THREAD_ID="agent-b")
                proc = subprocess.run(
                    [sys.executable, "-I", "-m", "richi", *map(str, arguments)],
                    input=b"next report",
                    env=child,
                    cwd=root,
                    capture_output=True,
                    timeout=30,
                )
                payload = json.loads(proc.stdout if proc.returncode == 0 else proc.stderr)
                return payload.get("status") or payload["code"]

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(
                    sorted(pool.map(advance, ("race1", "race2"))), ["created", "version_conflict"]
                )
            command("use", "beta")
            general = command(*scope, "list", "--general", "--id", "bench", chat="agent-b")["rows"][0]
            self.assertEqual(general["matched_version_uri"], latest["version_uri"])
            command(*scope, "tag", "bench", "--add", "latency",
                    "--expected-updated-at", general["updated_at"], chat="agent-b")
            for chat, expected in (("agent-b", 2), ("agent-c", 1)):
                self.assertEqual(command(*scope, "list", "--task", "task:compare", "--count", chat=chat),
                                 {"status": "ok", "count": expected, "unit": "cards"})
            task_files = ("suggest", "metr", "--task", "task:compare")
            match, = command(*scope, *task_files, "--tag", "latency", chat="agent-b")["suggestions"]
            self.assertEqual((match["file_uri"], match["latest_version_uri"]), (source, latest["version_uri"]))
            other_match, = command(*scope, *task_files, chat="agent-c")["suggestions"]
            self.assertEqual(other_match["file_uri"], other_benchmark["files"][0]["uri"])
            self.assertEqual(command(*scope, "suggest", "late", chat="agent-c")["suggestions"], [])
            found = command(*scope, "list", "--task", "task:compare", "--type", "report", chat="agent-b")
            self.assertEqual(found["rows"][0]["matched_version_uri"], report["version_uri"])
            def read_report_source():
                linked = command(*scope, "show", report["files"][0]["uri"], "--section", "outgoing", chat="agent-b")
                citation, = linked["outgoing"]
                self.assertEqual(citation["target_uri"], source)
                return command(*scope, "cat", citation["target_uri"], chat="agent-b")

            before_correction = read_report_source()
            self.assertEqual(before_correction["text"], '{"p95_ms":8.4}')
            self.assertEqual(
                command(*scope, "cat", source, chat="agent-c", ok=False)["code"], "workspace_mismatch"
            )
            # Two chats correct the exact version cited by the report. The card head is already v2.
            target = original["version_uri"]
            use = ("--task", "task:compare", "--role", "used")
            command(*scope, "link", target, "--project", "search", *use, chat="agent-a")
            observed = command(*scope, "show", target, "--section", "tasks", chat="agent-b")["generation"]
            condition = ("--expected-generation", observed)

            def revoke(pair):
                chat, reason = pair
                return command(*scope, "unlink", target, *use, *condition, "--expected-revision", "0",
                               "--reason", reason, chat=chat, ok=None)

            with ThreadPoolExecutor(max_workers=2) as pool:
                receipts = list(pool.map(revoke, (("agent-a", "Wrong trial"), ("agent-b", "Wrong input"))))
            winner, = [r for r in receipts if r.get("state") == "revoked"]
            conflict, = [r for r in receipts if r.get("code") == "revision_conflict"]
            self.assertEqual(conflict["current_revision"], winner["revision"])
            self.assertEqual(revoke(("agent-b", winner["reason"])), winner)
            self.assertEqual(command(*scope, "list", *use, "--count", chat="agent-a")["count"], 0)
            self.assertEqual(command(*scope, *task_files, "--role", "used", chat="agent-b")["suggestions"], [])
            self.assertEqual(read_report_source(), before_correction)
            self.assertEqual(command(*scope, "reinstate", target, *use, *condition, "--expected-revision", "1",
                                     "--reason", "Checked", chat="agent-c", ok=False)["code"], "workspace_mismatch")
            command(*scope, "reinstate", target, *use, *condition, "--expected-revision", "1",
                    "--reason", "Checked", chat="agent-a")
            self.assertEqual(read_report_source(), before_correction)
            self.assertEqual(revoke(("agent-b", winner["reason"]))["code"], "revision_conflict")
            history = command(*scope, "show", target, "--section", "task-history", chat="agent-b")["task-history"]
            self.assertEqual([(r["revision"], r["state"]) for r in history],
                             [(0, "active"), (1, "revoked"), (2, "reinstated")])
            match, = command(*scope, *task_files, "--role", "used", chat="agent-b")["suggestions"]
            self.assertEqual(match["file_uri"], source)

            bundle = root / "backup"
            command("-w", "alpha", "artifact", "backup", "--output", bundle)
            started = command("map", "--port", free_port(), "--no-open", chat="agent-b")
            try:
                with urllib.request.urlopen(
                    started["url"].rstrip("/") + "/api/graph", timeout=10
                ) as response:
                    view = json.load(response)
                card_url = started["url"].rstrip("/") + "/api/tracker/card?ref=entity:artifact:report&project=search"
                with urllib.request.urlopen(card_url, timeout=10) as response:
                    card = json.load(response)
                self.assertEqual(card["card"]["project_ids"], ["search"])
                self.assertTrue(card["board_available"])
                self.assertEqual(command("-w", "alpha", "artifact", "verify")["status"], "ok")
                self.assertIn("entity:artifact:report", {node["id"] for node in view["nodes"]})
                self.assertIn("artifact_task", {edge["origin"] for edge in view["edges"]})
                self.assertEqual(
                    command("-w", "alpha", "artifact", "restore", bundle, ok=False)["code"],
                    "restore_conflict",
                )
                with urllib.request.urlopen(
                    started["url"].rstrip("/") + "/api/health", timeout=10
                ) as response:
                    resumed_health = json.load(response)
                self.assertEqual(resumed_health["database"], str(Path(db).resolve()))

                # Cold restore while an orphaned background map still holds the lock pauses
                # the map, restores the database and restarts the map with fresh inode identity.
                for suffix in ("", "-wal", "-shm", "-journal"):
                    Path(str(db) + suffix).unlink(missing_ok=True)
                self.assertEqual(
                    command("-w", "alpha", "artifact", "restore", bundle)["status"],
                    "restored",
                )
                with urllib.request.urlopen(
                    started["url"].rstrip("/") + "/api/storage/overview", timeout=10
                ) as response:
                    overview = json.load(response)
                self.assertEqual(overview["store_status"], "ready")
                with urllib.request.urlopen(
                    started["url"].rstrip("/") + "/api/storage/tree", timeout=10
                ) as response:
                    tree = json.load(response)
                self.assertEqual(tree["status"], "ok")
            finally:
                stop_test_map(started, db)

    def test_migrate_pauses_and_resumes_background_map_preserving_edit_secret(self):
        import fcntl
        from contextlib import closing
        from artifact_legacy_fixture import previous_artifact_layout
        from richi import artifact_workspace, launch_map, map_access, memory
        from richi_launcher import maps
        from richi_launcher.config import resolve_settings

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            env = cli_environment(root)

            def command(*args, ok=True):
                proc = subprocess.run(
                    [sys.executable, "-I", "-m", "richi", *map(str, args)],
                    env=env,
                    cwd=root,
                    capture_output=True,
                    timeout=30,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0 if ok else 1, proc.stderr + proc.stdout)
                return json.loads(proc.stdout if ok else proc.stderr)

            command("workspace", "create", "alpha")
            command("workspace", "create", "beta")
            alpha_db = Path(command("-w", "alpha", "init")["database"]).resolve()
            beta_db = Path(command("-w", "beta", "init")["database"]).resolve()

            # Downgrade alpha to schema 7 so it triggers migration_required while map is live.
            with closing(memory.connect(alpha_db)) as conn, memory.transaction(conn):
                previous_artifact_layout(conn, 7)

            alpha_map = beta_map = None
            decoy_server = None
            try:
                from http.server import BaseHTTPRequestHandler, HTTPServer
                import threading

                # Start a decoy listener on an adjacent port returning forged NUL/dead-PID health
                # to ensure unverified ports never crash or DoS exclusive operations.
                class DecoyHandler(BaseHTTPRequestHandler):
                    def do_GET(self):
                        body = json.dumps({
                            "application": "project-memory-map",
                            "pid": 999999,
                            "runtime": {"identity": "forged"},
                            "capabilities": [],
                            "database": "/forged\x00path",
                        }).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *_args):
                        pass

                decoy_server = HTTPServer(("127.0.0.1", 0), DecoyHandler)
                decoy_port = decoy_server.server_address[1]
                threading.Thread(target=decoy_server.serve_forever, daemon=True).start()

                alpha_port = free_port()
                alpha_map = command("-w", "alpha", "map", "--port", alpha_port, "--no-open")
                beta_port = free_port()
                beta_map = command("-w", "beta", "map", "--port", beta_port, "--no-open")
                base_url = alpha_map["url"].rstrip("/")
                origin = base_url

                # Redeem a real edit ticket on alpha's background map.
                ticket = map_access.issue_ticket(alpha_db)
                session_req = urllib.request.Request(
                    base_url + "/api/session",
                    data=json.dumps({"ticket": ticket}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Origin": origin},
                    method="POST",
                )
                with urllib.request.urlopen(session_req, timeout=10) as response:
                    edit_secret = json.load(response)["secret"]

                rules_req = urllib.request.Request(
                    base_url + "/api/rules",
                    headers={map_access.HEADER: edit_secret},
                )
                with urllib.request.urlopen(rules_req, timeout=10) as response:
                    self.assertTrue(json.load(response)["editing"])

                # Notification center offers a single migrate command without manual map stop/start.
                with urllib.request.urlopen(base_url + "/api/notifications", timeout=10) as response:
                    before_notices = json.load(response)
                migration_card, = [c for c in before_notices["active"] if c["action"] == "migration"]
                self.assertEqual(migration_card["details"]["commands"], ["richi --workspace alpha migrate"])

                # Migrate alpha while decoy listener, alpha map, and beta map are all live.
                env_with_decoy_port = dict(env, RICHI_PORT=str(decoy_port))
                proc = subprocess.run(
                    [sys.executable, "-I", "-m", "richi", "-w", "alpha", "migrate"],
                    env=env_with_decoy_port,
                    cwd=root,
                    capture_output=True,
                    timeout=30,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                migrated = json.loads(proc.stdout)
                self.assertEqual(
                    (migrated["status"], migrated["from_version"], migrated["schema_version"]),
                    ("migrated", 7, memory.SCHEMA),
                )

                # Alpha's map automatically restarted on the exact same port, upgraded and editable.
                with urllib.request.urlopen(base_url + "/api/health", timeout=10) as response:
                    alpha_after = json.load(response)
                self.assertNotEqual(alpha_after["pid"], alpha_map["pid"])
                self.assertEqual(alpha_after["workspace"], "alpha")
                self.assertEqual(alpha_after["data_dir"], str(alpha_db.parent))

                with urllib.request.urlopen(rules_req, timeout=10) as response:
                    self.assertTrue(json.load(response)["editing"])

                overview_req = urllib.request.Request(
                    base_url + "/api/storage/overview",
                    headers={map_access.HEADER: edit_secret},
                )
                with urllib.request.urlopen(overview_req, timeout=10) as response:
                    ov = json.load(response)
                self.assertEqual((ov["store_status"], ov["editing"], ov["schema_version"]), ("ready", True, memory.SCHEMA))

                with urllib.request.urlopen(base_url + "/api/notifications", timeout=10) as response:
                    after_notices = json.load(response)
                self.assertEqual([c for c in after_notices["active"] if c["action"] == "migration"], [])

                # Beta's running map was never touched.
                with urllib.request.urlopen(beta_map["url"].rstrip("/") + "/api/health", timeout=10) as response:
                    beta_after = json.load(response)
                self.assertEqual(beta_after["pid"], beta_map["pid"])

                # forget_secret(own_only=False) clears any leftover crashed handoff file.
                map_access.stage_resumed_secret(beta_db, beta_port, "a" * 64)
                self.assertTrue(map_access.handoff_secret_path(beta_db).is_file())
                map_access.forget_secret(beta_db)
                self.assertFalse(map_access.handoff_secret_path(beta_db).exists())

                # Foreground terminal maps (verified.terminal=True) are not killed silently.
                with patch.dict(os.environ, env, clear=True):
                    alpha_settings = artifact_workspace.canonical_settings(resolve_settings(workspace="alpha"))
                    terminal_verified = maps.Verified(str(Path(maps.__file__).resolve().parent.parent), True)
                    with patch.object(maps, "verify", return_value=(terminal_verified, None)):
                        with self.assertRaises(artifact_workspace.ArtifactError) as ctx:
                            with launch_map.pause_for_exclusive(alpha_settings):
                                pass
                        self.assertEqual(ctx.exception.code, "busy")
                        self.assertIn("foreground richi map serve", str(ctx.exception))

                    # Genuine non-map exclusive lock contention still fails closed with busy.
                    guard = artifact_workspace.guard_path(alpha_settings)
                stop_test_map(alpha_map, alpha_db)
                with guard.open("r+b") as holder:
                    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        busy = command("-w", "alpha", "migrate", ok=False)
                        self.assertEqual((busy["code"], busy["complete"]), ("busy", False))
                    finally:
                        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
            finally:
                try:
                    if decoy_server is not None:
                        decoy_server.shutdown()
                        decoy_server.server_close()
                finally:
                    try:
                        if alpha_map is not None:
                            stop_test_map(alpha_map, alpha_db)
                    finally:
                        if beta_map is not None:
                            stop_test_map(beta_map, beta_db)

    def test_named_workspace_without_data_dir_keeps_its_storage_across_exclusive_operations(self):
        from contextlib import closing
        from artifact_legacy_fixture import previous_artifact_layout
        from richi import memory

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            env = cli_environment(root)

            def command(*args):
                proc = subprocess.run([sys.executable, "-I", "-m", "richi", *map(str, args)], env=env, cwd=root,
                                      capture_output=True, timeout=60, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                return json.loads(proc.stdout)

            def read(path):
                with urllib.request.urlopen(started["url"].rstrip("/") + path, timeout=10) as response:
                    return json.load(response)

            # A hand-written config may omit data_dir: a named workspace keeps its own directory.
            config = Path(command("workspace", "create", "alpha")["config_file"])
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw.pop("data_dir")
            config.write_text(json.dumps(raw), encoding="utf-8")
            alpha_db = Path(command("-w", "alpha", "init")["database"]).resolve()
            snapshot = root / "alpha-flat.sqlite3"
            command("-w", "alpha", "backup", "--output", snapshot)
            with closing(memory.connect(alpha_db)) as conn, memory.transaction(conn):
                previous_artifact_layout(conn, 7)

            started = command("-w", "alpha", "map", "--port", free_port(), "--no-open")
            try:
                previous = read("/api/health")
                self.assertEqual(previous["data_dir"], str(alpha_db.parent))
                operations = (
                    ("migrate", lambda: command("-w", "alpha", "migrate"), "migrated"),
                    ("init", lambda: command("-w", "alpha", "init"), "existing"),
                )
                for name, run, status in operations:
                    with self.subTest(operation=name):
                        self.assertEqual(run()["status"], status)
                        health = read("/api/health")
                        self.assertNotEqual(health["pid"], previous["pid"])
                        self.assertEqual((health["workspace"], health["data_dir"]), ("alpha", str(alpha_db.parent)))
                        self.assertEqual(read("/api/storage/overview")["store_status"], "ready")
                        previous = health

                # Recovering a flat SQLite backup into the registered name pauses and resumes the map too.
                for suffix in ("", "-wal", "-shm", "-journal"):
                    Path(str(alpha_db) + suffix).unlink(missing_ok=True)
                recovered = command("--workspace", "default", "--db", snapshot, "backup", "--output", alpha_db)
                self.assertEqual(recovered["status"], "created")
                health = read("/api/health")
                self.assertNotEqual(health["pid"], previous["pid"])
                self.assertEqual(health["data_dir"], str(alpha_db.parent))
                self.assertEqual(read("/api/storage/overview")["store_status"], "ready")
            finally:
                stop_test_map(started, alpha_db)
