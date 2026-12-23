"""Runtime provisioning uses synthetic archives and never contacts the network."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from richi_launcher import managed_runtime as runtime
from richi_launcher.config import ConfigError


def _archive(entries):
    data = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=data) as bundle:
        for name, kind, value in entries:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.mode = 0o6777
            if kind == tarfile.REGTYPE:
                member.size = len(value)
                bundle.addfile(member, io.BytesIO(value))
            else:
                member.linkname = value
                bundle.addfile(member)
    return data.getvalue()


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.ctx = {"root": str(self.root)}
        self.payload = _archive([
            ("python/bin/python3", tarfile.SYMTYPE, "python3.15"),
            ("python/bin/python3.15", tarfile.REGTYPE, b"synthetic executable"),
            ("python/lib/module.py", tarfile.REGTYPE, b"pass"),
        ])
        file_hash = hashlib.sha256(b"synthetic executable").hexdigest()
        tree = hashlib.sha256(("bin/python3\0link python3.15\0bin/python3.15\0file "
                               + file_hash + "\0lib/module.py\0file "
                               + hashlib.sha256(b"pass").hexdigest() + "\0").encode()).hexdigest()
        pin = runtime._Pin(len(self.payload), hashlib.sha256(self.payload).hexdigest(), tree)
        pins = patch.dict(runtime._PINS, {"fixture": pin})
        pins.start()
        self.addCleanup(pins.stop)
        for key, kwargs in [
            ("richi_launcher.managed_runtime.target", {"return_value": runtime._PREFIX + "fixture"}),
            ("richi_launcher.managed_runtime._transfer", {"side_effect": self._download}),
            ("richi_launcher.managed_runtime.subprocess.run", {"side_effect": self._run}),
        ]:
            patcher = patch(key, **kwargs)
            setattr(self, key.rsplit(".", 1)[1] + "_mock", patcher.start())
            self.addCleanup(patcher.stop)
        self.python = runtime.expected(self.ctx)

    def _download(self, url, limit, write, asset, *, timeout):
        self.assertEqual(timeout, 180)
        self.assertEqual(url, runtime._SOURCE + runtime._PREFIX.replace("+", "%2B")
                         + "fixture-install_only_stripped.tar.gz")
        self.assertEqual(limit, runtime._PINS["fixture"].size)
        self.assertTrue(asset)
        write(self.payload)
        return len(self.payload)

    def _run(self, argv, **kwargs):
        executable = Path(argv[0])
        self.assertEqual(executable.read_bytes(), b"synthetic executable")
        import ast
        probe = ast.parse(argv[argv.index("-c") + 1])
        modules = {alias.name for node in ast.walk(probe) if isinstance(node, ast.Import) for alias in node.names}
        self.assertTrue({"ensurepip", "sqlite3", "ssl", "venv"}.issubset(modules))
        for option in ("-I", "-B", "-S", "-X"):
            self.assertIn(option, argv)
        key, separator, cache = argv[argv.index("-X") + 1].partition("=")
        self.assertEqual((key, separator), ("pycache_prefix", "="))
        self.assertFalse(Path(cache).is_relative_to(executable.parent.parent))
        self.assertEqual(list(Path(cache).iterdir()), [])
        return subprocess.CompletedProcess(argv, 0, (runtime.VERSION + " " + str(executable.parent.parent) + "\n").encode())

    def test_provision_then_verify_offline(self):
        self.assertEqual(runtime.resolve(self.ctx), self.python)
        self.assertEqual(self.python.stat().st_mode & 0o7777, 0o700)
        self.assertEqual((self.python.parent / "python3").resolve(), self.python)
        cache = self.python.parent.parent / "lib/__pycache__"
        cache.mkdir(parents=True)
        (cache / "module.cpython-315.pyc").write_bytes(b"cache")
        self.assertEqual(runtime.resolve(self.ctx), self.python)
        self._transfer_mock.assert_called_once()
        self.assertEqual(self.run_mock.call_count, 2)
        self.assertFalse((cache / "module.cpython-315.pyc").exists())

    def test_bytecode_rename_during_reuse_rechecks_final_cache(self):
        runtime.resolve(self.ctx)
        cache = self.python.parent.parent / "lib/__pycache__"
        cache.mkdir()
        final = cache / "module.cpython-315.pyc"
        partial = final.with_name(final.name + ".123456")
        partial.write_bytes(b"partial")
        original = Path.lstat
        def finish(path):
            if path == partial:
                partial.rename(final)
            return original(path)
        with patch.object(Path, "lstat", finish):
            self.assertEqual(runtime.resolve(self.ctx), self.python)
        self.assertFalse(final.exists())
        self._transfer_mock.assert_called_once()

    def test_continuous_cache_race_is_transient_but_missing_source_is_not(self):
        from richi_launcher import installation_files
        runtime.resolve(self.ctx)
        for name, transient in (("lib/__pycache__/module.cpython-315.pyc.123", True), ("lib/module.py", False)):
            error = FileNotFoundError(2, "gone", str(self.python.parent.parent / name))
            with patch.object(runtime, "_tree_digest", side_effect=error) as scan:
                with self.assertRaises(installation_files.InstallationBusy if transient else ConfigError):
                    runtime.resolve(self.ctx)
            self.assertEqual(scan.call_count, 2 if transient else 1)

    def test_interrupted_bytecode_write_does_not_prevent_reuse_or_get_removed(self):
        runtime.resolve(self.ctx)
        root = self.python.parent.parent
        cache = root / "lib/__pycache__"
        cache.mkdir()
        partial = cache / "module.cpython-315.pyc.123456"
        partial.write_bytes(b"partial")
        self.assertEqual(runtime.resolve(self.ctx), self.python)
        self._transfer_mock.assert_called_once()
        self.assertEqual(partial.read_bytes(), b"partial")
        self.assertNotEqual(runtime._tree_digest(root), runtime._PINS["fixture"].tree)
        link = cache / "module.cpython-315.pyc.9999"
        link.symlink_to(partial)
        with self.assertRaisesRegex(ConfigError, "pinned build"):
            runtime.resolve(self.ctx)
        self.assertTrue(link.is_symlink())
        link.unlink()
        for name in ("module.cpython-315.pyc.local", "other.cpython-315.pyc.123456"):
            path = cache / name
            path.write_bytes(b"unrelated")
            with self.assertRaisesRegex(ConfigError, "pinned build"):
                runtime.resolve(self.ctx)
            self.assertEqual(path.read_bytes(), b"unrelated")
            path.unlink()

    def test_tree_digest_requires_a_complete_directory_scan(self):
        runtime.resolve(self.ctx)
        root = self.python.parent.parent
        extra = root / "extra"
        extra.mkdir()
        (extra / "keep").write_bytes(b"local")
        original = Path.iterdir
        def fail(path):
            if path == extra:
                raise OSError("directory scan")
            return original(path)
        with patch.object(Path, "iterdir", fail):
            with self.assertRaisesRegex(OSError, "directory scan"):
                runtime._tree_digest(root)
            with self.assertRaisesRegex(ConfigError, "directory scan"):
                runtime.resolve(self.ctx)
        self.assertEqual((extra / "keep").read_bytes(), b"local")

    def test_unrelated_files_in_cache_are_not_deleted(self):
        runtime.resolve(self.ctx)
        cache = self.python.parent.parent / "lib/__pycache__"
        cache.mkdir()
        extra = cache / "other.cpython-315.pyc"
        extra.write_bytes(b"unknown")
        with self.assertRaisesRegex(ConfigError, "pinned build"):
            runtime.resolve(self.ctx)
        self.assertEqual(extra.read_bytes(), b"unknown")
        self.run_mock.assert_called_once()

    def test_cache_damage_detected_before_reuse(self):
        runtime.resolve(self.ctx)
        self.python.write_bytes(b"modified")
        with self.assertRaisesRegex(ConfigError, "pinned build"):
            runtime.resolve(self.ctx)
        self._transfer_mock.assert_called_once()
        self.run_mock.assert_called_once()

    def test_size_and_digest_checked_before_extraction(self):
        original = self.payload
        for data in (original[:-1], b"X" + original[1:]):
            self.payload = data
            with patch.object(runtime, "_unpack") as unpack, self.assertRaisesRegex(ConfigError, "download"):
                runtime.resolve(self.ctx)
            unpack.assert_not_called()
            self.assertFalse(self.python.parent.parent.exists())
        self.run_mock.assert_not_called()

    def test_incorrect_pinned_size_rejected_even_with_matching_digest(self):
        pin = runtime._PINS["fixture"]
        with patch.dict(runtime._PINS, {"fixture": pin._replace(size=pin.size + 1)}):
            with patch.object(runtime, "_unpack") as unpack, self.assertRaisesRegex(ConfigError, "download"):
                runtime.resolve(self.ctx)
            unpack.assert_not_called()
            self.assertFalse(self.python.exists())

    def test_scan_error_after_probe_prevents_publication(self):
        original = os.scandir
        def fail(directory):
            if self.run_mock.called and not isinstance(directory, int) and Path(directory).name == "lib":
                raise OSError("directory scan")
            return original(directory)
        with patch.object(os, "scandir", side_effect=fail):
            with self.assertRaisesRegex(ConfigError, "directory scan"):
                runtime.resolve(self.ctx)
        self.assertFalse(self.python.exists())
        self.assertEqual(runtime.resolve(self.ctx), self.python)

    def test_sync_failures_never_hand_an_unpublished_base_to_the_launcher(self):
        with patch.object(runtime.os, "fsync", side_effect=OSError("file sync")):
            with self.assertRaisesRegex(ConfigError, "file sync"):
                runtime.resolve(self.ctx)
        self.assertFalse(self.python.exists())
        parent = self.root / "runtimes"
        for failed in (parent, self.root):
            def fail_publish(directory):
                if directory == failed:
                    raise OSError("directory sync")
            with patch.object(runtime, "sync_directory", side_effect=fail_publish):
                for _ in range(2):
                    with self.assertRaisesRegex(runtime.ProvisioningIOError, "directory sync"):
                        runtime.resolve(self.ctx)
                    self.assertTrue(self.python.exists())
        self.assertEqual(runtime.resolve(self.ctx), self.python)
        self.assertEqual(self._transfer_mock.call_count, 2)

    def test_probe_timeout_allows_retry_without_publishing(self):
        self.run_mock.side_effect = subprocess.TimeoutExpired("probe", 30)
        with self.assertRaises(runtime.ProvisioningIOError):
            runtime.resolve(self.ctx)
        self.assertFalse(self.python.exists())
        self.run_mock.side_effect = self._run
        self.assertEqual(runtime.resolve(self.ctx), self.python)

    def test_wrong_version_or_prefix_never_published(self):
        for fault in ("version", "prefix", "exit"):
            def probe(argv, **kwargs):
                result = self._run(argv, **kwargs)
                if fault == "version":
                    result.stdout = result.stdout.replace(runtime.VERSION.encode(), b"3.9.25", 1)
                elif fault == "prefix":
                    result.stdout = (runtime.VERSION + " /some/other/python\n").encode()
                else:
                    result.returncode = 1
                return result
            with self.subTest(fault=fault):
                self.run_mock.side_effect = probe
                with self.assertRaisesRegex(ConfigError, "version or prefix"):
                    runtime.resolve(self.ctx)
                self.assertEqual(list((self.root / "runtimes").iterdir()), [])

    def test_retry_reclaims_only_owned_interrupted_extractions(self):
        directory = self.root / "runtimes"
        owned, foreign, edited = [directory / (".staging-" + s) for s in ("owned", "foreign", "edited")]
        for stage in (owned, foreign, edited):
            stage.mkdir(parents=True)
            (stage / "python.tar.gz").write_bytes(b"partial")
            (stage / ".richi-staging").write_bytes(os.fsencode(owned if stage == foreign else stage))
        (edited / "notes").write_bytes(b"preserve")
        (directory / ".staging-link").symlink_to(foreign)
        self.assertEqual(runtime.resolve(self.ctx), self.python)
        self.assertFalse(owned.exists())
        self.assertTrue((directory / ".staging-link").is_symlink())
        self.assertEqual((foreign / "python.tar.gz").read_bytes(), b"partial")
        self.assertEqual((edited / "notes").read_bytes(), b"preserve")

    def test_cleanup_retires_only_unreferenced_unchanged_known_builds(self):
        python = runtime.resolve(self.ctx)
        directory = python.parent.parent.parent
        pins = {}
        for name in ("old", "modified", "previous", "unknown"):
            root = directory / name
            (root / "bin").mkdir(parents=True)
            (root / "bin/python3.15").write_bytes(b"fixture")
            if name != "unknown":
                pins[name] = runtime._tree_digest(root)
        (directory / "modified/local").write_bytes(b"preserve")
        pins[python.parent.parent.name] = runtime._tree_digest(python.parent.parent)
        state = dict(current="current", previous="previous", managed_python=str(python), generations={})
        for name in ("seed", "current", "previous", "leased"):
            prefix = self.root / name
            (prefix / "bin").mkdir(parents=True)
            target = directory / name / "bin/python3.15" if name == "previous" else python
            (prefix / "bin/python").symlink_to(target)
            if name == "seed":
                self.ctx["original_prefix"] = str(prefix)
            else:
                state["generations"][name] = dict(prefix=str(prefix))
        with patch.dict(runtime._RETIRED_TREES, pins):
            self.assertEqual(runtime.cleanup_retired(self.ctx, state), [])
            del state["generations"]["leased"]
            self.assertEqual(runtime.cleanup_retired(self.ctx, state), ["old"])
        for name in ("previous", "modified", "unknown", python.parent.parent.name):
            self.assertTrue((directory / name).is_dir())

    def test_reject_symlinked_runtime_parent(self):
        destination = self.root / "other"
        destination.mkdir()
        (self.root / "runtimes").symlink_to(destination)
        with self.assertRaisesRegex(ConfigError, "symlink"):
            runtime.resolve(self.ctx)
        self.assertEqual(list(destination.iterdir()), [])
        self._transfer_mock.assert_not_called()

    def test_reject_unsafe_tar_members(self):
        archive = self.root / "payload.tar.gz"
        outsider = self.root / "other"
        outsider.write_bytes(b"existing")
        for index, entry in enumerate((
            ("python/../other", tarfile.REGTYPE, b"x"),
            (str(outsider), tarfile.REGTYPE, b"x"),
            ("python/bin/link", tarfile.SYMTYPE, "../../other"),
            ("python/bin/link", tarfile.SYMTYPE, str(outsider)),
            ("python/bin/link", tarfile.LNKTYPE, "python/file"),
            ("python/bin/pipe", tarfile.FIFOTYPE, ""),
        )):
            with self.subTest(entry=entry), self.assertRaises(ConfigError):
                archive.write_bytes(_archive([entry]))
                runtime._unpack(archive, self.root / str(index))
        self.assertEqual(outsider.read_bytes(), b"existing")

    def test_unsupported_platform_skips_all_writes_and_network(self):
        self.target_mock.return_value = None
        self.assertIsNone(runtime.resolve(self.ctx))
        self.assertEqual(list(self.root.iterdir()), [])
        self._transfer_mock.assert_not_called()


class PlatformTests(unittest.TestCase):
    def test_platform_pins(self):
        for machine, arch in (("x86_64", "x86_64"), ("arm64", "aarch64"), ("aarch64", "aarch64")):
            with patch.object(runtime.platform, "machine", return_value=machine):
                with patch.object(runtime.sys, "platform", "darwin"):
                    self.assertEqual(runtime.target(), runtime._PREFIX + arch + "-apple-darwin")
                with patch.object(runtime.sys, "platform", "linux"):
                    with patch.object(os, "confstr", return_value="glibc 2.36") as confstr:
                        self.assertEqual(runtime.target(), runtime._PREFIX + arch + "-unknown-linux-gnu")
                        confstr.assert_called_once_with("CS_GNU_LIBC_VERSION")
                    for other in (None, "musl 1.2"):
                        with patch.object(os, "confstr", return_value=other):
                            self.assertIsNone(runtime.target())
                    for error in (ValueError, OSError):
                        with patch.object(os, "confstr", side_effect=error):
                            self.assertIsNone(runtime.target())
        with patch.object(runtime.platform, "machine", return_value="riscv64"):
            self.assertIsNone(runtime.target())
