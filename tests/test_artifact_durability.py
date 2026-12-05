"""Directory entries left visible by an unsuccessful sync must be durable before a receipt."""

import errno
import hashlib
import os
import stat
import unittest
from unittest.mock import patch

import test_artifact_storage
from richi import artifact_backup, artifact_objects, artifact_workspace, memory
from richi_launcher.config import resolve_settings


class DirectoryDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        settings = resolve_settings(db=str(self.store.db))
        record = artifact_workspace.registration(settings)
        self.root = artifact_workspace.store_root(record)
        sha = hashlib.sha256(self.store.metrics.read_bytes()).hexdigest()
        self.blob = artifact_objects.blob_path(self.root, sha)

    def put(self):
        return self.store.art("put", self.store.metrics, "--id", "trial", "--base", "0",
                              "--type", "report", "--title", "Trial", "--project", "search",
                              "--request-id", "trial")

    def fail_twice(self, action, visible, directory, check_uncommitted):
        real_sync = os.fsync
        failures = []

        def inject(fd):
            if visible.exists() and os.path.samestat(directory.stat(), os.fstat(fd)):
                failures.append(True)
                raise OSError(errno.EIO, "synthetic directory sync failure")
            return real_sync(fd)

        for attempt in (1, 2):
            with patch.object(os, "fsync", inject):
                self.store.assertCode("io_error", action)
            self.assertTrue(visible.exists())
            self.assertEqual(len(failures), attempt)
            check_uncommitted()

    def check_no_receipt(self):
        self.store.assertCode("not_found", self.store.art, "receipt", "trial")

    def test_put_retries_visible_blob_and_shard_sync(self):
        self.fail_twice(self.put, self.blob, self.blob.parent, self.check_no_receipt)
        self.assertEqual(self.put()["status"], "created")

    def test_put_retries_visible_managed_directory_sync(self):
        self.fail_twice(self.put, self.root / "blobs", self.root, self.check_no_receipt)
        self.assertEqual(self.put()["status"], "created")

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_repack_verifies_the_candidate_before_replacing_the_live_object(self):
        self.store.metrics.write_bytes(b"measurement\n" * 1024)
        file = self.put()["files"][0]
        blob = artifact_objects.blob_path(self.root, file["sha256"])
        self.store.art("repack", "--raw")
        fsync = os.fsync

        def damage_staged_file(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.pwrite(fd, b"\x00", 0)
            fsync(fd)

        for options in ((), ("--raw",)):
            with self.subTest(options=options):
                live = blob.read_bytes()
                with patch.object(os, "fsync", damage_staged_file):
                    self.store.assertCode("integrity_error", self.store.art, "repack", *options)
                self.assertEqual(blob.read_bytes(), live)
                self.assertEqual(self.store.art("verify", file["uri"])["checked"], 1)
                self.assertEqual(self.store.art("repack", *options)["rewritten"], 1)
                self.assertEqual(self.store.art("verify", file["uri"])["compressed_objects"], int(not options))

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_put_and_restore_verify_compressed_candidates_and_abort_early_on_noise(self):
        import random

        noise = random.Random(91).randbytes(918_000)
        noise_path = self.store.root / "noise.bin"
        noise_path.write_bytes(noise)
        reads = 0
        real_regular = artifact_objects.regular

        class CountingReader:
            def __init__(self, wrapped):
                self._wrapped = wrapped

            def read(self, size=-1):
                nonlocal reads
                data = self._wrapped.read(size)
                if data:
                    reads += 1
                return data

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

        from contextlib import contextmanager

        @contextmanager
        def counting_regular(path):
            with real_regular(path) as stream:
                yield CountingReader(stream) if path == noise_path else stream

        with patch.object(artifact_objects, "BUFFER", 65536), patch.object(artifact_objects, "regular", counting_regular):
            candidate = artifact_objects.storage_candidate(noise_path, len(noise))
        self.assertEqual(candidate, noise_path)
        self.assertFalse(noise_path.with_name("noise.bin.bz2").exists())
        self.assertLess(reads, (len(noise) + 65535) // 65536)

        compressible = b"compressible measurement row\n" * 1024
        self.store.metrics.write_bytes(compressible)
        sha = hashlib.sha256(compressible).hexdigest()
        blob = artifact_objects.blob_path(self.root, sha)
        real_candidate = artifact_objects.storage_candidate

        def corrupt_bz2_candidate(path, size, candidate=None):
            result = real_candidate(path, size, candidate=candidate)
            if result != path:
                with result.open("r+b") as stream:
                    stream.write(b"\x00")
            return result

        with patch.object(artifact_objects, "storage_candidate", corrupt_bz2_candidate):
            self.store.assertCode("integrity_error", self.put)
        self.assertFalse(blob.exists())
        self.assertEqual(self.put()["status"], "created")

        bundle = self.store.root / "verified-bundle"
        self.store.art("backup", "--output", bundle)
        blob.unlink()
        self.store.lose_db()
        with patch.object(artifact_objects, "storage_candidate", corrupt_bz2_candidate):
            self.store.assertCode("integrity_error", self.store.art, "restore", bundle)
        self.assertFalse(blob.exists())
        self.store.art("restore", "--abort-pending", artifact_backup.journal(resolve_settings(db=str(self.store.db)))["attempt_uuid"])
        self.assertEqual(self.store.art("restore", bundle)["status"], "restored")
        self.assertLess(blob.stat().st_size, len(compressible))

    @unittest.skipUnless(artifact_objects.bz2, "requires Python bz2")
    def test_raw_repack_leaves_invalid_or_oversized_orphans_untouched(self):
        import bz2

        payload = b"row 42\n" * 4096
        path = artifact_objects.blob_path(self.root, hashlib.sha256(payload).hexdigest())
        path.parent.mkdir(parents=True, exist_ok=True)
        packed = bz2.compress(payload)
        for damaged in (packed[:-1], packed + b"extra", bz2.compress(b"different\n" * 4096), b"unreadable"):
            with self.subTest(damaged_size=len(damaged)):
                path.write_bytes(damaged)
                self.store.assertCode("integrity_error", self.store.art, "repack", "--raw")
                self.assertEqual(path.read_bytes(), damaged)
        path.write_bytes(packed)
        with patch.object(artifact_objects, "MAX_FILE", len(payload) - 1):
            self.store.assertCode("integrity_error", self.store.art, "repack", "--raw")
        self.assertEqual(path.read_bytes(), packed)

        tiny = b"x"
        tiny_packed = bz2.compress(tiny)
        tiny_path = artifact_objects.blob_path(self.root, hashlib.sha256(tiny).hexdigest())
        tiny_path.parent.mkdir(parents=True, exist_ok=True)
        tiny_path.write_bytes(tiny_packed)
        self.store.assertCode("integrity_error", self.store.art, "repack", "--raw")
        self.assertEqual(tiny_path.read_bytes(), tiny_packed)

    def test_repack_reports_integrity_error_for_non_regular_object_entries(self):
        published = self.store.publish()
        sha = published["files"][0]["sha256"]
        blob = artifact_objects.blob_path(self.root, sha)
        original = blob.read_bytes()
        modes = ([], ["--raw"]) if artifact_objects.bz2 is not None else (["--raw"],)

        blob.unlink()
        blob.mkdir()
        for mode in modes:
            self.store.assertCode("integrity_error", self.store.art, "repack", *mode)
        blob.rmdir()
        blob.symlink_to(self.store.metrics)
        for mode in modes:
            self.store.assertCode("integrity_error", self.store.art, "repack", *mode)
        blob.unlink()
        blob.write_bytes(original)

        orphan = artifact_objects.blob_path(self.root, "b" * 64)
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.mkdir()
        self.store.assertCode("integrity_error", self.store.art, "repack", "--raw")
        orphan.rmdir()
        orphan.symlink_to(self.store.metrics)
        self.store.assertCode("integrity_error", self.store.art, "repack", "--raw")
        orphan.unlink()

        # A 64-hex file placed in the wrong shard is reported by verify without crashing raw repack.
        misplaced_dir = self.root / "blobs" / "sha256" / "aa"
        misplaced_dir.mkdir(parents=True, exist_ok=True)
        misplaced = misplaced_dir / ("b" * 64)
        misplaced.write_bytes(b"misplaced")
        self.assertEqual(self.store.art("verify")["status"], "warnings")
        self.assertEqual(self.store.art("repack", "--raw")["status"], "ok")
        misplaced.unlink()

        # Backup and put also classify corrupted store entries as integrity_error.
        blob.unlink()
        self.store.assertCode("integrity_error", self.store.art, "backup", "--output", self.store.root / "b-missing")
        blob.mkdir()
        self.store.assertCode("integrity_error", self.store.art, "backup", "--output", self.store.root / "b-dir")
        self.store.assertCode("integrity_error", self.store.art, "put", self.store.metrics, "--id", "again",
                              "--base", "0", "--type", "report", "--title", "Again", "--project", "search",
                              "--request-id", "again-1")
        blob.rmdir()
        blob.symlink_to(self.store.metrics)
        self.store.assertCode("integrity_error", self.store.art, "backup", "--output", self.store.root / "b-link")
        self.store.assertCode("integrity_error", self.store.art, "put", self.store.metrics, "--id", "again",
                              "--base", "0", "--type", "report", "--title", "Again", "--project", "search",
                              "--request-id", "again-2")
        blob.unlink()
        blob.write_bytes(original)

    def restore_after_failure(self, visible, directory):
        self.put()
        bundle = self.store.root / "bundle"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        self.root.rename(self.store.root / "displaced-objects")

        def restore():
            return self.store.art("restore", bundle)

        self.fail_twice(restore, visible, directory, lambda: self.assertFalse(self.store.db.exists()))
        self.assertEqual(restore()["status"], "restored")
        self.assertEqual(self.store.art("verify")["checked"], 1)

    def test_restore_retries_visible_blob_and_shard_sync(self):
        self.restore_after_failure(self.blob, self.blob.parent)

    def test_restore_retries_visible_managed_directory_sync(self):
        self.restore_after_failure(self.root / "blobs", self.root)

    def test_installed_pending_restore_confirms_existing_object_names(self):
        self.put()
        bundle = self.store.root / "bundle"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        # Older runtimes could install SQLite while a reused object's name was
        # still unsynced. Keep their pending journal and resume without the bundle.
        with patch.object(artifact_backup, "sync_restored_directories"), patch.object(
            artifact_backup, "finish", side_effect=InterruptedError("interrupted before completion")
        ):
            self.store.assertCode("io_error", self.store.art, "restore", bundle)
        settings = resolve_settings(db=str(self.store.db))
        attempt = artifact_backup.journal(settings)["attempt_uuid"]
        bundle.rename(self.store.root / "offline-bundle")

        def resume():
            return self.store.art("restore", "--resume-pending", attempt)

        def check_pending():
            self.assertEqual(artifact_backup.journal(settings)["phase"], "pending")

        self.fail_twice(resume, self.blob, self.blob.parent, check_pending)
        self.assertEqual(resume()["status"], "restored")
        self.assertEqual(self.store.art("verify")["checked"], 1)

    def test_creation_resumes_below_deepest_existing_directory(self):
        # A custom data directory can also need parents outside the managed layout.
        first = self.store.root / "custom"
        base = first / "nested" / "data"

        self.store.db = self.store.root / "custom.sqlite3"
        with patch.dict(os.environ, RICHI_DATA_DIR=str(base)):
            self.store.run_cli("init")
            self.store.sqlwrite("project", dict(id="search", name="Search"))
            self.fail_twice(self.put, first, first.parent, self.check_no_receipt)
            self.assertFalse(base.exists())
            self.assertEqual(self.put()["status"], "created")

    def test_failed_done_sync_blocks_normal_writes_and_both_replays_before_open(self):
        self.put()
        bundle = self.store.root / "backup"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        settings = resolve_settings(db=str(self.store.db))
        journal = artifact_workspace.journal_path(settings)
        registry_dir = journal.parent.stat()
        real_sync = os.fsync
        failures = []

        def fail_done(fd):
            if os.path.samestat(os.fstat(fd), registry_dir):
                entry = artifact_backup.journal(settings)
                if entry and entry["phase"] == "done":
                    failures.append(entry["attempt_uuid"])
                    raise OSError(errno.EIO, "restore journal directory sync failed")
            return real_sync(fd)

        with patch.object(os, "fsync", fail_done):
            with self.assertRaises(artifact_workspace.ArtifactError) as failed:
                self.store.art("restore", bundle)
            attempt = artifact_backup.journal(settings)
            self.assertEqual((failed.exception.code, failed.exception.details),
                             ("io_error", {"phase": "done", "attempt_uuid": attempt["attempt_uuid"]}))
            self.assertEqual(attempt["phase"], "done")
            self.assertNotIn("completion_synced", attempt)
            with patch.object(memory, "connect", side_effect=AssertionError("opened unconfirmed database")):
                self.store.assertCode("io_error", self.store.sqlwrite, "project", dict(id="later", name="Later"))
                self.store.assertCode("io_error", self.store.art, "restore", bundle)
                self.store.assertCode("io_error", self.store.art, "restore", "--resume-pending", attempt["attempt_uuid"])
        self.assertEqual(failures, [attempt["attempt_uuid"]] * 4)
        # The legacy, unconfirmed journal admits a write after its barrier
        # succeeds; replay must also preserve that write when upgrading the marker.
        self.store.sqlwrite("project", dict(id="recovered", name="Recovered"))
        self.assertEqual(self.store.art("restore", "--resume-pending", attempt["attempt_uuid"])["status"], "replayed")
        self.assertTrue(artifact_backup.journal(settings)["completion_synced"])
        with patch.object(artifact_workspace, "sync_dir", side_effect=AssertionError("redundant directory sync")):
            self.assertEqual(self.store.sqlwrite("project", dict(id="later", name="Later"))["results"][0]["status"], "created")
            self.assertIn("recovered", {p["id"] for p in self.store.run_cli("project", "list")["projects"]})
            self.assertEqual(self.store.run_cli("check")["status"], "ok")
            self.assertEqual(self.store.art("restore", bundle)["status"], "replayed")

    def test_pending_restore_and_git_backup_map_corrupt_store_entries_to_integrity_error(self):
        file = self.put()["files"][0]
        blob = artifact_objects.blob_path(self.root, file["sha256"])
        bundle = self.store.root / "bundle"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        self.store.interrupted("after_database", "restore", bundle)
        attempt = artifact_backup.journal(resolve_settings(db=str(self.store.db)))["attempt_uuid"]
        raw = blob.read_bytes()
        for kind in ("missing", "dir", "symlink"):
            blob.unlink(missing_ok=True)
            if kind == "dir":
                blob.mkdir()
            elif kind == "symlink":
                blob.symlink_to(self.store.metrics)
            with self.assertRaises(artifact_workspace.ArtifactError) as caught:
                self.store.art("restore", "--resume-pending", attempt)
            self.assertEqual((caught.exception.code, caught.exception.details),
                             ("integrity_error", {"phase": "pending", "attempt_uuid": attempt}))
            if kind == "dir":
                blob.rmdir()
        blob.unlink(missing_ok=True)
        blob.write_bytes(raw)
        self.assertEqual(self.store.art("restore", "--resume-pending", attempt)["status"], "restored")

        snap_sha = hashlib.sha256(b"snap").hexdigest()
        snap = self.store.db.parent / "artifacts" / "git" / (snap_sha + ".blob")
        snap.parent.mkdir(parents=True, exist_ok=True)
        self.store.sqlwrite("entry", dict(
            id="git-note", kind="note", title="Git", summary="Snap",
            sources=[dict(type="code", reference="search:run.py", revision="git:" + "a" * 40,
                          observed_at="2026-01-01T00:00:00Z", sha256=snap_sha,
                          git=dict(version=1, repo_id="search", path="run.py", commit="a" * 40,
                                   blob=None, mode="worktree", dirty=True, snapshot=snap_sha + ".blob"))]))
        for kind in ("missing", "dir", "symlink"):
            out = self.store.root / ("b-git-" + kind)
            if kind == "dir":
                snap.mkdir()
            elif kind == "symlink":
                snap.symlink_to(self.store.metrics)
            self.store.assertCode("integrity_error", self.store.art, "backup", "--output", out)
            self.assertFalse(out.exists())
            if kind == "dir":
                snap.rmdir()
            elif kind == "symlink":
                snap.unlink()

    def test_corrupt_shards_and_equal_length_compressed_orphans_preserve_store_invariants(self):
        sha = hashlib.sha256(self.store.metrics.read_bytes()).hexdigest()
        shard = artifact_objects.blob_path(self.root, sha).parent
        shard.parent.mkdir(parents=True, exist_ok=True)
        for make_corrupt in (lambda: shard.write_bytes(b"not-a-dir"),
                             lambda: shard.symlink_to(self.store.root)):
            make_corrupt()
            self.store.assertCode("integrity_error", self.store.art, "put", self.store.metrics, "--id", "p1",
                                  "--base", "0", "--type", "report", "--title", "P1",
                                  "--project", "search", "--request-id", "p1")
            shard.unlink()

        base = self.root / "blobs" / "sha256"
        (base / "unrelated-file").write_bytes(b"ignore")
        (base / "zz").mkdir()
        self.assertEqual(self.store.art("repack", "--raw")["checked"], 0)
        if artifact_objects.bz2 is not None:
            import random

            body = random.Random(7).randbytes(512)[:347] + bytes(165)
            packed = artifact_objects.bz2.compress(body)
            self.assertEqual(len(packed), len(body))
            path = artifact_objects.blob_path(self.root, hashlib.sha256(body).hexdigest())
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(packed)
            self.store.assertCode("integrity_error", self.store.art, "repack", "--raw")
            self.assertEqual(path.read_bytes(), packed)
