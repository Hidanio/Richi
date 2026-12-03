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
                    command("-w", "alpha", "artifact", "restore", bundle, ok=False)["code"], "busy"
                )
            finally:
                stop_test_map(started, db)
