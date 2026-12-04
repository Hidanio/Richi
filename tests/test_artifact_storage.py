"""End-to-end store contracts in isolated profiles using only synthetic data."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cli_environment import cli_environment
from richi import artifact_backup, artifact_commands, artifact_objects, artifact_workspace, memory
from richi.artifact_paths import intersects_managed


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, cli_environment(self.root), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.db = self.root / "db" / "knowledge.sqlite3"
        self.parser = memory.parser()
        (self.root / "repo").mkdir()
        (self.root / "other").mkdir()
        self.run_cli("init")
        self.sqlwrite("project", dict(id="search", name="Search", repo_path=str(self.root / "repo")))
        self.sqlwrite("project", dict(id="other", name="Other", repo_path=str(self.root / "other")))
        self.sqlwrite(
            "entry",
            dict(
                id="task:compare",
                kind="task",
                project_ids=["search"],
                title="Compare",
                summary="Index trials",
                knowledge_state="confirmed",
            ),
        )
        self.source = self.root / "data"
        self.source.mkdir()
        self.metrics = self.source / "metrics.json"
        self.metrics.write_text('{"p95_ms":8.4}')
        (self.source / "run.log").write_text("done\n")

    def run_cli(self, *args, db=None):
        args = self.parser.parse_args(["--db", str(db or self.db), *map(str, args)])
        return memory.run(args, self.parser)

    def sqlwrite(self, kind, value):
        path = self.root / "record.json"
        path.write_text(json.dumps(value))
        return self.run_cli(kind, "upsert" if kind == "project" else "put", "--json", path)

    def art(self, *args):
        return self.run_cli("artifact", *args)

    def publish(self):
        return self.art(
            "put",
            self.source,
            "--id",
            "bench",
            "--type",
            "benchmark",
            "--title",
            "Bench",
            "--base",
            "0",
            "--request-id",
            "run1",
            "--task",
            "task:compare",
        )

    def assertCode(self, code, fn, *args):
        with self.assertRaises(memory.MemoryError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code, str(caught.exception))

    def test_report_points_to_original_file_and_recovers(self):
        v1 = self.publish()
        self.assertEqual(self.publish()["version_uri"], v1["version_uri"])
        self.assertEqual(self.art("receipt", "run1")["version_uid"], v1["version_uid"])
        original = v1["files"][0]
        self.assertEqual(original["path"], "metrics.json")
        report = self.root / "report.md"
        report.write_text("p95 = 8.4")
        r = self.art(
            "put",
            report,
            "--id",
            "report",
            "--base",
            "0",
            "--title",
            "Trial",
            "--type",
            "report",
            "--project",
            "search",
            "--request-id",
            "report1",
            "--task",
            "task:compare",
            "--uses",
            "report.md",
            original["uri"],
        )
        rfile = r["files"][0]["uri"]
        bundle = self.root / "bundle"
        self.art("backup", "--output", bundle)
        self.metrics.write_text('{"p95_ms":7.9}')
        v2 = self.art(
            "put",
            self.source,
            "--id",
            "bench",
            "--base",
            v1["version_uid"],
            "--request-id",
            "run2",
            "--project",
            "search",
        )
        self.assertCode("request_conflict", self.publish)
        self.assertCode(
            "request_conflict",
            self.art,
            "put",
            self.source,
            "--id",
            "bench",
            "--base",
            "0",
            "--request-id",
            "run1",
            "--task",
            "task:missing",
        )
        self.assertCode(
            "version_conflict",
            self.art,
            "put",
            self.source,
            "--id",
            "bench",
            "--base",
            v1["version_uid"],
            "--request-id",
            "stale",
        )
        for f in self.source.iterdir():
            f.unlink()
        self.assertEqual(self.art("cat", v2["files"][0]["uri"])["text"], '{"p95_ms":7.9}')
        listing = self.art(
            "list", "--project", "search", "--task", "task:compare", "--role", "produced", "--id", "bench"
        )
        self.assertEqual(listing["rows"][0]["matched_version_uri"], v1["version_uri"])
        self.assertEqual(listing["rows"][0]["latest_version_uri"], v2["version_uri"])
        self.assertEqual(
            self.art("show", rfile, "--section", "outgoing")["outgoing"][0]["target_uri"], original["uri"]
        )
        self.assertEqual(
            self.art("show", original["uri"], "--section", "incoming")["incoming"][0]["source_uri"], rfile
        )
        self.assertEqual(self.art("verify")["checked"], 4)
        project_graph = self.run_cli("graph", "export", "--project", "search")
        self.assertIn("artifact_task", {e["origin"] for e in project_graph["edges"]})
        self.assertEqual(self.art("export", v1["version_uri"], self.root / "restored")["file_count"], 2)
        self.assertEqual((self.root / "restored" / "metrics.json").read_text(), '{"p95_ms":8.4}')
        self.assertCode("destination_exists", self.art, "export", rfile, self.root / "restored")
        self.assertCode("restore_conflict", self.art, "restore", bundle)
        with closing(memory.connect(self.db)) as quiescent:
            quiescent.execute("PRAGMA journal_mode=DELETE")
        self.db.unlink()
        # Simulate loss of the entire SQLite store. A surviving journal must block restore.
        sidecar = Path(str(self.db) + "-journal")
        sidecar.touch()
        self.assertCode("restore_conflict", self.art, "restore", bundle)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(self.db) + suffix).unlink(missing_ok=True)
        self.assertEqual(self.art("restore", bundle)["status"], "restored")
        self.assertEqual(self.art("cat", original["uri"])["text"], '{"p95_ms":8.4}')
        self.assertCode("not_found", self.art, "cat", v2["files"][0]["uri"])
        self.metrics.write_text("different")
        new = self.art(
            "put", self.metrics, "--id", "bench", "--base", v1["version_uid"], "--request-id", "again"
        )
        self.assertEqual(new["version"], 2)
        self.assertNotEqual(new["version_uid"], v2["version_uid"])
        self.assertEqual(self.art("restore", bundle)["status"], "replayed")
        self.assertEqual(self.art("receipt", "again")["version_uid"], new["version_uid"])

    def test_exact_version_task_memberships_page_within_project(self):
        from richi.artifact_format import digest

        v1 = self.publish()
        uri = v1["version_uri"]
        self.art("link", uri, "--project", "search", "--task", "task:compare", "--role", "used")
        self.art("link", "bench", "--project", "other")
        self.sqlwrite("entry", dict(id="task:audit", kind="task", project_ids=["other"],
                                    title="Audit", summary="Compare the original benchmark"))
        self.art("link", uri, "--project", "other", "--task", "task:audit", "--role", "used")
        v2 = self.art("put", self.metrics, "--id", "bench", "--base", v1["version_uid"],
                      "--request-id", "again", "--project", "search")
        tasks = [dict(project_id="other", task_id="task:audit", role="used", revision=0),
                 dict(project_id="search", task_id="task:compare", role="produced"),
                 dict(project_id="search", task_id="task:compare", role="used", revision=0)]
        show = ["artifact", "show", uri, "--section", "tasks"]
        self.assertEqual(self.run_cli(*show)["tasks"], tasks)
        scoped = ["--project-path", self.root / "repo", *show]
        first = self.run_cli(*scoped, "--limit", 1)
        self.assertEqual(first["tasks"], tasks[1:2])
        self.assertTrue(first["has_more"])
        last = self.run_cli(*scoped, "--after", first["next_after"])
        self.assertEqual(last["tasks"], tasks[2:])
        self.assertIsNone(last["next_after"])
        self.assertCode("invalid_cursor", self.run_cli, *show, "--after", first["next_after"])
        self.assertEqual(self.art("show", v2["version_uri"], "--section", "tasks")["tasks"], [])
        self.assertCode("invalid_reference", self.art, "show", v1["files"][0]["uri"], "--section", "tasks")
        with closing(memory.connect(self.db, readonly=True)) as conn:
            generation = artifact_workspace.metadata(conn, "artifact_generation")
        scope = digest([uri.split("/")[3], generation, None, [uri, "tasks"]])
        self.assertCode("invalid_cursor", self.run_cli, *show, "--after", scope + "." + digest("unknown"))

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_compressed_revisions_share_one_digest_and_export_original_bytes(self):
        import bz2

        body = '{"отчёт":"замер"}\n'.encode() * 3000
        self.metrics.write_bytes(body)
        (self.source / "copy.json").write_bytes(body)
        version = self.publish()
        root = artifact_workspace.store_root(next(iter(artifact_workspace.registry().values())))
        sha = hashlib.sha256(body).hexdigest()
        blob = artifact_objects.blob_path(root, sha)
        size = blob.stat().st_size
        self.assertLess(size, len(body) // 10)
        encoded = blob.read_bytes()
        self.assertEqual(encoded[:4], b"BZh9")
        self.assertEqual(bz2.decompress(encoded), body)
        uri = version["files"][0]["uri"]
        self.assertEqual(version["files"][0]["sha256"], sha)
        self.assertTrue(body.startswith(self.art("cat", uri, "--max-bytes", "10")["text"].encode()))
        with patch.object(artifact_objects, "storage_candidate", side_effect=AssertionError("re-encoded")):
            later = self.art("put", self.source, "--id", "bench", "--base", version["version_uid"],
                             "--request-id", "second-version", "--project", "search")
        self.assertEqual(self.art("diff", version["version_uri"], later["version_uri"])["files"], [])
        verified = self.art("verify")
        self.assertEqual((verified["checked"], verified["unique_bytes"], verified["stored_bytes"],
                          verified["compressed_objects"]), (2, len(body) + 5, size + 5, 1))
        target = self.root / "download"
        self.art("export", uri, target)
        self.assertEqual(target.read_bytes(), body)

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_compressed_file_at_limit_survives_repack_and_restore(self):
        body = b"measurement\n" * 1024
        self.metrics.write_bytes(body)
        # Exercise both writers and readers at their inclusive limit with a small fixture.
        with patch.object(artifact_objects, "MAX_FILE", len(body)):
            file = self.publish()["files"][0]
            uri = file["uri"]
            self.assertEqual(self.art("verify", uri)["compressed_objects"], 1)
            self.assertEqual(self.art("repack", "--raw")["rewritten"], 1)
            self.assertEqual(self.art("verify", uri)["stored_bytes"], len(body))
            self.assertEqual(self.art("repack")["rewritten"], 1)
            bundle = self.root / "bundle"
            self.art("backup", "--output", bundle)
            self.lose_db()
            root = artifact_workspace.store_root(next(iter(artifact_workspace.registry().values())))
            artifact_objects.blob_path(root, file["sha256"]).unlink()
            self.assertEqual(self.art("restore", bundle)["status"], "restored")
            self.assertEqual(self.art("verify", uri)["compressed_objects"], 1)
            dest = self.root / "exported"
            self.art("export", uri, dest)
            self.assertEqual(dest.read_bytes(), body)

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_compression_requires_both_savings_thresholds(self):
        # Input size, minimum byte savings, and the rounded percentage each gate compression.
        cases = ((1023, 1023, 981, False), (1024, 1024, 982, True), (1025, 1025, 982, True),
                 (2048, 438, 48, False), (2048, 457, 63, False), (2048, 451, 64, True), (8192, 565, 69, False),
                 (3201, 549, 64, False), (3201, 558, 65, True))
        for size, padding, savings, compress in cases:
            with self.subTest(size=size, savings=savings):
                body = random.Random(53).randbytes(size)[:size - padding] + bytes(padding)
                self.assertEqual(size - len(artifact_objects.bz2.compress(body)), savings)
                path = self.root / ("input-" + str(size) + "-" + str(savings))
                path.write_bytes(body)
                version = self.art("put", path, "--id", path.name, "--type", "benchmark", "--title", "Trial",
                                   "--project", "search", "--base", "0", "--request-id", path.name)
                uri = version["files"][0]["uri"]
                result = self.art("verify", uri)
                self.assertEqual((result["checked"], result["unique_bytes"]), (1, size))
                self.assertEqual(result["compressed_objects"], int(compress))
                self.assertEqual(result["stored_bytes"], size - savings if compress else size)
                dest = self.root / (path.name + "-export")
                self.art("export", uri, dest)
                self.assertEqual(dest.read_bytes(), body)

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_crashed_repack_reclaims_only_its_candidate_before_retry(self):
        import subprocess
        import sys

        body = b"run42\n" * 20000
        self.metrics.write_bytes(body)
        version = self.publish()
        file = version["files"][0]
        root = artifact_workspace.store_root(next(iter(artifact_workspace.registry().values())))
        tmp = root / "tmp"
        foreign = tmp / "unfinished-publication"
        foreign.mkdir()
        (foreign / "0").write_bytes(b"sole copy from stdin")
        blob = artifact_objects.blob_path(root, file["sha256"])
        stop = """
