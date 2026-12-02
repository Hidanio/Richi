"""Create-only publication and recovery on volumes with independent link/rename support."""

import ctypes
import errno
import os
from unittest import TestCase
from unittest.mock import Mock, patch

import test_artifact_storage
from richi import artifact_objects as objects, artifact_workspace as workspace


class AtomicInstallationTests(TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.no_links = OSError(errno.ENOTSUP, "no hard links")

    def test_exclusive_rename_put_export_and_resumed_restore(self):
        (self.store.source / "copy.json").write_bytes(self.store.metrics.read_bytes())
        with patch.object(os, "link", side_effect=self.no_links):
            receipt = self.store.publish()
            files = {f["path"]: f for f in receipt["files"]}
            self.assertEqual(files["metrics.json"]["sha256"], files["copy.json"]["sha256"])
            self.assertEqual(self.store.art("verify")["checked"], 2)
            self.assertEqual(self.store.publish()["status"], "replayed")
            output = self.store.root / "copy"
            self.store.art("export", files["copy.json"]["uri"], output)
            self.assertEqual(output.read_bytes(), self.store.metrics.read_bytes())

            bundle = self.store.root / "bundle"
            self.store.art("backup", "--output", bundle)
            record, = workspace.registry().values()
            workspace.store_root(record).rename(self.store.root / "offline-objects")
            self.store.lose_db()
            sync_dir = workspace.sync_dir

            def stop_after_install(path):
                if path == self.store.db.parent and self.store.db.exists():
                    raise OSError(errno.EIO, "database directory sync failed")
                sync_dir(path)

            def competing_install(_src, dst, *, src_dir_fd, dst_dir_fd):
                if dst == files["metrics.json"]["sha256"]:
                    fd = os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=dst_dir_fd)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(self.store.metrics.read_bytes())
                raise self.no_links

            with patch.object(os, "link", competing_install), patch.object(workspace, "sync_dir", stop_after_install):
                with self.assertRaises(objects.ArtifactError) as failed:
                    self.store.art("restore", bundle)
            self.assertEqual(failed.exception.code, "io_error")
            attempt = failed.exception.details["attempt_uuid"]
            bundle.rename(self.store.root / "offline-bundle")
            self.assertEqual(self.store.art("restore", "--resume-pending", attempt)["status"], "restored")
            self.assertEqual(self.store.art("cat", files["metrics.json"]["uri"])["text"], self.store.metrics.read_text())
            self.assertEqual(self.store.art("verify")["checked"], 2)

    def test_contending_blob_must_match_before_put_can_publish(self):
        data = b"competing writer"

        def claim(_staged, name, *, src_dir_fd, dst_dir_fd):
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=dst_dir_fd)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            raise self.no_links

        with patch.object(os, "link", claim):
            self.store.assertCode("integrity_error", self.store.publish)
        self.store.assertCode("not_found", self.store.art, "receipt", "run1")
        record, = workspace.registry().values()
        blob, = workspace.store_root(record).glob("blobs/sha256/*/*")
        self.assertEqual(blob.read_bytes(), data)

    def test_competing_database_survives_exclusive_rename(self):
        bundle = self.store.root / "bundle"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()

        def claim(*args, **kwargs):
            self.store.db.write_bytes(b"other database")
            raise self.no_links

        with patch.object(os, "link", claim):
            self.store.assertCode("restore_conflict", self.store.art, "restore", bundle)
        self.assertEqual(self.store.db.read_bytes(), b"other database")

    def test_missing_both_operations_preserves_pending_attempt_and_permits_abort(self):
        bundle = self.store.root / "bundle"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        denied = objects.ArtifactError("unsupported_filesystem", "exclusive rename unavailable")
        attempts = []
        with patch.object(os, "link", side_effect=self.no_links):
            with patch.object(objects, "_rename_exclusive", side_effect=denied):
                for _ in range(2):
                    with self.assertRaises(objects.ArtifactError) as failed:
                        self.store.art("restore", bundle)
                    self.assertEqual(failed.exception.code, "unsupported_filesystem")
                    self.assertEqual(failed.exception.details["phase"], "pending")
                    attempts.append(failed.exception.details["attempt_uuid"])
                    self.assertFalse(self.store.db.exists())
                self.assertEqual(attempts[0], attempts[1])
                self.assertEqual(self.store.art("restore", "--abort-pending", attempts[0])["status"], "aborted")
            self.assertEqual(self.store.art("restore", bundle)["status"], "restored")

    def test_export_cleanup_tolerates_disappearing_sidecars(self):
        uri = self.store.publish()["files"][0]["uri"]
        destination = self.store.root / "result"
        listdir = os.listdir

        def with_sidecar(fd):
            return listdir(fd) + ["._removed-with-file"]

        with patch.object(os, "listdir", side_effect=with_sidecar):
            with patch.object(os, "link", side_effect=self.no_links), patch.object(
                objects, "_rename_exclusive", side_effect=objects.ArtifactError("unsupported_filesystem", "no rename")
            ):
                self.store.assertCode("unsupported_filesystem", self.store.art, "export", uri, destination)
            self.assertFalse(destination.exists())
            self.store.art("export", uri, destination)
        self.assertEqual(destination.read_bytes(), self.store.metrics.read_bytes())
        self.assertFalse(any(self.store.root.glob(".richi-export-*")))

    def test_exclusive_rename_reports_unsupported_volume_errors(self):
        for code in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL}:
            with self.subTest(code=code):
                def unsupported(*_args):
                    ctypes.set_errno(code)
                    return -1

                libc = Mock(renameatx_np=unsupported, renameat2=unsupported)
                with patch.object(ctypes, "CDLL", return_value=libc), patch.object(os, "link", side_effect=self.no_links):
                    self.store.assertCode("unsupported_filesystem", objects.install_new_file, 1, "source", 2, "destination")
