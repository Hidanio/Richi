"""Exercise the installed launcher across real chat bindings, a worktree and the HTTP map."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.request

from cli_environment import cli_environment, free_port, stop_test_map


class InstalledArtifactTests(unittest.TestCase):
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
                self.assertEqual(proc.returncode == 0, ok, proc.stderr.decode() + proc.stdout.decode())
                return json.loads(proc.stdout if ok else proc.stderr)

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
            put(
                "agent-a",
                "update",
                "bench",
                "metrics.json",
                b'{"p95_ms":7.9}',
                "--base",
                original["version_uid"],
            )
            put(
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
            found = command(*scope, "list", "--task", "task:compare", "--type", "report", chat="agent-b")
            self.assertEqual(found["rows"][0]["matched_version_uri"], report["version_uri"])
            linked = command(
                *scope, "show", report["files"][0]["uri"], "--section", "outgoing", chat="agent-b"
            )
            self.assertEqual(linked["outgoing"][0]["target_uri"], source)
            self.assertEqual(
                json.loads(command(*scope, "cat", source, chat="agent-b")["text"])["p95_ms"], 8.4
            )
            self.assertEqual(
                command(*scope, "cat", source, chat="agent-c", ok=False)["code"], "workspace_mismatch"
            )
            bundle = root / "backup"
            command("-w", "alpha", "artifact", "backup", "--output", bundle)
            started = command("map", "--port", free_port(), "--no-open", chat="agent-b")
            try:
                with urllib.request.urlopen(
                    started["url"].rstrip("/") + "/api/graph", timeout=10
                ) as response:
                    view = json.load(response)
                self.assertEqual(command("-w", "alpha", "artifact", "verify")["status"], "ok")
                self.assertIn("entity:artifact:report", {node["id"] for node in view["nodes"]})
                self.assertIn("artifact_task", {edge["origin"] for edge in view["edges"]})
                self.assertEqual(
                    command("-w", "alpha", "artifact", "restore", bundle, ok=False)["code"], "busy"
                )
            finally:
                stop_test_map(started, db)