import os, sys
from unittest.mock import patch
from richi import memory
with patch.object(os, 'replace', side_effect=lambda *a, **k: os._exit(72)):
    sys.exit(memory.main(sys.argv[1:]))
"""
        for options in (("--raw",), ()):
            before = blob.read_bytes()
            def crash_before_replace():
                process = subprocess.run([sys.executable, "-c", stop, "--db", str(self.db), "artifact", "repack",
                                          *options], capture_output=True, timeout=30)
                self.assertEqual(process.returncode, 72, process.stderr)
            for _ in range(2):
                crash_before_replace()
                staged = [p for p in tmp.rglob("*") if p.is_file() and p.parent != foreign]
                self.assertEqual(len(staged), 1)
                self.assertGreater(staged[0].stat().st_size, 0)
                self.assertEqual(blob.read_bytes(), before)
            blob.write_bytes(b"damaged")
            self.assertCode("integrity_error", self.art, "repack", *options)
            self.assertEqual(blob.read_bytes(), b"damaged")
            blob.write_bytes(before)
            crash_before_replace()
            open_path = Path.open

            def space_for_one(path, mode="r", *args, **kwargs):
                if mode == "xb" and tmp in path.parents:
                    if any(p.is_file() and p.parent != foreign for p in tmp.rglob("*")):
                        raise OSError(errno.ENOSPC, "Space for one repack candidate")
                return open_path(path, mode, *args, **kwargs)

            with patch.object(Path, "open", space_for_one):
                self.assertEqual(self.art("repack", *options)["rewritten"], 1)
            self.assertEqual(self.art("repack", *options)["rewritten"], 0)
            self.assertEqual(list(tmp.iterdir()), [foreign])
            self.assertEqual((foreign / "0").read_bytes(), b"sole copy from stdin")
            dest = self.root / ("unpacked" if options else "recompressed")
            self.art("export", file["uri"], dest)
            self.assertEqual(dest.read_bytes(), body)

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_repack_retry_and_raw_downgrade_preserve_open_reader_and_version(self):
        body = bytes(range(256)) * 300
        self.metrics.write_bytes(body)
        version = self.publish()
        uri = version["files"][0]["uri"]
        root = artifact_workspace.store_root(next(iter(artifact_workspace.registry().values())))
        blob = artifact_objects.blob_path(root, hashlib.sha256(body).hexdigest())
        self.assertCode("project_mismatch", self.run_cli, "--project-path", self.root / "repo",
                        "artifact", "repack")
        packed = blob.read_bytes()
        parent = blob.parent.stat()
        original_fsync = os.fsync

        # Verify the receipt of an uninterrupted compression before exercising both retries.
        self.assertEqual(self.art("repack", "--raw")["rewritten"], 1)
        receipt = self.art("repack")
        self.assertEqual((receipt["checked"], receipt["rewritten"], receipt["before_bytes"],
                          receipt["after_bytes"]), (2, 1, len(body) + 5, len(packed) + 5))
        for options, old, new in ((("--raw",), packed, body), ((), body, packed)):
            with self.subTest(options=options):
                def fail_object_directory(fd):
                    if os.path.samestat(parent, os.fstat(fd)) and blob.read_bytes() == new:
                        raise OSError(errno.EIO, "cannot persist the replaced object name")
                    return original_fsync(fd)

                with blob.open("rb") as reader, patch.object(os, "fsync", fail_object_directory):
                    self.assertCode("io_error", self.art, "repack", *options)
                    self.assertEqual(reader.read(), old)
                    self.assertEqual(blob.read_bytes(), new)
                    self.assertCode("io_error", self.art, "repack", *options)
                self.assertEqual(self.art("repack", *options)["rewritten"], 0)
                self.assertTrue(self.art("cat", uri)["binary"])
                self.assertEqual(self.art("verify", uri)["compressed_objects"], int(not options))

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_inventory_reader_excludes_both_repack_directions(self):
        from richi_launcher.config import resolve_settings

        self.metrics.write_bytes(b"sample\n" * 1024)
        uri = self.publish()["files"][0]["uri"]
        settings = resolve_settings(db=str(self.db))
        with artifact_workspace.operation_lock(settings, inventory=True):
            for options in ((), ("--raw",)):
                self.assertCode("busy", self.art, "repack", *options)
            self.assertEqual(self.art("verify", uri)["compressed_objects"], 1)
        self.assertEqual(self.art("repack", "--raw")["rewritten"], 1)
        self.assertEqual(self.art("verify", uri)["compressed_objects"], 0)

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_storage_codec_rejects_trailing_truncated_and_overlong_streams(self):
        import bz2

        body = b"log row\n" * 800000
        sha = hashlib.sha256(body).hexdigest()
        packed = bz2.compress(body)
        target = self.root / "object"
        target.write_bytes(packed)
        self.assertEqual(artifact_objects.verified(target, sha, len(body), preview=5), "log r")
        for damaged in (packed[:-1], packed + b"!", packed + bz2.compress(b""), b"bad"):
            target.write_bytes(damaged)
            with self.subTest(length=len(damaged)):
                self.assertCode("integrity_error", artifact_objects.verified, target, sha, len(body))
        target.write_bytes(packed + b"!")
        with patch.object(artifact_objects, "BUFFER", len(packed)):
            self.assertCode("integrity_error", artifact_objects.verified, target, sha, len(body))
        target.write_bytes(packed)
        output = io.BytesIO()
        with self.assertRaises(artifact_workspace.ArtifactError) as caught:
            artifact_objects.verified(target, sha, len(packed) + 1, sink=output)
        self.assertEqual(caught.exception.code, "integrity_error")
        self.assertLessEqual(len(output.getvalue()), len(packed) + 1)

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_precompressed_and_small_raw_files_keep_their_complete_byte_sequences(self):
        import bz2

        noise = random.Random(217).randbytes(16384)
        for body in (b"", b"BZh9", b"x" * 1023, noise, bz2.compress(noise)):
            path = self.root / "input"
            path.write_bytes(body)
            with self.subTest(size=len(body)):
                candidate = artifact_objects.storage_candidate(path, len(body))
                self.assertEqual(candidate, path)
                out = io.BytesIO()
                artifact_objects.verified(path, hashlib.sha256(body).hexdigest(), len(body), sink=out)
                self.assertEqual(out.getvalue(), body)

    def test_missing_bz2_keeps_raw_reads_writes_and_restores_available(self):
        import subprocess
        import sys
        from richi_launcher.config import resolve_settings

        payload = b"synthetic row\n" * 256
        # A bzip2 stream of this payload, also usable on a Python built without the codec.
        packed = bytes.fromhex(
            "425a6839314159265359812b24090004ffd180001040000a619ca0200070403400155001912017"
            "00d006802401e00900e007002002002403c01f177245385090812b2409"
        )
        self.metrics.write_bytes(payload)
        bundle = self.root / "backup"
        with patch.object(artifact_objects, "bz2", None):
            version = self.publish()
            file = version["files"][0]
            record, = artifact_workspace.registry().values()
            path = artifact_objects.blob_path(artifact_workspace.store_root(record), file["sha256"])
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(self.art("cat", file["uri"])["text"], payload.decode())
            self.assertEqual(self.art("repack", "--raw")["rewritten"], 0)
            self.assertCode("codec_unavailable", self.art, "repack")
            self.art("backup", "--output", bundle)

            path.write_bytes(packed)
            self.assertEqual(self.art("show", file["uri"])["file"]["size_bytes"], len(payload))
            cold_runtime = """
import sys
sys.modules['_bz2'] = None
sys.modules.pop('bz2', None)
from richi import memory
sys.exit(memory.main(sys.argv[1:]))
"""
            listing = subprocess.run([sys.executable, "-c", cold_runtime, "--db", str(self.db),
                                      "artifact", "list", "--count"], capture_output=True, timeout=20)
            self.assertEqual(listing.returncode, 0, listing.stderr)
            self.assertEqual(json.loads(listing.stdout)["count"], 1)
            for command in (("cat", file["uri"]), ("export", file["uri"], self.root / "unavailable"),
                            ("backup", "--output", self.root / "unavailable"), ("repack", "--raw"),
                            ("put", self.source, "--id", "bench2", "--type", "benchmark", "--title", "Second",
                             "--base", "0", "--request-id", "run2", "--project", "search")):
                with self.subTest(command=command), self.assertRaisesRegex(memory.MemoryError, "Python.*bz2") as exc:
                    self.art(*command)
                self.assertEqual(exc.exception.code, "codec_unavailable")
            self.assertFalse((self.root / "unavailable").exists())
            with self.assertRaises(memory.MemoryError) as exc:
                self.art("verify")
            self.assertEqual(exc.exception.code, "codec_unavailable")
            summary = exc.exception.details
            self.assertEqual((summary["checked"], summary["corrupt"], summary["codec_unavailable"], summary["complete"]),
                             (1, 0, 1, False))
            self.assertEqual(summary["examples"][0]["kind"], "codec_unavailable")
            path.write_bytes(payload[:-1])
            self.assertCode("integrity_error", self.art, "cat", file["uri"])
            with self.assertRaises(memory.MemoryError) as exc:
                self.art("verify")
            self.assertEqual(exc.exception.code, "integrity_error")
            self.assertEqual((exc.exception.details["corrupt"], exc.exception.details["codec_unavailable"],
                              exc.exception.details["complete"]), (1, 0, True))
            path.write_bytes(packed)
            self.lose_db()
            self.assertCode("codec_unavailable", self.art, "restore", bundle)
            self.assertFalse(self.db.exists())
            self.assertFalse(artifact_workspace.journal_path(resolve_settings(db=str(self.db))).exists())
            self.assertEqual(path.read_bytes(), packed)
            path.write_bytes(payload[:-1])
            self.assertCode("restore_conflict", self.art, "restore", bundle)
            self.assertFalse(self.db.exists())
            path.unlink()
            self.assertEqual(self.art("restore", bundle)["status"], "restored")
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(self.art("verify")["checked"], 2)

    def test_workspace_and_project_isolation(self):
        v = self.publish()
        original = v["files"][0]["uri"]
        db2 = self.root / "other-db.sqlite3"
        self.run_cli("init", db=db2)
        self.assertCode("workspace_mismatch", lambda: self.run_cli("artifact", "show", original, db=db2))
        self.assertCode(
            "not_found", self.run_cli, "--project-path", self.root / "other", "artifact", "cat", original
        )
        self.assertCode(
            "not_found", self.run_cli, "--project-path", self.root / "other", "artifact", "receipt", "run1"
        )
        self.art("link", "bench", "--project", "other")
        self.assertEqual(
            self.run_cli("--project-path", self.root / "other", "artifact", "cat", original)["text"],
            '{"p95_ms":8.4}',
        )
        self.assertCode(
            "not_found", self.run_cli, "--project-path", self.root / "other", "artifact", "receipt", "run1"
        )

    def test_nonregular_input_hash_failures_and_pagination(self):
        link = self.source / "link"
        link.symlink_to(self.metrics)
        self.assertCode("invalid_path", self.publish)
        link.unlink()
        v = self.publish()
        first = self.art("show", v["version_uri"], "--limit", 1)
        last = self.art("show", v["version_uri"], "--after", first["next_after"])
        self.assertEqual([f["path"] for f in first["files"] + last["files"]], ["metrics.json", "run.log"])
        self.assertCode("invalid_cursor", self.art, "list", "--after", first["next_after"])
        file = v["files"][0]
        records = artifact_workspace.registry()
        rec = next(iter(records.values()))
        path = artifact_objects.blob_path(artifact_workspace.store_root(rec), file["sha256"])
        path.write_text("bad")
        self.assertCode("integrity_error", self.art, "export", file["uri"], self.root / "result")
        self.assertFalse((self.root / "result").exists())
        self.assertCode("integrity_error", self.art, "verify", file["uri"])

    def test_leading_hyphen_in_uses_source_roundtrips(self):
        target = self.publish()["files"][0]["uri"]
        report = self.root / "-report.md"
        report.write_text("Measured results")
        args = ("put", report, "--id", "report", "--base", "0", "--title", "Report", "--type", "report",
                "--project", "search", "--request-id", "hyphen")
        result = self.art(*args, "--uses", "./-report.md", target)
        file = result["files"][0]
        self.assertEqual(file["path"], "-report.md")
        links = self.art("show", file["uri"], "--section", "outgoing")
        self.assertEqual(links["outgoing"][0]["target_uri"], target)
        self.assertEqual(self.art(*args, "--uses", "./-report.md", target)["status"], "replayed")

    def test_export_and_verify_identify_the_failing_path(self):
        file = self.publish()["files"][0]
        self.assertCode("invalid_path", self.art, "export", file["uri"], self.root / "absent" / "copy")
        rec = next(iter(artifact_workspace.registry().values()))
        blob = artifact_objects.blob_path(artifact_workspace.store_root(rec), file["sha256"])
        blob.unlink()
        self.assertCode("integrity_error", self.art, "export", file["uri"], self.root / "copy")
        self.assertCode("integrity_error", self.art, "cat", file["uri"])
        blob.mkdir()
        self.assertCode("integrity_error", self.art, "cat", file["uri"])
        self.assertCode("integrity_error", self.art, "export", file["uri"], self.root / "copy")
        self.assertFalse((self.root / "copy").exists())
        with self.assertRaises(artifact_workspace.ArtifactError) as failure:
            self.art("verify", file["uri"])
        self.assertEqual(failure.exception.code, "integrity_error")
        counters = failure.exception.details
        self.assertEqual((counters["corrupt"], counters["io_errors"], counters["complete"]), (1, 0, True))

    def test_export_preserves_distinct_manifest_directories_or_rejects_the_destination(self):
        import io

        # A Linux source can contain both spellings. APFS can resolve them to one inode.
        names = ("\u0390", "\u0399\u0308\u0301")
        paths = (names[0] + "/one.txt", names[1] + "/two.txt")

        def collect_manifest(stage, *args, **kwargs):
            for name in paths:
                stage.collect(name, io.BytesIO(name.encode("utf-8")))

        with patch.object(artifact_objects.Staging, "visit", collect_manifest):
            uri = self.publish()["version_uri"]
        self.assertEqual({row["path"] for row in self.art("show", uri)["files"]}, set(paths))
        probe = self.root / "volume-probe"
        probe.mkdir()
        (probe / names[0]).mkdir()
        out = self.root / "out"
        if (probe / names[1]).is_dir():
            self.assertCode("invalid_path", self.art, "export", uri, out)
            self.assertFalse(out.exists())
        else:
            self.assertEqual(self.art("export", uri, out)["file_count"], 2)
            self.assertEqual({p.relative_to(out).as_posix() for p in out.rglob("*.txt")}, set(paths))

    def test_flat_copy_guides_the_owner_to_artifact_recovery(self):
        copy = self.root / "copy.sqlite3"
        self.run_cli("backup", "--output", copy)
        with self.assertRaisesRegex(memory.MemoryError, "richi help artifact restore") as caught:
            self.run_cli("artifact", "list", db=copy)
        self.assertEqual(caught.exception.code, "registration_required")

    def test_export_file_on_a_volume_without_hard_links(self):
        file = self.publish()["files"][0]
        dest = self.root / "copy.json"

        def unsupported(*args, **kwargs):
            raise OSError(errno.EOPNOTSUPP, "Volume does not support hard links")

        with patch("richi.artifact_commands.os.link", side_effect=unsupported):
            self.art("export", file["uri"], dest)
        self.assertEqual(dest.read_bytes(), self.metrics.read_bytes())
        dest.unlink()

        def competing_writer(*args, **kwargs):
            dest.write_bytes(b"other writer")
            unsupported()

        with patch("richi.artifact_commands.os.link", side_effect=competing_writer):
            self.assertCode("destination_exists", self.art, "export", file["uri"], dest)
        self.assertEqual(dest.read_bytes(), b"other writer")

    def test_concurrent_writers_and_late_binary_bytes(self):
        self.metrics.write_bytes(b"A" * 70000 + b"\xff")
        v = self.publish()
        preview = self.art("cat", v["files"][0]["uri"], "--max-bytes", 30)
        self.assertTrue(preview["binary"])
        self.assertNotIn("text", preview)

        def update(key):
            try:
                return self.art(
                    "put", self.source, "--id", "bench", "--base", v["version_uid"], "--request-id", key
                )["status"]
            except memory.MemoryError as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(sorted(workers.map(update, ["a", "b"])), ["created", "version_conflict"])

    def test_reference_validation_and_immutable_manifest(self):
        v = self.publish()
        file = v["files"][0]
        source = dict(type="artifact", reference=file["uri"], sha256="0" * 64)
        note = dict(id="e", kind="note", title="Report", summary="Measured", sources=[source])
        self.assertCode("invalid_reference", self.sqlwrite, "entry", note)
        source["sha256"] = file["sha256"]
        self.sqlwrite("entry", note)
        with closing(memory.connect(self.db)) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM artifact_files")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE artifact_versions SET closed=0")
        self.assertEqual(self.art("verify")["status"], "ok")

    def interrupted(self, hook, *command):
        """Stop a real client at the selected boundary without returning through cleanup."""
        import subprocess
        import sys

        code = """
import os, sys
from unittest.mock import patch
from richi import artifact_backup, artifact_objects, artifacts, memory
hook, *args = sys.argv[1:]
target, method, after = {
    'staging': (artifact_objects.Staging, 'collect', True),
    'install': (artifact_objects.Staging, 'install', True),
    'before_commit': (artifacts.Catalog, 'publish', True),
    'after_commit': (artifacts.Catalog, 'receipt', False),
    'before_database': (artifact_backup, 'install_file', False),
    'after_database': (artifact_backup, 'finish', False),
}[hook]
original = getattr(target, method)
def stop(*a, **kw):
    if after:
        original(*a, **kw)
    os._exit(70)
with patch.object(target,method,stop):
    sys.exit(memory.main(args))
"""
        proc = subprocess.run(
            [sys.executable, "-c", code, hook, "--db", str(self.db), "artifact", *map(str, command)],
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 70, proc.stderr)

    def lose_db(self):
        with closing(memory.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        for path in (self.db, *(Path(str(self.db) + s) for s in ("-wal", "-shm", "-journal"))):
            path.unlink(missing_ok=True)

    def test_flat_recovery_keeps_saved_receipt_and_fences_every_new_line_of_history(self):
        uri = self.publish()["version_uri"]
        flags = (uri, "--project", "search", "--task", "task:compare", "--role", "used")
        history = ("show", uri, "--project", "search", "--section", "task-history")
        self.art("link", *flags)
        original = self.art(*history)["generation"]
        revocation = ("unlink", *flags, "--expected-revision", 0, "--expected-generation", original,
                      "--reason", "Wrong run")
        receipt = self.art(*revocation)
        snapshot = self.root / "revoked.sqlite3"
        self.run_cli("backup", "--output", snapshot)
        with artifact_backup.snapshot(snapshot) as saved:
            self.assertEqual(artifact_workspace.metadata(saved, "artifact_generation"), original)
        generations = {original}
        reinstate = ("reinstate", *flags, "--expected-revision", 1, "--reason", "Checked run", "--expected-generation")
        self.art(*reinstate, original)
        for _ in range(2):
            self.lose_db()
            self.run_cli("backup", "--output", self.db, db=snapshot)
            page = self.art(*history)
            current = page["generation"]
            self.assertNotIn(current, generations)
            self.assertEqual(self.art(*revocation), receipt)
            for stale in generations:
                self.assertCode("revision_conflict", self.art, *reinstate, stale)
            self.assertEqual(self.art(*history), page)
            self.assertEqual(self.art(*reinstate, current)["revision"], 2)
            for stale in generations:
                self.assertCode("revision_conflict", self.art, *reinstate, stale)
            generations.add(current)
        with artifact_backup.snapshot(snapshot) as saved:
            self.assertEqual(artifact_workspace.metadata(saved, "artifact_generation"), original)

    def test_interrupted_publish_retries_without_partial_catalog(self):
        for hook in ("staging", "install", "before_commit", "after_commit"):
            with self.subTest(hook=hook):
                key = "key-" + hook
                command = [
                    "put",
                    self.source,
                    "--id",
                    hook,
                    "--base",
                    "0",
                    "--request-id",
                    key,
                    "--type",
                    "benchmark",
                    "--title",
                    hook,
                    "--project",
                    "search",
                ]
                self.interrupted(hook, *command)
                if hook != "after_commit":
                    self.assertCode("not_found", self.art, "receipt", key)
                result = self.art(*command)
                self.assertEqual(result["status"], "replayed" if hook == "after_commit" else "created")
                self.assertEqual(self.art("receipt", key)["version_uid"], result["version_uid"])
                self.assertEqual(
                    self.art("list", "--id", hook, "--all-versions")["rows"][0]["matched_version_uri"],
                    result["version_uri"],
                )

    def assert_wal_reader_and_writer(self):
        with closing(sqlite3.connect(self.db)) as reader, closing(sqlite3.connect(self.db, timeout=0)) as writer:
            self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            reader.execute("BEGIN")
            before = reader.execute("SELECT count(*) FROM metadata").fetchone()
            with writer:
                writer.execute("INSERT INTO metadata(key,value) VALUES('wal_test','ok')")
            self.assertEqual(reader.execute("SELECT count(*) FROM metadata").fetchone(), before)
            reader.rollback()
            self.assertEqual(reader.execute("SELECT value FROM metadata WHERE key='wal_test'").fetchone(), ("ok",))

    def test_pending_io_error_identifies_recovery_and_restore_uses_wal(self):
        uri = self.publish()["files"][0]["uri"]
        bundle = self.root / "backup"
        self.art("backup", "--output", bundle)
        self.lose_db()
        with patch.object(artifact_backup, "install_file", side_effect=OSError(errno.ENOSPC, "disk full")):
            with self.assertRaises(artifact_workspace.ArtifactError) as failure:
                self.art("restore", bundle)
        self.assertEqual(failure.exception.code, "io_error")
        pending = failure.exception.details
        self.assertEqual(pending["phase"], "pending")
        self.assertEqual(self.art("restore", bundle)["attempt_uuid"], pending["attempt_uuid"])
        self.assert_wal_reader_and_writer()
        self.assertEqual(self.art("restore", bundle)["status"], "replayed")
        self.assertEqual(self.art("cat", uri)["text"], '{"p95_ms":8.4}')

    def test_resume_without_bundle_and_abort_before_installation(self):
        self.metrics.write_text("measured\n" * 8192)
        (self.source / "run.log").write_text("completed\n" * 8192)
        metrics, log = self.publish()["files"]
        bundle = self.root / "backup"
        self.art("backup", "--output", bundle)
        record, = artifact_workspace.registry().values()
        store = artifact_workspace.store_root(record)
        # A restore can reuse raw objects from a previous runtime and compressed objects together.
        artifact_objects.blob_path(store, metrics["sha256"]).write_bytes(self.metrics.read_bytes())
        if artifact_objects.bz2 is not None:
            self.assertLess(artifact_objects.blob_path(store, log["sha256"]).stat().st_size, log["size_bytes"])
        self.lose_db()
        self.interrupted("before_database", "restore", bundle)
        with self.assertRaises(artifact_workspace.ArtifactError) as busy:
            self.run_cli("check")
        first = busy.exception.details["attempt_uuid"]
        self.assertEqual(busy.exception.code, "busy")
        for _ in range(2):
            self.assertEqual(self.art("restore", "--abort-pending", first)["status"], "aborted")
        self.interrupted("after_database", "restore", bundle)
        bundle.rename(self.root / "offline")
        with self.assertRaises(artifact_workspace.ArtifactError) as busy:
            self.art("receipt", "run1")
        second = busy.exception.details["attempt_uuid"]
        self.assertNotEqual(first, second)
        self.assertCode("restore_conflict", self.art, "restore", "--abort-pending", second)
        self.assertEqual(self.art("restore", "--resume-pending", second)["status"], "restored")
        self.assert_wal_reader_and_writer()
        self.assertEqual(self.art("cat", metrics["uri"], "--max-bytes", 8)["text"], "measured")
        self.assertEqual(self.art("verify")["checked"], 2)

    def test_restore_keeps_large_legacy_bundle_member_readable(self):
        payload = b"measured\n" * 8192
        self.metrics.write_bytes(payload)
        metrics = self.publish()["files"][0]
        bundle = self.root / "backup"
        self.art("backup", "--output", bundle)
        record, = artifact_workspace.registry().values()
        blob = artifact_objects.blob_path(artifact_workspace.store_root(record), metrics["sha256"])
        self.assertEqual(blob.stat().st_size < len(payload), artifact_objects.bz2 is not None)
        blob.unlink()
        self.lose_db()
        # A format 1 snapshot may contain raw data larger than the current decompression bound.
        with patch.object(artifact_objects, "MAX_FILE", len(payload) - 1):
            self.assertEqual(self.art("restore", bundle)["status"], "restored")
            self.assertEqual(blob.read_bytes(), payload)
            self.assertEqual(self.art("verify")["checked"], 2)

    def test_portable_digest_and_external_project_link(self):
        empty = self.root / "a.log"
        empty.touch()
        self.sqlwrite("project", dict(id="P", name="Fixture"))
        self.art(
            "put",
            empty,
            "--id",
            "a",
            "--base",
            "0",
            "--request-id",
            "fixed",
            "--type",
            "report",
            "--title",
            "A",
            "--project",
            "P",
        )
        with closing(memory.connect(self.db, readonly=True)) as conn:
            self.assertEqual(
                conn.execute("SELECT digest FROM artifact_versions WHERE request_id='fixed'").fetchone()[0],
                "5c97e86bd738922088a8aa04dd503f9b0d6a7e8d58adb495742c79681039fe56",
            )
        bench = self.publish()
        target = bench["files"][0]
        rpt = self.run_cli(
            "--project-path",
            self.root / "other",
            "artifact",
            "put",
            empty,
            "--id",
            "r",
            "--base",
            "0",
            "--request-id",
            "ref",
            "--type",
            "report",
            "--title",
            "Report",
            "--uses",
            "a.log",
            target["uri"],
        )
        src = rpt["files"][0]["uri"]
        outgoing = self.run_cli(
            "--project-path", self.root / "other", "artifact", "show", src, "--section", "outgoing"
        )["outgoing"]
        self.assertEqual(outgoing, [dict(relation="uses", target_uri=target["uri"], external_project=True)])
        self.assertFalse(
            self.run_cli(
                "--project-path",
                self.root / "repo",
                "artifact",
                "show",
                target["uri"],
                "--section",
                "incoming",
            )["incoming"]
        )
        self.assertEqual(
            self.art("show", target["uri"], "--section", "incoming")["incoming"][0]["source_uri"], src
        )

    def test_changed_input_rejected_without_extra_objects_and_bounded_utf8(self):
        from richi import output

        v = self.publish()
        before = self.art("verify")["orphan_count"]
        self.metrics.write_bytes(("я" * 3000 + "\0").encode())
        self.assertCode(
            "invalid_reference",
            self.art,
            "put",
            self.source,
            "--id",
            "bench",
            "--base",
            v["version_uid"],
            "--entry-path",
            "absent",
            "--request-id",
            "bad-entry",
        )
        self.assertEqual(self.art("verify")["orphan_count"], before)
        self.metrics.write_text('я"\n' * 2000)
        update = self.art(
            "put", self.metrics, "--id", "bench", "--base", v["version_uid"], "--request-id", "text"
        )
        for compact_json in (True, False):
            with output.json_mode(compact=compact_json):
                result = self.art("cat", update["files"][0]["uri"], "--max-chars", 2000, "--max-bytes", 4097)
                self.assertLessEqual(len(output.rendered(result)), 2000)
                self.assertEqual(result["returned_bytes"], len(result["text"].encode()))
                self.assertTrue(self.metrics.read_text().startswith(result["text"]))

    def test_measured_commit_and_historical_git_snapshots_are_recoverable(self):
        import subprocess

        repo = self.root / "repo"

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(repo),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.test",
                    *args,
                ],
                text=True,
            )

        git("init", "-q")
        tracked = repo / "result.txt"
        tracked.write_text("base")
        git("add", "result.txt")
        git("commit", "-qm", "fixture")
        oid = git("rev-parse", "HEAD").strip()
        observed = "observed\n" * 8192
        tracked.write_text(observed)
        self.metrics.write_text(observed)
        captured = self.run_cli(
            "sources", "capture", "--project", "search", "--repo", repo, "--worktree", "--path", "result.txt"
        )["source"]
        note = dict(
            id="history",
            kind="note",
            project_ids=["search"],
            title="Trial",
            summary="Evidence",
            sources=[captured],
        )
        self.sqlwrite("entry", note)
        note["sources"] = []
        self.sqlwrite("entry", note)
        args = [
            "put",
            self.metrics,
            "--id",
            "measured",
            "--base",
            "0",
            "--type",
            "benchmark",
            "--title",
            "Measured",
            "--project",
            "search",
            "--request-id",
            "git",
            "--repo-project",
            "search",
            "--commit",
            oid,
        ]
        receipt = self.art(*args)
        repo.rename(self.root / "offline-repo")
        self.assertEqual(self.art(*args)["status"], "replayed")
        bundle = self.root / "archived"
        self.art("backup", "--output", bundle)
        manifest = json.loads((bundle / "manifest.json").read_text())
        self.assertIn({"repo_id": "search", "commit": oid, "path": "result.txt"}, manifest["external_git"])
        self.assertEqual(manifest["bundle_format"], 1)
        self.assertEqual(len(manifest["files"]), 2)
        files = {item["kind"]: item for item in manifest["files"]}
        self.assertEqual(set(files), {"git_snapshot", "artifact"})
        sha = receipt["files"][0]["sha256"]
        for item in files.values():
            self.assertEqual((item["sha256"], item["size_bytes"]), (sha, len(observed)))
            self.assertEqual((bundle / item["path"]).read_text(), observed)
        record, = artifact_workspace.registry().values()
        blob = artifact_objects.blob_path(artifact_workspace.store_root(record), sha)
        path = self.db.parent / "artifacts" / "git" / captured["git"]["snapshot"]
        self.assertEqual(blob.stat().st_size < len(observed), artifact_objects.bz2 is not None)
        self.assertEqual(path.read_text(), observed)
        encoded = blob.read_bytes()
        blob.unlink()
        path.unlink()
        self.lose_db()
        # A local encoded representation is not a canonical format 1 member or raw Git snapshot.
        if artifact_objects.bz2 is not None:
            member = bundle / files["artifact"]["path"]
            member.write_bytes(encoded)
            self.assertCode("integrity_error", self.art, "restore", bundle)
            self.assertFalse(self.db.exists())
            member.write_text(observed)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(encoded)
            self.assertCode("restore_conflict", self.art, "restore", bundle)
            self.assertFalse(self.db.exists())
            path.unlink()
        self.art("restore", bundle)
        self.assertEqual(path.read_text(), observed)
        self.assertEqual(blob.stat().st_size < len(observed), artifact_objects.bz2 is not None)
        self.assertEqual(self.art("verify")["checked"], 1)

    def test_new_schema_and_v3_upgrade_preserve_the_existing_graph(self):
        db = self.root / "prior.sqlite3"
        with closing(memory.connect(db, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
            memory.execute_script(
                conn, (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", "")
            )
            conn.execute("INSERT INTO metadata VALUES ('search_backend','scan')")
            conn.execute("PRAGMA user_version=3")
            memory.project_put(conn, dict(id="p", name="P"))
        self.assertCode("migration_required", lambda: self.run_cli("artifact", "list", db=db))
        migrated = self.run_cli("migrate", db=db)
        self.assertEqual(migrated["from_version"], 3)
        self.assertTrue(Path(migrated["backup"]).is_file())
        self.assertEqual(self.run_cli("artifact", "list", db=db)["rows"], [])
        self.assertEqual(self.run_cli("project", "list", db=db)["projects"][0]["id"], "p")
        with (
            closing(memory.connect(self.db, readonly=True)) as fresh,
            closing(memory.connect(db, readonly=True)) as upgraded,
        ):
            schema = lambda c: {
                (r[0], r[1])
                for r in c.execute("SELECT type,name FROM sqlite_master WHERE name LIKE 'artifact_%'")
            }
            self.assertEqual(schema(fresh), schema(upgraded))

    def test_put_stdin_verified_after_input_disappears_and_budget_restarts(self):
        import io
        import sys
        from richi import output

        path = "/".join(["я" * 83] * 5) + "/file.json"

        def submit(data, req):
            with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(data))):
                return self.art(
                    "put",
                    "-",
                    "--name",
                    path,
                    "--id",
                    "stdin",
                    "--base",
                    "0",
                    "--request-id",
                    req,
                    "--project",
                    "search",
                    "--type",
                    "report",
                    "--title",
                    "Trial",
                    "--max-chars",
                    2000,
                )

        receipt = submit(b"{}", "stdin1")
        self.assertEqual(receipt["files"], [])
        self.assertTrue(receipt["has_more"])
        self.assertIsNone(receipt["next_after"])
        self.assertEqual(self.run_cli(*receipt["read_more"]["args"])["files"][0]["path"], path)
        self.assertEqual(self.art("receipt", "stdin1")["version_uri"], receipt["version_uri"])
        self.assertCode("request_conflict", submit, b"[]", "stdin1")
        for mode in (True, False):
            with output.json_mode(compact=mode):
                with self.assertRaises(artifact_workspace.ArtifactError) as exc:
                    self.art("show", receipt["version_uri"], "--max-chars", 2000)
                self.assertEqual(exc.exception.code, "budget_too_small")
                page = self.art(
                    "show", receipt["version_uri"], "--max-chars", exc.exception.details["required_chars"]
                )
                self.assertEqual(page["files"][0]["path"], path)

    def test_invalid_bundle_and_destination_budget_before_writes(self):
        v = self.publish()
        destination = self.root / ("\x01" * 170) / ("\x02" * 170) / "archive"
        destination.parent.mkdir(parents=True)
        for args in (["export", v["version_uri"], destination], ["backup", "--output", destination]):
            with self.assertRaises(artifact_workspace.ArtifactError) as exc:
                self.art(*args, "--max-chars", 2000)
            self.assertEqual(exc.exception.code, "budget_too_small")
            self.assertFalse(destination.exists())
            self.art(*args, "--max-chars", exc.exception.details["required_chars"])
            destination.rename(destination.with_name(args[0]))
        bundle = destination.with_name("backup")
        self.lose_db()
        manifest = bundle / "manifest.json"
        original = manifest.read_bytes()
        for raw, code in ((b"{", "invalid_bundle"), (b'{"bundle_format":2}', "unsupported_bundle_format")):
            manifest.write_bytes(raw)
            self.assertCode(code, self.art, "restore", bundle)
            self.assertFalse(self.db.exists())
        manifest.write_bytes(original)
        first = json.loads(original)["files"][0]
        (bundle / first["path"]).write_bytes(b"different")
        self.assertCode("integrity_error", self.art, "restore", bundle)
        self.assertFalse(self.db.exists())

    def test_manifest_encoding_and_recovery_of_previously_admitted_bytes(self):
        import base64
        import hashlib
        import uuid
        from richi_launcher.config import resolve_settings

        first = self.publish()
        bundle = self.root / "backup"
        self.art("backup", "--output", bundle)
        manifest = bundle / "manifest.json"
        original = manifest.read_text(encoding="utf-8")
        self.lose_db()
        settings = resolve_settings(db=str(self.db))
        for encoding in ("utf-32", "utf-16"):
            raw = original.encode(encoding)
            manifest.write_bytes(raw)
            self.assertCode("invalid_bundle", self.art, "restore", bundle)
            self.assertFalse(self.db.exists())
            self.assertIsNone(artifact_backup.journal(settings))

        previous = dict(phase="pending", attempt_uuid=str(uuid.uuid4()),
                        store_uuid=json.loads(original)["store_uuid"],
                        bundle_id=hashlib.sha256(raw).hexdigest(),
                        manifest_b64=base64.b64encode(raw).decode("ascii"))
        artifact_backup.persist(settings, previous)
        self.assertEqual(self.art("restore", bundle)["attempt_uuid"], previous["attempt_uuid"])
        self.assertEqual(self.art("restore", bundle)["status"], "replayed")
        self.assertEqual(self.art("cat", first["files"][0]["uri"])["text"], self.metrics.read_text())

    def test_input_limits_include_the_boundary_and_rollback(self):
        for option, limit, extra in (
            ("MAX_FILE", self.metrics.stat().st_size, 1),
            ("MAX_TOTAL", self.metrics.stat().st_size + 5, 1),
            ("MAX_FILES", 2, 1),
        ):
            with self.subTest(limit=option), patch.object(artifact_objects, option, limit):
                v = self.publish()
                key = "over-" + option
                if option == "MAX_FILES":
                    path = self.source / "more"
                    path.write_text("x")
                else:
                    path = self.metrics
                    path.write_bytes(path.read_bytes() + b"x" * extra)
                self.assertCode(
                    "limit_exceeded",
                    self.art,
                    "put",
                    self.source,
                    "--id",
                    "bench",
                    "--base",
                    v["version_uid"],
                    "--request-id",
                    key,
                )
                self.assertCode("not_found", self.art, "receipt", key)
                if option == "MAX_FILES":
                    path.unlink()
                else:
                    self.metrics.write_text('{"p95_ms":8.4}')
                self.assertEqual(self.art("cat", v["files"][0]["uri"])["text"], '{"p95_ms":8.4}')
        self.assertEqual(
            [artifact_objects.mime(x) for x in ("x.LOG", "a.b.CsV", ".csv", "t.tar.gz")],
            ["text/plain", "text/csv", "application/octet-stream", "application/octet-stream"],
        )

    def test_tree_limit_reserves_siblings_and_stops_directory_iteration(self):
        nested = self.source / "first"
        nested.mkdir()
        for i in range(6):
            (nested / str(i)).touch()
        scan = os.scandir
        read_names = []

        @contextmanager
        def observed(path):
            with scan(path) as iterator:
                if isinstance(path, int) and os.path.samestat(os.fstat(path), nested.stat()):
                    def count_names():
                        for item in iterator:
                            read_names.append(item.name)
                            yield item
                    yield count_names()
                else:
                    yield iterator

        # Two sibling files leave one slot in the nested directory. Its second entry proves overflow.
        with patch.object(artifact_objects, "MAX_FILES", 3), patch.object(os, "scandir", observed), \
                patch.object(artifact_objects.Staging, "collect", side_effect=AssertionError("staged input")):
            self.assertCode("limit_exceeded", self.publish)
        self.assertEqual(len(read_names), 2)
        self.assertCode("not_found", self.art, "receipt", "run1")
        for i in range(1, 6):
            (nested / str(i)).unlink()
        with patch.object(artifact_objects, "MAX_FILES", 3):
            self.assertEqual([f["path"] for f in self.publish()["files"]], ["first/0", "metrics.json", "run.log"])

    def test_second_canonical_digest_and_duplicate_dependencies(self):
        from unittest.mock import Mock
        import uuid

        records = artifact_workspace.registry()
        record = next(iter(records.values()))
        record["uuid"] = "a22c0000-0000-4000-8000-000000000001"
        artifact_workspace.persist(records)
        with closing(memory.connect(self.db)) as conn, conn:
            conn.execute("UPDATE metadata SET value=? WHERE key='artifact_store_uuid'", (record["uuid"],))
        self.sqlwrite("project", dict(id="P", name="P"))
        path = self.root / "metrics+cpu.json"
        path.write_text("{}")
        fixed = uuid.UUID("47b83ce9-b808-4b31-adce-a88e299da2e2")
        with patch("richi.artifacts.uuid", Mock(uuid4=lambda: fixed)):
            target = self.art(
                "put",
                path,
                "--id",
                "bench-index",
                "--type",
                "benchmark",
                "--title",
                "Bench",
                "--base",
                0,
                "--request-id",
                "target",
                "--project",
                "P",
            )["files"][0]["uri"]
        path = self.root / "x.CsV"
        path.touch()
        cmd = [
            "put",
            path,
            "--id",
            "a",
            "--base",
            0,
            "--type",
            "report",
            "--title",
            "A",
            "--request-id",
            "plus",
            "--project",
            "P",
        ]
        self.art(*cmd, "--uses", path.name, target.replace("%2B", "%2b"))
        self.assertEqual(
            self.art(*cmd, "--uses", path.name, target, "--uses", path.name, target)["status"], "replayed"
        )
        with closing(memory.connect(self.db, readonly=True)) as conn:
            self.assertEqual(
                conn.execute("SELECT digest FROM artifact_versions WHERE request_id='plus'").fetchone()[0],
                "aababd19ee0d450e628b44068efbbc13b19862f5635c96adeb45241f0451708d",
            )

    def test_checked_registration_before_adding_source_and_safe_alias(self):
        import dataclasses
        from richi_launcher.config import resolve_settings

        file = self.publish()["files"][0]
        settings = resolve_settings(db=str(self.db))
        record = artifact_workspace.registration(settings)
        with self.assertRaises(artifact_workspace.ArtifactError):
            artifact_workspace.registration(dataclasses.replace(settings, data_dir=self.root / "elsewhere"))
        unused = artifact_workspace.registry()
        unused["duplicate"] = dict(record, database=str(self.root / "different.sqlite"))
        artifact_workspace.persist(unused)
        note = dict(
            id="n",
            kind="note",
            title="Sample",
            summary="Sample",
            sources=[dict(type="artifact", reference=file["uri"], sha256=file["sha256"])],
        )
        self.assertCode("workspace_mismatch", self.sqlwrite, "entry", note)
        self.assertCode("workspace_mismatch", self.art, "cat", file["uri"])

    def test_projected_task_roles_are_scoped_and_open_the_matching_versions(self):
        v1 = self.publish()
        membership = dict(
            id="task:compare",
            kind="task",
            title="Renamed task",
            summary="Two projects",
            project_ids=["search", "other"],
            knowledge_state="confirmed",
        )
        self.sqlwrite("entry", membership)
        self.sqlwrite("entry", dict(membership, id="task:new"))
        v2 = self.art(
            "put",
            self.source,
            "--id",
            "bench",
            "--base",
            v1["version_uid"],
            "--request-id",
            "two",
            "--task",
            "task:new",
            "--project",
            "search",
        )
        self.art("link", "bench", "--project", "other")
        late = ["link", v1["version_uri"], "--project", "other", "--task", "task:compare", "--role", "used"]
        self.assertEqual(self.art(*late)["status"], "created")
        self.assertEqual(self.art(*late)["status"], "existing")
        v3 = self.art(
            "put",
            self.source,
            "--id",
            "bench",
            "--base",
            v2["version_uid"],
            "--request-id",
            "three",
            "--task",
            "task:compare",
            "--project",
            "search",
        )
        matched = self.art("list", "--project", "search", "--task", "task:compare", "--all-versions")["rows"]
        self.assertEqual([r["matched_version_uri"] for r in matched], [v1["version_uri"], v3["version_uri"]])
        self.assertEqual(
            self.art("list", "--project", "other", "--task", "task:compare", "--role", "used")["rows"][0][
                "matched_version_uri"
            ],
            v1["version_uri"],
        )
        self.assertFalse(
            self.art("list", "--project", "other", "--task", "task:compare", "--role", "produced")["rows"]
        )
        self.art(
            "put",
            self.metrics,
            "--id",
            "outside",
            "--base",
            0,
            "--request-id",
            "other",
            "--type",
            "report",
            "--title",
            "Other",
            "--task",
            "task:compare",
            "--project",
            "other",
        )
        neighbors = [
            "--project-path",
            self.root / "repo",
            "graph",
            "neighbors",
            "entry:task:compare",
            "--depth",
            3,
        ]
        full = self.run_cli(*neighbors)
        compact = self.run_cli(*neighbors, "--view", "compact", "--max-chars", 100000)
        self.assertNotIn("entity:artifact:outside", {n["id"] for n in full["nodes"]})
        edges = lambda result: {e["id"] for e in result["edges"] if e["origin"].startswith("artifact_")}
        self.assertEqual(edges(full), edges(compact))
        for edge in compact["edges"]:
            if edge["origin"].startswith("artifact_"):
                self.assertEqual(edge["project_id"], "search")
                self.assertTrue(self.run_cli(*edge["read_more"]["args"])["rows"])
        for change in (dict(kind="note"), dict(project_ids=["other"])):
            with self.assertRaises(sqlite3.IntegrityError):
                self.sqlwrite("entry", dict(membership, **change))
        self.assertEqual(self.run_cli("entry", "get", "task:compare")["project_ids"], ["other", "search"])
        card = self.run_cli("entity", "get", "artifact:bench")
        keep = {k: v for k, v in card.items() if k not in ("created_at", "updated_at", "history")}
        self.sqlwrite("entity", dict(keep, expected_updated_at=card["updated_at"], title="Renamed benchmark"))
        self.assertEqual(self.art("list", "--id", "bench")["rows"][0]["title"], "Renamed benchmark")

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_raw_repack_preserves_orphans_for_a_raw_only_writer(self):
        import bz2
        import hashlib

        payload = b"observation\n" * 2048
        self.metrics.write_bytes(payload)
        logical_archive = bz2.compress(b"an actual archive" * 100)
        (self.source / "run.log").write_bytes(logical_archive)
        with patch("richi.artifacts.Catalog.publish", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.publish()
        self.assertEqual(self.art("verify")["orphan_count"], 2)
        self.assertEqual(self.art("repack")["checked"], 0)
        record, = artifact_workspace.registry().values()
        root = artifact_workspace.store_root(record)
        blob = artifact_objects.blob_path(root, hashlib.sha256(payload).hexdigest())
        self.assertLess(blob.stat().st_size, len(payload))
        foreign = blob.parent / "unrelated.txt"
        foreign.write_bytes(b"untouched")
        raw = self.art("repack", "--raw")
        self.assertEqual((raw["checked"], raw["rewritten"], raw["orphans_checked"], raw["orphans_rewritten"]),
                         (2, 1, 2, 1))
        self.assertEqual(blob.read_bytes(), payload)
        self.assertEqual(foreign.read_bytes(), b"untouched")
        self.assertEqual(self.art("repack", "--raw")["rewritten"], 0)
        # A previous runtime reuses an existing file only if its raw bytes match the SHA.
        with patch.object(artifact_objects, "verified", artifact_objects.verified_raw):
            self.assertEqual(self.publish()["status"], "created")

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_raw_repack_expands_every_orphan_across_inventory_batches(self):
        import bz2
        from itertools import count

        record, = artifact_workspace.registry().values()
        root = artifact_workspace.store_root(record)
        originals = {}
        # One shard with 257 distinct objects requires a second inventory query.
        for number in count():
            body = b"sample" * 200 + str(number).encode("ascii")
            sha = hashlib.sha256(body).hexdigest()
            if sha.startswith("a5"):
                path = artifact_objects.blob_path(root, sha)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bz2.compress(body))
                originals[path] = body
                if len(originals) == 257:
                    break

        receipt = self.art("repack", "--raw")
        self.assertEqual((receipt["orphans_checked"], receipt["orphans_rewritten"]), (257, 257))
        for path, body in originals.items():
            self.assertEqual(path.read_bytes(), body, path.name)
        replay = self.art("repack", "--raw")
        self.assertEqual((replay["orphans_checked"], replay["orphans_rewritten"]), (257, 0))

    def test_verify_distinguishes_unavailable_missing_and_orphaned_objects(self):
        from richi_launcher.config import resolve_settings
        import errno

        v = self.publish()
        settings = resolve_settings(db=str(self.db))
        record = artifact_workspace.registration(settings)
        root = artifact_workspace.store_root(record)
        orphan = artifact_objects.blob_path(root, "a" * 64)
        orphan.parent.mkdir(exist_ok=True)
        orphan.write_bytes(b"unused")
        warned = self.art("verify")
        self.assertEqual(
            (warned["status"], warned["orphan_count"], warned["orphan_bytes"]), ("warnings", 1, 6)
        )
        with artifact_workspace.operation_lock(settings, inventory=True, exclusive=True):
            self.assertCode("busy", self.art, "verify")
            self.assertEqual(self.art("verify", v["version_uri"])["status"], "ok")
        real = artifact_objects.verified

        def unavailable(path, *args, **kwargs):
            if path.name == v["files"][0]["sha256"]:
                raise OSError(errno.EIO, "synthetic unreadable media")
            return real(path, *args, **kwargs)

        with patch.object(artifact_objects, "verified", unavailable):
            self.assertCode("io_error", self.art, "verify")
            artifact_objects.blob_path(root, v["files"][1]["sha256"]).unlink()
            with self.assertRaises(artifact_workspace.ArtifactError) as exc:
                self.art("verify")
            self.assertEqual(
                (
                    exc.exception.code,
                    exc.exception.details["io_errors"],
                    exc.exception.details["missing"],
                    exc.exception.details["complete"],
                ),
                ("integrity_error", 1, 1, False),
            )
        self.assertTrue(orphan.exists())

    def test_verify_requires_a_readable_inventory_even_without_published_files(self):
        record, = artifact_workspace.registry().values()
        root = artifact_workspace.store_root(record)
        self.assertTrue(self.art("verify")["complete"])
        orphan = artifact_objects.blob_path(root, "a" * 64)
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"orphan")
        staging = root / "tmp"
        staging.mkdir(exist_ok=True)
        for directory in (root / "blobs", staging):
            with self.subTest(directory=directory):
                aside = directory.with_suffix(".saved")
                directory.rename(aside)
                try:
                    # A regular file at the directory name is an I/O error, even as root.
                    directory.touch()
                    with self.assertRaises(artifact_workspace.ArtifactError) as exc:
                        self.art("verify")
                    self.assertEqual((exc.exception.code, exc.exception.details["complete"],
                                      exc.exception.details["io_errors"]), ("io_error", False, 1))
                finally:
                    directory.unlink(missing_ok=True)
                    aside.rename(directory)
                self.assertEqual(self.art("verify")["orphan_count"], 1)

        if os.geteuid() != 0:
            blobs = root / "blobs"
            mode = blobs.stat().st_mode & 0o777
            try:
                blobs.chmod(0)
                with self.assertRaises(artifact_workspace.ArtifactError) as exc:
                    self.art("verify")
                self.assertEqual((exc.exception.code, exc.exception.details["complete"]), ("io_error", False))
            finally:
                blobs.chmod(mode)
            self.assertEqual(self.art("verify")["orphan_count"], 1)

    def test_verify_retains_confirmed_damage_when_sql_reads_are_interrupted(self):
        from contextlib import redirect_stderr
        from io import StringIO

        published = self.publish()
        record, = artifact_workspace.registry().values()
        # The second object is missing, so all three failures follow a successful byte check.
        sha = max(f["sha256"] for f in published["files"])
        blob = artifact_objects.blob_path(artifact_workspace.store_root(record), sha)
        original = blob.read_bytes()
        blob.unlink()
        connect = sqlite3.connect
        class Interrupted(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                # The initial inventory page (empty seek key) must succeed.
                if statement in sql and parameters != ("",):
                    self.set_progress_handler(lambda: 1, 1)
                return super().execute(sql, parameters)

        def open_interrupted(*args, **kwargs):
            return connect(*args, factory=Interrupted, **kwargs)

        for stage, statement in (
            ("next_page", "FROM artifact_blobs b WHERE b.sha256>?"),
            ("versions", "SELECT DISTINCT f.entity_id,f.version_uid"),
            ("orphans", "SELECT 1 FROM artifact_files WHERE sha256=?"),
        ):
            with self.subTest(stage=stage), patch.object(sqlite3, "connect", open_interrupted):
                with redirect_stderr(StringIO()) as stderr:
                    status = memory.main(["--db", str(self.db), "artifact", "verify", "--max-chars", "2000"])
                report = json.loads(stderr.getvalue())
                self.assertEqual((status, report["code"], report["complete"]), (1, "integrity_error", False))
                self.assertEqual((report["checked"], report["missing"], report["io_errors"]), (1, 1, 1))
                self.assertEqual(report["examples"][0]["sha256"], sha)
                versions = [] if stage == "versions" else [published["version_uri"]]
                self.assertEqual(report["examples"][0]["versions"], versions)
                self.assertEqual(report["examples_truncated"], stage == "versions")
                self.assertLessEqual(len(stderr.getvalue()), 2000)
        blob.write_bytes(original)
        self.assertEqual(self.art("verify")["checked"], 2)

    def test_verify_prefers_integrity_then_io_then_busy_on_a_late_lock(self):
        self.publish()
        rows = artifact_commands.workspace_objects

        def lock_after_published(conn):
            yield from rows(conn)
            raise sqlite3.OperationalError("database is locked")

        with patch.object(artifact_commands, "workspace_objects", lock_after_published):
            for failure, code, missing, io_errors in (
                (None, "busy", 0, 0), (OSError(errno.EIO, "read failed"), "io_error", 0, 2),
                (FileNotFoundError(), "integrity_error", 2, 0),
            ):
                with self.subTest(code=code), patch.object(artifact_objects, "verified", side_effect=failure,
                                                          wraps=artifact_objects.verified):
                    with self.assertRaises(artifact_workspace.ArtifactError) as caught:
                        self.art("verify")
                    report = caught.exception.details
                    self.assertEqual((caught.exception.code, report["complete"]), (code, False))
                    self.assertEqual((report["missing"], report["io_errors"]), (missing, io_errors))

    def test_restore_refuses_unreadable_bundle_directory_before_installation(self):
        from richi_launcher.config import resolve_settings

        published = self.publish()
        bundle = self.root / "bundle"
        self.art("backup", "--output", bundle)
        self.lose_db()
        journal = artifact_workspace.journal_path(resolve_settings(db=str(self.db)))
        optional = bundle / "git"
        optional.mkdir()
        extra = optional / "extra"
        extra.touch()
        scan = os.scandir
        required = bundle / "objects" / "sha256" / published["files"][0]["sha256"][:2]
        for directory in (optional, required):
            def unreadable(path):
                if path == str(directory) or path == directory:
                    raise PermissionError(errno.EACCES, "cannot enumerate directory", str(directory))
                return scan(path)

            with self.subTest(directory=directory), patch.object(os, "scandir", unreadable):
                self.assertCode("io_error", self.art, "restore", bundle)
            self.assertFalse(self.db.exists() or journal.exists())
        self.assertCode("invalid_bundle", self.art, "restore", bundle)
        extra.unlink()
        self.assertEqual(self.art("restore", bundle)["status"], "restored")
        self.assertEqual(self.art("cat", published["files"][0]["uri"])["text"], self.metrics.read_text())

    def test_restore_retries_a_valid_bundle_after_private_sqlite_write_failures(self):
        from richi_launcher.config import resolve_settings

        published = self.publish()
        # Force marker insertion to allocate pages, independent of the SQLite build's page size.
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""CREATE TABLE restore_log(payload BLOB);
                CREATE TRIGGER record_attempt AFTER INSERT ON metadata WHEN NEW.key='artifact_restore_attempt'
                BEGIN INSERT INTO restore_log VALUES (zeroblob(1048576)); END;""")
        bundle = self.root / "bundle"
        self.art("backup", "--output", bundle)
        self.lose_db()
        journal = artifact_workspace.journal_path(resolve_settings(db=str(self.db)))
        connect = sqlite3.connect
        for error, message in (("readonly", "readonly database"), ("full", "database or disk is full")):
            def limit_staged(path, *args, **kwargs):
                conn = connect(path, *args, **kwargs)
                if isinstance(path, Path) and path.parent.name.startswith(".richi-restore-"):
                    if error == "readonly":
                        conn.execute("PRAGMA query_only=ON")
                    else:
                        pages = conn.execute("PRAGMA page_count").fetchone()[0]
                        conn.execute("PRAGMA max_page_count=" + str(pages))
                return conn

            with self.subTest(error=error), patch.object(sqlite3, "connect", limit_staged):
                with self.assertRaisesRegex(artifact_workspace.ArtifactError, message) as caught:
                    self.art("restore", bundle)
                self.assertEqual(caught.exception.code, "io_error")
                self.assertFalse(self.db.exists() or journal.exists())
        self.assertEqual(self.art("restore", bundle)["status"], "restored")
        self.assertEqual(self.art("cat", published["files"][0]["uri"])["text"], self.metrics.read_text())

    def test_backup_snapshot_during_publication_and_physical_accounting(self):
        from richi import artifact_backup

        v1 = self.publish()
        second = self.art(
            "put", self.source, "--id", "bench", "--base", v1["version_uid"], "--request-id", "two"
        )
        size = sum(x["size_bytes"] for x in v1["files"])
        self.assertNotEqual(
            str(self.db.parent), next(iter(artifact_workspace.registry().values()))["data_dir"]
        )
        stats = self.run_cli("storage", "stats", "--files")
        self.assertEqual(stats["artifact_objects"]["logical_bytes"], size * 2)
        self.assertEqual(stats["files"]["areas"]["artifact_objects"]["bytes"], size)
        guides = Path(__file__).resolve().parents[1]
        for locale in ("STORAGE.md", "STORAGE.ru.md"):
            for guide in (guides / "docs" / locale, guides / "skills" / "richi" / "references" / locale):
                with self.subTest(guide=guide):
                    inventory = guide.read_text(encoding="utf-8").split("`files.areas`", 1)[-1]
                    self.assertIn("`artifact_objects`", inventory)
                    self.assertIn("<data_dir>/artifacts/stores/<uuid>/blobs/sha256/", inventory)
        self.metrics.write_bytes(b"new bytes")
        copy = self.root / "consistent"
        real = artifact_backup.inventory
        new = []

        def publish_after_snapshot(conn):
            new.append(
                self.art(
                    "put",
                    self.source,
                    "--id",
                    "bench",
                    "--base",
                    second["version_uid"],
                    "--request-id",
                    "three",
                )
            )
            return real(conn)

        with patch.object(artifact_backup, "inventory", publish_after_snapshot):
            self.art("backup", "--output", copy)
        self.assertEqual(self.art("receipt", "three")["version_uri"], new[0]["version_uri"])
        manifest = json.loads((copy / "manifest.json").read_bytes())
        self.assertEqual({x["sha256"] for x in manifest["files"]}, {x["sha256"] for x in v1["files"]})
        self.lose_db()
        self.art("restore", copy)
        self.assertEqual(self.art("receipt", "two")["version_uri"], second["version_uri"])
        self.assertCode("not_found", self.art, "receipt", "three")

    def test_recovery_sidecars_and_cancellation_preserve_the_attempt(self):
        from richi_launcher.config import resolve_settings

        self.publish()
        bundle = self.root / "snapshot"
        self.art("backup", "--output", bundle)
        self.lose_db()
        self.assertCode("restore_conflict", self.run_cli, "init")
        self.assertFalse(self.db.exists())
        self.interrupted("before_database", "restore", bundle)
        settings = resolve_settings(db=str(self.db))
        journal = artifact_workspace.journal_path(settings)
        before = journal.read_bytes()
        attempt = json.loads(before)["attempt_uuid"]
        self.assertCode("bundle_required", self.art, "restore", "--resume-pending", attempt)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.db) + suffix)
            sidecar.write_bytes(b"keep")
            for args in ([bundle], ["--abort-pending", attempt], ["--resume-pending", attempt]):
                self.assertCode("restore_conflict", self.art, "restore", *args)
                self.assertEqual(sidecar.read_bytes(), b"keep")
                self.assertEqual(journal.read_bytes(), before)
            sidecar.unlink()
        self.assertEqual(self.art("restore", "--abort-pending", attempt)["status"], "aborted")

    def test_disk_full_and_changed_input_keep_the_previous_version(self):
        import errno

        v = self.publish()
        self.metrics.write_text("new")
        command = ["put", self.source, "--id", "bench", "--base", v["version_uid"], "--request-id", "failure"]
        with patch.object(
            artifact_objects.Staging, "install", side_effect=OSError(errno.ENOSPC, "synthetic full volume")
        ):
            self.assertCode("io_error", self.art, *command)
        collect = artifact_objects.Staging.collect

        def changing(stage, name, stream):
            collect(stage, name, stream)
            if name == self.metrics.name:
                self.metrics.write_text("changed during collect")

        with patch.object(artifact_objects.Staging, "collect", changing):
            self.assertCode("input_changed", self.art, *command)
        self.assertCode("not_found", self.art, "receipt", "failure")
        self.assertEqual(self.art("cat", v["files"][0]["uri"])["text"], '{"p95_ms":8.4}')
        self.assertFalse(self.art("verify")["orphan_count"])

    def test_interrupted_registration_retry_keeps_one_uuid(self):
        db = self.root / "interrupted.sqlite3"
        real = artifact_workspace.persist
        captured = []

        def fail_activation(records):
            record = next(v for v in records.values() if v["database"] == str(db))
            captured.append(record["uuid"])
            if record["state"] == "active":
                raise OSError("synthetic interruption before activation")
            real(records)

        with patch.object(artifact_workspace, "persist", fail_activation), self.assertRaises(OSError):
            self.run_cli("init", db=db)
        self.assertCode("registration_required", lambda: self.run_cli("artifact", "list", db=db))
        self.run_cli("init", db=db)
        record = next(v for v in artifact_workspace.registry().values() if v["database"] == str(db))
        self.assertEqual(set(captured), {record["uuid"]})
        self.assertEqual(self.run_cli("artifact", "list", db=db)["rows"], [])

    def test_put_distinguishes_missing_input_from_disappearance_during_collection(self):
        published = self.publish()
        options = ["--id", "bench", "--base", published["version_uid"], "--request-id", "retry"]
        self.assertCode("not_found", self.art, "put", self.root / "absent", *options)
        collect = artifact_objects.Staging.collect
        sibling = self.source / "run.log"
        for input_path, disappearing in ((self.metrics, self.metrics), (self.source, sibling)):
            with self.subTest(input=input_path):
                self.metrics.write_text("updated")

                def remove_after_read(stage, name, stream):
                    collect(stage, name, stream)
                    if name == self.metrics.name:
                        disappearing.unlink()

                with patch.object(artifact_objects.Staging, "collect", remove_after_read):
                    self.assertCode("input_changed", self.art, "put", input_path, *options)
                self.assertCode("not_found", self.art, "receipt", "retry")
        self.assertEqual(self.art("list")["rows"][0]["latest_version_uri"], published["version_uri"])
        self.assertEqual(self.art("verify")["orphan_count"], 0)

    def test_inputs_and_destinations_compare_real_parents_of_managed_paths(self):
        publication = self.publish()
        uri = publication["files"][0]["uri"]
        private = self.root / "FixtureArea"
        private.mkdir()
        alternate = self.root / "fixturearea"
        same = alternate.exists() and private.samefile(alternate)
        if not same:
            alternate.mkdir()
        sample = alternate / "sample.txt"
        sample.write_text("test data")
        options = ("--base", "0", "--project", "search", "--title", "Test", "--type", "report",
                   "--id", "sample", "--request-id", "sample")
        fake_paths = [private / "sample.txt", private / "future"]
        with patch.object(artifact_commands, "protected", return_value=fake_paths):
            if same:
                self.assertCode("invalid_path", self.art, "put", sample, *options)
                self.assertCode("invalid_path", self.art, "export", uri, alternate / "future")
                self.assertCode("invalid_path", self.art, "backup", "--output", alternate / "future")
                self.assertFalse((alternate / "future").exists())
            else:
                self.assertEqual(self.art("put", sample, *options)["status"], "created")
                self.assertEqual(self.art("export", uri, alternate / "future")["status"], "ok")
                (alternate / "future").unlink()
                self.assertEqual(self.art("backup", "--output", alternate / "future")["status"], "created")
            self.assertEqual(self.art("export", uri, self.root / "ordinary")["status"], "ok")
        self.assertEqual(intersects_managed(alternate / "deep" / "new", [private]), same)
        self.assertEqual(intersects_managed(alternate, [private / "deep" / "new"]), same)
        witness = private / "Sample.sqlite3"
        witness.write_text("test data")
        # Exercise Linux's read-only case probe on the actual volume used by the fixture.
        with patch("richi.artifact_paths.sys.platform", "linux"):
            self.assertEqual(intersects_managed(private / "FUTURE", [private / "future", witness]), same)
        linked_file = self.root / "another-name.txt"
        os.link(sample, linked_file)
        self.assertTrue(intersects_managed(linked_file, [sample]))

    def test_directory_put_checks_opened_files_against_managed_inodes(self):
        private = self.root / "fixture.txt"
        private.write_text("test data")
        input_tree = self.root / "inputs"
        input_tree.mkdir()
        nested = input_tree / "nested"
        nested.mkdir()
        alias = nested / "second-name.txt"
        os.link(private, alias)
        options = ("--base", "0", "--project", "search", "--title", "Test", "--type", "report",
                   "--id", "sample", "--request-id", "sample")
        with patch.object(artifact_commands, "protected", return_value=[private]):
            self.assertCode("invalid_path", self.art, "put", input_tree, *options)
            self.assertCode("not_found", self.art, "receipt", "sample")
            alias.unlink()
            ordinary = input_tree / "ordinary.txt"
            ordinary.write_text("public sample")
            os.link(ordinary, alias)
            result = self.art("put", input_tree, *options)
        self.assertEqual([row["path"] for row in result["files"]], ["nested/second-name.txt", "ordinary.txt"])
        self.assertEqual(len({row["sha256"] for row in result["files"]}), 1)

    def test_equivalent_missing_linux_service_name_without_a_case_witness_is_reserved(self):
        empty = self.root / "fixture"
        empty.mkdir()
        reserved = empty / "отчёт"
        alternate = empty / "ОТЧЕ\u0308Т"
        with patch("richi.artifact_paths.sys.platform", "linux"):
            self.assertTrue(intersects_managed(alternate, [reserved]))
            self.assertFalse(intersects_managed(empty / "другой", [reserved]))
            self.assertEqual(list(empty.iterdir()), [])
            witness = empty / "Sample.sqlite3"
            witness.write_text("test data")
            real_alias = empty / witness.name.swapcase()
            folds = real_alias.exists() and real_alias.samefile(witness)
            self.assertEqual(intersects_managed(alternate, [reserved, witness]), folds)

    def test_client_paths_check_directory_components_before_normalization(self):
        options = ("--id", "path", "--base", "0", "--title", "Path", "--type", "report",
                   "--project", "search", "--request-id", "path")
        for component in ("absent", self.metrics.name):
            source = str(self.source / component / ".." / self.metrics.name)
            self.assertCode("invalid_path", self.art, "put", source, *options)
        for suffix in ("/", "/.", "/./"):
            self.assertCode("invalid_path", self.art, "put", str(self.metrics) + suffix, *options)
        self.assertCode("not_found", self.art, "receipt", "path")

        subdir = self.source / "nested"
        subdir.mkdir()
        cwd = os.getcwd()
        try:
            os.chdir(subdir)
            receipt = self.art("put", "../nested/../" + self.metrics.name, *options)
        finally:
            os.chdir(cwd)
        file = receipt["files"][0]["uri"]
        self.assertEqual(self.art("cat", file)["text"], self.metrics.read_text())
        dest = self.root / "copy"
        self.assertCode("invalid_path", self.art, "export", file, str(self.root / "absent" / ".." / dest.name))
        self.assertCode("invalid_path", self.art, "export", file, str(dest) + "/")
        self.assertCode("invalid_path", self.art, "export", receipt["version_uri"], str(dest) + "/.")
        self.assertFalse(dest.exists())
        self.art("export", receipt["version_uri"], str(dest) + "/")
        self.assertEqual((dest / self.metrics.name).read_bytes(), self.metrics.read_bytes())

        bundle = self.root / "bundle"
        self.assertCode("invalid_path", self.art, "backup", "--output", str(self.root / "absent" / ".." / bundle.name))
        self.art("backup", "--output", str(bundle) + "/")
        self.assertCode("invalid_path", self.art, "restore", str(self.root / "absent" / ".." / bundle.name))

    def test_verify_counts_the_actual_stderr_envelope_in_both_json_modes(self):
        from contextlib import redirect_stderr
        from io import StringIO

        for index in range(16):
            (self.source / f"{index:02d}.txt").write_text(str(index))
        published = self.publish()
        record, = artifact_workspace.registry().values()
        root = artifact_workspace.store_root(record)
        for file in published["files"]:
            artifact_objects.blob_path(root, file["sha256"]).unlink()
        for mode in ([], ["--compact-json"]):
            with self.subTest(mode=mode), redirect_stderr(StringIO()) as stderr:
                code = memory.main(["--db", str(self.db), *mode, "artifact", "verify", "--max-chars", "2000"])
                report = json.loads(stderr.getvalue())
                self.assertEqual((code, report["code"], report["missing"]), (1, "integrity_error", 18))
                self.assertLessEqual(len(stderr.getvalue()), 2000)
                self.assertTrue(report["complete"] and report["examples_truncated"] and report["examples"])

    def test_put_detects_type_changes_before_open_and_preserves_device_errors(self):
        published = self.publish()
        options = ["--id", "bench", "--base", published["version_uid"], "--request-id", "rotated"]
        real_open = os.open
        for name in ("file-to-directory", "directory-to-file", "device-error"):
            path = self.root / name
            if name == "directory-to-file":
                path.mkdir()
                (path / "output").write_text("old")
            else:
                path.write_text("old")

            def rotate(leaf, flags, *args, **kwargs):
                if leaf == name and kwargs.get("dir_fd") is not None:
                    if name == "device-error":
                        raise OSError(errno.EIO, "synthetic device error")
                    path.rename(self.root / (name + ".old"))
                    if name == "file-to-directory":
                        path.mkdir()
                    else:
                        path.write_text("new")
                return real_open(leaf, flags, *args, **kwargs)

            with self.subTest(name=name), patch.object(os, "open", rotate):
                expected = "io_error" if name == "device-error" else "input_changed"
                self.assertCode(expected, self.art, "put", path, *options)
        self.assertCode("not_found", self.art, "receipt", "rotated")
        self.assertEqual(self.art("list")["rows"][0]["latest_version_uri"], published["version_uri"])
        self.assertEqual(self.art("verify")["orphan_count"], 0)
