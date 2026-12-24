"""Release transactions and process leases use only disposable environments."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest import mock
from unittest.mock import patch

import richi_bootstrap as bootstrap
from richi_launcher import installation
from richi_launcher.config import ConfigError


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="richi-update-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.prefix = self.base / "original"
        self.site = self.prefix / "lib" / "python3.9" / "site-packages"
        self.site.mkdir(parents=True)
        self._package(self.site, "0.1.0")
        (self.site / "richi_bootstrap.py").write_text("# Permanent bootstrap lease anchor\n")
        (self.prefix / "bin").mkdir()
        (self.prefix / "bin" / "python").write_text("fixture interpreter")
        (self.prefix / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
        metadata = self.site / "richi-0.1.0.dist-info"
        metadata.mkdir()
        (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: richi\nVersion: 0.1.0\n")
        rows = []
        for path in self.site.rglob("*.py"):
            data = path.read_bytes()
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            rows.append(f"{path.relative_to(self.site)},sha256={digest},{len(data)}\n")
        (metadata / "RECORD").write_text("".join(rows))
        self.ctx = {"prefix": str(self.prefix), "original_prefix": str(self.prefix),
                    "site": str(self.site), "bootstrap": str(self.site / "richi_bootstrap.py"),
                    "root": str(self.base / "data" / "installations" / "test")}
        self.root = Path(self.ctx["root"])
        self.package_schemas = [1, 2]
        self.patches = [patch.object(installation, "_context", return_value=self.ctx),
                        patch.object(installation, "_stage", side_effect=self._stage),
                        patch("richi_launcher.releases.download_wheel", side_effect=self._download),
                        patch("richi_launcher.releases.verify_wheel")]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _package(self, site, version):
        for name in ("richi", "richi_launcher"):
            package = site / name
            package.mkdir(parents=True)
            (package / "__init__.py").write_text('__version__ = "' + version + '"\n')
        (site / "richi" / "memory.py").write_text("VERSION = 2\n")
        (site / "richi_launcher" / "cli.py").write_text("def main(argv=None): return 0\n")

    def _download(self, release, directory):
        wheel = directory / release["manifest"]["wheel"]["filename"]
        wheel.write_bytes(b"wheel fixture")
        return wheel

    def _stage(self, ctx, generation, wheel, manifest):
        prefix = self.root / "versions" / generation
        prefix.mkdir(parents=True)
        installation._atomic_json(prefix / bootstrap.OWNER_FILE, installation._owner(ctx, generation))
        site = prefix / "lib" / "python3.9" / "site-packages"
        self._package(site, manifest["version"])
        return {"kind": "release", "prefix": str(prefix), "site": str(site),
                "version": manifest["version"], "wheel_sha256": manifest["wheel"]["sha256"],
                "database_schemas": list(self.package_schemas)}

    def release(self, version):
        return {"version": version, "manifest": {"format_version": 1, "version": version,
                "updater_protocol": 1, "python_min": [3, 9], "database_schemas": [1, 2], "map_schema": 2,
                "wheel": {"filename": "richi-" + version + "-py3-none-any.whl", "sha256": version * 10, "size": 13}}}

    def state(self):
        return bootstrap.read_state(self.ctx)

    def apply(self, version):
        # The real public bootstrap imports the current installation. Fixtures
        # retain the seed module for convenience, so bypass its missing package
        # check after its intentionally tested removal.
        with patch.object(installation, "_validate_layout"):
            return installation.apply_release(self.release(version))

    def test_status_is_read_only_and_independent_of_workspace_overrides(self):
        before = set(self.base.rglob("*"))
        with patch.dict(os.environ, {"RICHI_CONFIG": "/does/not/exist", "RICHI_DATA_DIR": "/invalid",
                                     "RICHI_DB": "/missing.sqlite3", "RICHI_WORKSPACE": "missing"}):
            result = installation.status()
        self.assertTrue(result["supported"], result)
        self.assertEqual(result["current"]["version"], "0.1.0")
        self.assertFalse(result["managed"])
        self.assertEqual(set(self.base.rglob("*")), before)

    def link_interpreter(self, prefix, target):
        python = prefix / "bin/python"
        python.parent.mkdir(exist_ok=True)
        python.unlink(missing_ok=True)
        python.symlink_to(target)
        (prefix / "pyvenv.cfg").write_text(f"home = {target.parent}\ninclude-system-site-packages = false\n")

    def test_private_seed_with_invalid_marker_reports_unsupported(self):
        from richi_launcher import installer, managed_runtime
        binary = self.root / "runtimes/private/bin/python3.15"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"fixture")
        self.link_interpreter(self.prefix, binary)
        owner = dict(format_version=1, prefix=str(self.prefix), version="0.1.0", phase="configured")
        marker = self.prefix / installer.MARKER
        with patch.object(managed_runtime, "expected", return_value=binary):
            for value in (None, [], dict(owner, phase=[]), dict(owner, wheel_sha256=None)):
                with self.subTest(value=value):
                    marker.write_text(json.dumps(value))
                    self.assertFalse(installation.status()["supported"])
                    self.assertEqual(json.loads(marker.read_text()), value)
            marker.write_text(json.dumps(dict(owner, wheel_sha256="a" * 64)))
            self.assertEqual(installation.status()["current"]["wheel_sha256"], "a" * 64)

    def test_private_seed_checks_the_recorded_base_even_before_first_update(self):
        from richi_launcher import installer, managed_runtime, runtime_transition
        target = self.root / "runtimes/private/bin/python3.15"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fixture")
        marker = dict(format_version=1, prefix=str(self.prefix), version="0.1.0", phase="configured",
                      managed_python=str(target), wheel_sha256="b" * 64)
        (self.prefix / installer.MARKER).write_text(json.dumps(marker))
        self.assertFalse(installation.status()["supported"])
        with self.assertRaisesRegex(ConfigError, "no longer points"):
            self.apply("0.2.0")
        self.assertFalse((self.root / "state.json").exists())
        self.link_interpreter(self.prefix, target)
        with patch.object(managed_runtime, "expected", return_value=target), \
                patch.object(runtime_transition, "provision", side_effect=ConfigError("modified base")) as verify, \
                patch.object(installation, "_stage") as stage:
            self.assertEqual(installation.status()["current"]["wheel_sha256"], "b" * 64)
            verify.assert_not_called()
            with self.assertRaisesRegex(ConfigError, "modified base"):
                self.apply("0.2.0")
            verify.assert_called_once()
            stage.assert_not_called()
        self.assertFalse((self.root / "state.json").exists())

    def test_managed_seed_cannot_silently_stage_on_a_redirected_interpreter(self):
        self.apply("0.2.0")
        state = self.state()
        target = self.root / "runtimes/private/bin/python3.15"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fixture")
        state["managed_python"] = str(target)
        installation._atomic_json(self.root / "state.json", state)
        self.assertFalse(installation.status()["supported"])
        with patch.object(installation, "_stage") as stage:
            with self.assertRaisesRegex(ConfigError, "no longer points"):
                self.apply("0.3.0")
            stage.assert_not_called()
        self.assertEqual(self.state(), state)
        self.link_interpreter(self.prefix, target)
        self.link_interpreter(Path(state["generations"][state["current"]]["prefix"]), target)
        self.assertEqual(installation.status()["managed_python"], str(target))
        with patch.object(installation, "_stage", side_effect=ConfigError("mock stage")) as stage:
            with self.assertRaisesRegex(ConfigError, "mock stage"):
                self.apply("0.3.0")
            self.assertEqual(stage.call_args.kwargs["interpreter"], target)

    def test_redirected_release_blocks_selection_but_healthy_rollback_remains_available(self):
        with self.transition() as (_, _, target):
            result = self.apply("0.4.0")
        self.link_interpreter(self.prefix, target)
        current, previous = (Path(result[key]["prefix"]) for key in ("current", "previous"))
        other = self.base / "other-python"
        other.write_bytes(b"external")
        self.link_interpreter(previous, other)
        with patch.object(installation, "_validate_layout"):
            self.assertIn("python_error", installation.status()["previous"])
            with self.assertRaisesRegex(bootstrap.InstallationError, "managed Python"):
                bootstrap.select(self.ctx, previous=True)
            for action in (installation.rollback, lambda: self.apply("0.4.0")):
                with self.assertRaisesRegex(ConfigError, "managed Python"):
                    action()
            self.link_interpreter(previous, target)
            (previous / "pyvenv.cfg").write_text(f"home = {other.parent}\n")
            self.assertIn("python_error", installation.status()["previous"])
            self.link_interpreter(previous, target)
            self.link_interpreter(current, other)
            self.assertFalse(installation.status()["supported"])
            with self.assertRaisesRegex(ConfigError, "managed Python"):
                self.apply("0.5.0")
            with self.assertRaisesRegex(bootstrap.InstallationError, "managed Python"):
                bootstrap.select(self.ctx)
            _, generation, lease = bootstrap.select(self.ctx, previous=True)
            os.close(lease)
            self.assertEqual(installation.rollback()["current"]["generation"], generation)
            self.assertTrue(installation.status()["supported"])
            self.assertIn("python_error", installation.status()["previous"])

    def test_failed_release_or_lease_sync_preserves_the_original_pair(self):
        from richi_launcher import installation_files
        with self.transition():
            before = self.state()
            leases = self.root / "leases"
            original = set(leases.iterdir())
            for directory in (self.root / "versions", leases, self.root):
                def fail(path):
                    if Path(path) == directory:
                        raise OSError("directory sync failed")
                with patch.object(installation_files, "sync_directory", side_effect=fail):
                    with self.assertRaisesRegex(ConfigError, "directory sync failed"):
                        self.apply("0.4.0")
                self.assertEqual(self.state(), before)
                self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))
                self.assertEqual(set(leases.iterdir()), original)

    def test_failed_registration_preserves_collisions_and_replaced_lease(self):
        from richi_launcher import installation_files
        leases = self.root / "leases"
        leases.mkdir(parents=True)
        existing = leases / "previous.lock"
        existing.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            with installation._register_leases(self.ctx, ["new", "previous"]):
                self.fail("overwrote a previous lease")
        self.assertEqual(list(leases.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"keep")

        def fail(path):
            (leases / "new.lock").unlink()
            (leases / "new.lock").write_bytes(b"other")
            raise OSError("sync")
        with patch.object(installation_files, "sync_directory", side_effect=fail):
            with self.assertRaisesRegex(OSError, "sync"):
                with installation._register_leases(self.ctx, ["new", "backup"]):
                    self.fail("published before syncing the leases")
        self.assertEqual((leases / "new.lock").read_bytes(), b"other")
        self.assertFalse((leases / "backup.lock").exists())

    def test_failed_publication_preserves_in_use_and_modified_leases(self):
        import fcntl
        leases = self.root / "leases"
        reader = None
        try:
            with self.assertRaisesRegex(ConfigError, "activation failed"):
                with installation._register_leases(self.ctx, ["held", "edited", "unused"]):
                    reader = os.open(leases / "held.lock", os.O_RDONLY)
                    fcntl.flock(reader, fcntl.LOCK_SH)
                    (leases / "edited.lock").write_bytes(b"keep")
                    raise ConfigError("activation failed")
            self.assertTrue((leases / "held.lock").exists())
            self.assertEqual((leases / "edited.lock").read_bytes(), b"keep")
            self.assertFalse((leases / "unused.lock").exists())
        finally:
            if reader is not None:
                os.close(reader)

    def test_rejected_switch_removes_only_unpublished_lease_files(self):
        from richi_launcher import agent_setup
        with self.transition():
            before = self.state()
            directory = self.root / "leases"
            original = {p: p.stat().st_ino for p in directory.iterdir()}
            def reject(ctx, state):
                self.assertEqual(len(set(directory.iterdir()) - original.keys()), 2)
                raise ConfigError("local edits")
            with patch.object(agent_setup, "activation_operations", side_effect=reject):
                with self.assertRaisesRegex(ConfigError, "local edits"):
                    self.apply("0.4.0")
            self.assertEqual(self.state(), before)
            self.assertEqual({p: p.stat().st_ino for p in directory.iterdir()}, original)
            self.assertEqual(self.apply("0.4.0")["status"], "updated")

    def test_failure_after_switch_keeps_published_leases(self):
        with self.transition():
            write = installation._atomic_json
            def fail(path, data):
                write(path, data)
                if path.name == "state.json":
                    raise OSError("fsync after publish")
            with patch.object(installation, "_atomic_json", side_effect=fail):
                with self.assertRaisesRegex(ConfigError, "fsync after publish"):
                    self.apply("0.4.0")
            for previous, version in ((False, "0.4.0"), (True, "0.3.0")):
                record, _, descriptor = bootstrap.select(self.ctx, previous=previous)
                os.close(descriptor)
                self.assertEqual(record["version"], version)

    def test_refuses_shared_or_editable_environment_without_creating_state(self):
        extra = self.site / "unrelated-1.dist-info"
        extra.mkdir()
        (extra / "METADATA").write_text("Name: unrelated\nVersion: 1\n")
        self.assertFalse(installation.status()["supported"])
        with self.assertRaisesRegex(ConfigError, "dedicated"):
            installation.apply_release(self.release("0.2.0"))
        self.assertFalse(self.root.exists())
        (extra / "METADATA").unlink()
        extra.rmdir()
        # Model the next package operation on a later directory timestamp, so
        # importlib.metadata also notices the removal on coarse Linux filesystems.
        stamp = self.site.stat()
        os.utime(self.site, ns=(stamp.st_atime_ns,stamp.st_mtime_ns+1_000_000_000))
        (self.site / "richi-0.1.0.dist-info" / "direct_url.json").write_text(json.dumps({"dir_info": {"editable": True}}))
        with self.assertRaisesRegex(ConfigError, "editable"):
            installation.apply_release(self.release("0.2.0"))

    def test_background_compare_and_swap_and_busy_never_stage(self):
        release = self.release("0.2.0")
        with patch.object(installation, "_stage") as stage:
            result = installation.apply_release(release, expected_generation="not-current")
            self.assertEqual(result["status"], "superseded")
            with installation._locked(self.ctx):
                result = installation.apply_release(release, blocking=False)
            self.assertEqual(result["status"], "busy")
            result = installation.apply_release(release, before_apply=lambda: False)
            self.assertEqual(result["status"], "cancelled")
            stage.assert_not_called()
        self.assertFalse((self.root / "state.json").exists())

    def test_cancel_staged_background_candidate_preserves_current(self):
        first = self.apply("0.2.0")
        before = (self.root / "state.json").read_bytes()
        @contextmanager
        def denied():
            yield False
        result = installation.apply_release(self.release("0.3.0"),
                  expected_generation=first["current"]["generation"], activation_guard=denied)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.assertEqual(list((self.root / "versions").iterdir()), [Path(first["current"]["prefix"])])

    def test_background_release_requires_auto_capability_before_activation(self):
        with patch.object(installation, "_run", side_effect=ConfigError("Automatic release self-check failed")):
            with self.assertRaisesRegex(ConfigError, "Automatic release self-check"):
                installation.apply_release(self.release("0.2.0"), require_auto=True)
        self.assertFalse((self.root / "state.json").exists())
        self.assertEqual(list((self.root / "versions").iterdir()), [])

    def test_background_rejects_legacy_auto_runtime_before_activation(self):
        # The old runtime exposes every auto command but has no separate
        # installation consent. Run the actual candidate probe against it.
        staged = {}
        def legacy_stage(ctx, generation, wheel, manifest):
            record = self._stage(ctx, generation, wheel, manifest)
            site = Path(record["site"])
            (site / "richi_launcher" / "auto_update.py").write_text(
                "def run(): pass\ndef status(): pass\ndef enable(): pass\ndef disable(): pass\n")
            (site / "richi_launcher" / "update.py").write_text("def command(argv): pass\n")
            staged["site"] = site
            return record
        original_run = installation._run
        def run_probe(command, label):
            code = "import sys; sys.path.insert(0, " + repr(str(staged["site"])) + "); " + command[-1]
            return original_run([sys.executable, "-I", "-B", "-c", code], label)
        with patch.object(installation, "_stage", side_effect=legacy_stage), \
                patch.object(installation, "_run", side_effect=run_probe):
            with self.assertRaisesRegex(ConfigError, "Automatic release self-check"):
                installation.apply_release(self.release("0.2.0"), require_auto=True)
        self.assertFalse((self.root / "state.json").exists())
        self.assertEqual(list((self.root / "versions").iterdir()), [])

    def test_activation_stays_inside_guard_and_rollback_pauses_first(self):
        guarded = []
        @contextmanager
        def guard():
            guarded.append(True)
            try:
                yield True
            finally:
                guarded.pop()
        activate = installation._activate
        def checked_activate(ctx, state, action):
            self.assertEqual(guarded, [True])
            return activate(ctx, state, action)
        with patch.object(installation, "_activate", side_effect=checked_activate):
            installation.apply_release(self.release("0.2.0"), activation_guard=guard)
        before = self.state()["current"]
        def paused(ctx, generation):
            self.assertEqual(self.state()["current"], before)
            self.assertEqual(generation, "seed")
        with patch("richi_launcher.auto_update.pause_for_rollback", side_effect=paused) as pause:
            self.assertEqual(installation.rollback()["current"]["generation"], "seed")
            pause.assert_called_once()

    def test_same_version_seed_can_be_replaced_then_verified_version_is_noop(self):
        first = self.apply("0.1.0")
        self.assertEqual(first["status"], "updated")
        self.assertEqual(first["previous"]["generation"], "seed")
        with patch("richi_launcher.releases.download_wheel") as download:
            second = self.apply("0.1.0")
            download.assert_not_called()
        self.assertEqual(second["status"], "already_current")
        self.assertEqual(second["current"], first["current"])

    def test_failed_selfcheck_preserves_current_and_removes_candidate(self):
        first = self.apply("0.2.0")
        before = (self.root / "state.json").read_bytes()
        stage = self._stage
        def fail(*args):
            stage(*args)
            raise ConfigError("Release self-check disagrees with manifest")
        with patch.object(installation, "_stage", side_effect=fail):
            with self.assertRaisesRegex(ConfigError, "self-check"):
                self.apply("0.3.0")
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.assertEqual(list((self.root / "versions").iterdir()), [Path(first["current"]["prefix"])])

    def test_incompatible_protocol_or_schema_never_creates_state(self):
        # Protocol-1 manifests must declare exactly [1, 2], as 1.0.1 requires.
        for key, value in (("updater_protocol", 2), ("database_schemas", [1, 2, 3]), ("database_schemas", [2, 3]),
                           ("database_schemas", [1]), ("database_schemas", [1, True]), ("map_schema", 3),
                           ("python_min", [99, 0])):
            with self.subTest(key=key):
                release = self.release("0.2.0")
                release["manifest"][key] = value
                with self.assertRaises(ConfigError):
                    installation.apply_release(release)
                self.assertFalse(self.root.exists())

    def test_failed_rollback_activation_restores_the_auto_install_pause(self):
        self.apply("0.2.0")
        before = (self.root / "state.json").read_bytes()
        restore = mock.Mock()
        with patch("richi_launcher.auto_update.pause_for_rollback", return_value=restore) as pause, \
                patch.object(installation, "_activate", side_effect=ConfigError("activation failed")):
            with self.assertRaisesRegex(ConfigError, "activation failed"):
                installation.rollback()
        pause.assert_called_once()
        restore.assert_called_once_with()
        self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_newer_protocol_message_points_to_the_upgrade_docs(self):
        release = self.release("0.2.0")
        release["manifest"]["updater_protocol"] = 2
        with self.assertRaisesRegex(ConfigError, "updater-protocols"):
            installation.apply_release(release)

    def test_downgrade_refused_and_rollback_swaps_existing_generations(self):
        first = self.apply("0.2.0")
        with self.assertRaisesRegex(ConfigError, "downgrade"):
            self.apply("0.1.0")
        result = installation.rollback()
        self.assertEqual(result["current"]["generation"], "seed")
        self.assertEqual(result["previous"], first["current"])
        again = installation.rollback()
        self.assertEqual(again["current"], first["current"])

    def test_schema_support_cannot_shrink_on_update_or_rollback(self):
        self.package_schemas = [1, 2, 3]
        installed = installation.apply_release(self.release("0.2.0"))
        self.assertEqual(installed["current"]["database_schemas"], [1, 2, 3])
        before = (self.root / "state.json").read_bytes()
        with patch("sqlite3.connect", side_effect=AssertionError("Do not inspect knowledge stores")), \
                patch("richi_launcher.auto_update.pause_for_rollback") as pause:
            with self.assertRaisesRegex(bootstrap.InstallationError, "drops database schema support for 3"):
                bootstrap.select(self.ctx, previous=True)
            with self.assertRaisesRegex(ConfigError, "drops database schema support for 3"):
                installation.rollback()
            pause.assert_not_called()
            # Support is known after the self-check; the staged candidate is removed.
            self.package_schemas = [1, 2]
            versions = set((self.root / "versions").iterdir())
            with self.assertRaisesRegex(ConfigError, "drops database schema support for 3"):
                installation.apply_release(self.release("0.3.0"))
            self.assertEqual(set((self.root / "versions").iterdir()), versions)
        self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_later_schemas_install_directly_without_a_bridge_release(self):
        # Manifests stay [1, 2]; each release's own support is recorded, so one
        # update can skip any number of versions and schemas.
        for version, schemas in (("0.2.0", [1, 2]), ("0.3.0", [1, 2, 3]), ("0.5.0", [1, 2, 3, 4, 5])):
            self.package_schemas = schemas
            with patch.object(installation, "_validate_layout"):
                installed = installation.apply_release(self.release(version))
            self.assertEqual(installed["current"]["database_schemas"], schemas)
        self.assertTrue(installation.assess_release(self.release("0.9.0")["manifest"], installed["current"])["can_apply"])

    def test_same_schema_rollback_recovers_corrupt_current_using_recorded_support(self):
        self.package_schemas = [1, 2, 3]
        for version in ("0.2.0", "0.3.0"):
            installed = installation.apply_release(self.release(version))
        current = Path(installed["current"]["site"])
        (current / "richi" / "memory.py").write_text("this module cannot be parsed or imported !!!")
        (current / "richi_launcher" / "cli.py").write_text("raise RuntimeError('broken')")
        record, generation, descriptor = bootstrap.select(self.ctx, previous=True)
        try:
            self.assertEqual(record["version"], "0.2.0")
        finally:
            os.close(descriptor)
        with patch.object(installation, "_validate_layout"), \
                patch("sqlite3.connect", side_effect=AssertionError("Do not inspect knowledge stores")):
            result = installation.rollback()
        self.assertEqual(result["current"]["generation"], generation)

    def test_legacy_generation_capabilities_are_read_without_imports(self):
        record = {"site": str(self.site)}
        self.assertEqual(bootstrap.generation_schemas(record), [1, 2])
        module = self.site / "richi" / "memory.py"
        module.write_text("VERSION = 3\nraise RuntimeError('must not import')\n")
        self.assertEqual(bootstrap.generation_schemas(record), [1, 2, 3])
        # From 1.1.0 VERSION is frozen at 2 and SCHEMA is the storage schema.
        module.write_text("SCHEMA = 3\nVERSION = 2\nraise RuntimeError('must not import')\n")
        self.assertEqual(bootstrap.generation_schemas(record), [1, 2, 3])
        module.write_text("broken legacy source !!!")
        self.assertEqual(bootstrap.generation_schemas(record), [1, 2])
        self.assertEqual(bootstrap.generation_schemas(dict(record, database_schemas=[1, 2, 3])), [1, 2, 3])

    def test_verified_same_version_cannot_be_replaced_by_different_wheel(self):
        first = self.apply("0.2.0")
        before = (self.root / "state.json").read_bytes()
        changed = self.release("0.2.0")
        changed["manifest"]["wheel"]["sha256"] = "f" * 64
        with patch("richi_launcher.releases.download_wheel") as download:
            with self.assertRaisesRegex(ConfigError, "differs from the verified"):
                installation.apply_release(changed)
            download.assert_not_called()
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.assertEqual(self.state()["current"], first["current"]["generation"])

    def test_interrupted_seed_pruning_preserves_permanent_module_entry(self):
        self.apply("0.2.0")
        remove = installation.shutil.rmtree
        def interrupted(path, *args, **kwargs):
            if Path(path) == self.site / "richi_launcher":
                raise OSError("simulated interrupted seed cleanup")
            return remove(path, *args, **kwargs)
        with patch.object(installation.shutil, "rmtree", side_effect=interrupted):
            result = self.apply("0.3.0")
        self.assertTrue(result["cleanup"]["failures"])
        self.assertEqual(result["current"]["version"], "0.3.0")
        module = self.site / "richi" / "__main__.py"
        self.assertEqual(module.read_text(), "from richi_bootstrap import main\nraise SystemExit(main())\n")
        with patch.object(installation, "_validate_layout"):
            retried = installation.cleanup()
        self.assertEqual(retried["cleanup"]["failures"], [])
        self.assertEqual(list((self.site / "richi").iterdir()), [module])

    def test_seed_retired_only_after_lease_ends_and_bootstrap_is_preserved(self):
        _, generation, descriptor = bootstrap.select(self.ctx)
        self.assertEqual(generation, "seed")
        self.assertTrue(os.get_inheritable(descriptor))
        try:
            self.apply("0.2.0")
            result = self.apply("0.3.0")
            self.assertIn("seed", result["cleanup"]["deferred"])
            self.assertTrue((self.site / "richi" / "memory.py").is_file())
            self.assertTrue((self.site / "richi_launcher" / "cli.py").is_file())
        finally:
            os.close(descriptor)
        result = installation.cleanup()
        self.assertIn("seed", result["cleanup"]["removed"])
        self.assertFalse((self.site / "richi" / "memory.py").exists())
        self.assertFalse((self.site / "richi_launcher").exists())
        self.assertTrue((self.site / "richi" / "__main__.py").is_file())
        self.assertTrue((self.site / "richi_bootstrap.py").is_file())
        self.assertTrue((self.site / "richi-0.1.0.dist-info").is_dir())
        self.assertTrue((self.prefix / "bin" / "python").is_file())

    def test_leased_release_is_deferred_then_removed_without_touching_other_files(self):
        first = self.apply("0.2.0")
        _, generation, descriptor = bootstrap.select(self.ctx)
        self.assertEqual(generation, first["current"]["generation"])
        outside = self.base / "unrelated"
        outside.mkdir()
        (outside / "keep").write_text("do not touch")
        (self.root / "versions" / "unknown").symlink_to(outside)
        try:
            self.apply("0.3.0")
            third = self.apply("0.4.0")
            self.assertIn(generation, third["cleanup"]["deferred"])
            self.assertTrue(Path(first["current"]["prefix"]).is_dir())
        finally:
            os.close(descriptor)
        with patch.object(installation, "_validate_layout"):
            result = installation.cleanup()
        self.assertIn(generation, result["cleanup"]["removed"])
        self.assertFalse(Path(first["current"]["prefix"]).exists())
        self.assertEqual((outside / "keep").read_text(), "do not touch")
        self.assertEqual(len(result["retired"]), 0)
        self.assertEqual(len([p for p in (self.root / "versions").iterdir() if not p.is_symlink()]), 2)

    def test_inherited_lease_survives_parent_close(self):
        first = self.apply("0.2.0")
        _, generation, descriptor = bootstrap.select(self.ctx)
        child = subprocess.Popen([sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.readline()"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, pass_fds=(descriptor,))
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            os.close(descriptor)
            descriptor = None
            self.apply("0.3.0")
            result = self.apply("0.4.0")
            self.assertIn(generation, result["cleanup"]["deferred"])
            self.assertTrue(Path(first["current"]["prefix"]).is_dir())
        finally:
            if descriptor is not None:
                os.close(descriptor)
            child.communicate("done\n", timeout=10)
        with patch.object(installation, "_validate_layout"):
            self.assertIn(generation, installation.cleanup()["cleanup"]["removed"])

    def test_tampered_generation_paths_and_owner_markers_are_never_deleted(self):
        first = self.apply("0.2.0")
        self.apply("0.3.0")
        marker = Path(first["current"]["prefix"]) / bootstrap.OWNER_FILE
        marker.write_text("{}")
        result = self.apply("0.4.0")
        self.assertTrue(result["cleanup"]["failures"])
        self.assertTrue(Path(first["current"]["prefix"]).is_dir())
        state = self.state()
        state["generations"][state["previous"]]["prefix"] = str(self.base)
        installation._atomic_json(self.root / "state.json", state)
        with self.assertRaisesRegex(bootstrap.InstallationError, "ownership"):
            bootstrap.read_state(self.ctx)

    def test_cleanup_recovers_owned_interrupted_staging_only(self):
        self.apply("0.2.0")
        orphan = "v0.3.0-interrupted"
        self._stage(self.ctx, orphan, None, self.release("0.3.0")["manifest"])
        unknown = self.root / "versions" / "not-owned"
        unknown.mkdir()
        result = installation.cleanup()
        self.assertIn(orphan, result["cleanup"]["removed"])
        self.assertTrue(unknown.is_dir())

    def test_select_state_and_first_run_make_no_files(self):
        before = set(self.base.rglob("*"))
        _, _, descriptor = bootstrap.select(self.ctx)
        os.close(descriptor)
        self.assertEqual(set(self.base.rglob("*")), before)
        self.apply("0.2.0")
        before = set(self.base.rglob("*"))
        record, generation, descriptor = bootstrap.select(self.ctx)
        os.close(descriptor)
        self.assertEqual(record["version"], "0.2.0")
        self.assertEqual(generation, self.state()["current"])
        self.assertEqual(set(self.base.rglob("*")), before)

    def test_bootstrap_rollback_does_not_import_corrupted_current_launcher(self):
        first = self.apply("0.2.0")
        current_site = Path(first["current"]["site"])
        (current_site / "richi_launcher" / "cli.py").unlink()
        with self.assertRaisesRegex(bootstrap.InstallationError, "missing"):
            bootstrap.select(self.ctx)
        with patch.object(bootstrap, "context", return_value=self.ctx), \
                patch.object(bootstrap.os, "execve", side_effect=RuntimeError("exec captured")) as execute, \
                patch.dict(os.environ):
            try:
                with self.assertRaisesRegex(RuntimeError, "exec captured"):
                    bootstrap.main(["update", "rollback"])
                self.assertEqual(execute.call_args[0][0], str(self.prefix / "bin" / "python"))
                self.assertEqual(execute.call_args[0][1][-2:], ["update", "rollback"])
                self.assertEqual(os.environ[bootstrap.GENERATION_ENV], "seed")
            finally:
                for descriptor in bootstrap.lease_fds():
                    os.close(descriptor)

    def test_first_rollback_after_interrupted_switch_selects_old_seed_site(self):
        current = self.apply("0.2.0")["current"]
        (Path(current["site"]) / "richi_launcher/cli.py").unlink()
        interrupted = dict(self.ctx, site=str(self.prefix / "lib/python3.15/site-packages"))
        with patch.object(bootstrap, "context", return_value=interrupted), \
                patch.object(sys, "prefix", str(self.prefix)), patch.dict(os.environ), \
                patch.object(bootstrap.os, "execve", side_effect=RuntimeError("captured")) as execute:
            try:
                with self.assertRaisesRegex(RuntimeError, "captured"):
                    bootstrap.main(["update", "rollback"])
                command = execute.call_args.args[1]
                self.assertIn("sys.path.insert", command[4])
                self.assertEqual(command[5:], [str(self.site), "update", "rollback"])
                self.assertEqual(os.environ[bootstrap.GENERATION_ENV], "seed")
            finally:
                for descriptor in bootstrap.lease_fds():
                    os.close(descriptor)

    def test_bootstrap_recovery_accepts_chat_prefix_without_reading_registry(self):
        self.assertTrue(bootstrap._rollback_requested(["update", "rollback"]))
        self.assertTrue(bootstrap._rollback_requested(["--chat", "missing", "update", "rollback"]))
        self.assertTrue(bootstrap._rollback_requested(["--chat=missing", "update", "rollback"]))
        self.assertFalse(bootstrap._rollback_requested(["--workspace", "other", "update", "rollback"]))
        self.assertFalse(bootstrap._rollback_requested(["update", "apply"]))

    @contextmanager
    def transition(self, *, changed=False):
        from richi_launcher import runtime_transition, seed_switch
        first = self.apply("0.2.0")
        second = self.apply("0.3.0")
        target = self.root / "runtimes/private/bin/python3.15"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"fixture")
        def stage(ctx, name, wheel, manifest, *, interpreter):
            self.assertEqual(interpreter, target)
            record = self._stage(ctx, name, wheel, manifest)
            self.link_interpreter(Path(record["prefix"]), interpreter)
            return record
        def release(version):
            self.assertIn(version, ("0.2.0", "0.3.0"))
            result = self.release(version)
            if changed:
                result["manifest"]["wheel"]["sha256"] = "0" * 64
            return result
        with patch("richi_launcher.managed_runtime.expected", return_value=target), \
                patch.object(seed_switch, "eligible", return_value=True), \
                patch.object(runtime_transition, "provision", return_value=target), \
                patch.object(seed_switch, "operations", return_value=[]), \
                patch("richi_launcher.releases.fetch_release", side_effect=release), \
                patch.object(installation, "_stage", side_effect=stage):
            yield first, second, target

    @contextmanager
    def scheduled_switch(self):
        """Keep the real policy, journal, activation and recovery on one disk."""
        from richi_launcher import auto_update, releases, seed_switch, setup_files, update_scheduler
        with self.transition() as (_, _, target):
            link = setup_files.change(self.prefix / "bin/python", {"kind": "link", "target": str(target)})
            config = setup_files.change(self.prefix / "pyvenv.cfg", setup_files.file_value(
                f"home = {target.parent}\ninclude-system-site-packages = false\n".encode()))
            def fetch(version=None):
                if version is not None:
                    return self.release(version)
                candidate = self.release("0.4.0")
                candidate["manifest"]["wheel"]["sha256"] = "a" * 64
                return candidate
            with patch.object(installation, "_validate_layout"), patch.object(installation, "_run"), \
                    patch.object(update_scheduler, "install"), patch.object(update_scheduler, "status", return_value={}), \
                    patch.object(bootstrap, "context", return_value=self.ctx), \
                    patch.object(releases, "fetch_release", side_effect=fetch), \
                    patch.object(seed_switch, "operations", return_value=[config, link]):
                auto_update.enable(auto_install=True)
                yield auto_update

    def test_new_tick_recovers_interrupted_manual_switch_only_with_consent(self):
        from richi_launcher import setup_files
        with self.scheduled_switch() as auto:
            config = self.prefix / "pyvenv.cfg"
            original = config.read_bytes()
            change = setup_files.change(config, setup_files.file_value(b"half switched"))
            setup_files.begin(self.ctx, [change], generation="uncommitted")
            auto.enable(auto_install=False)
            self.assertEqual(auto.run()["status"], "update_available")
            self.assertEqual(config.read_bytes(), b"half switched")
            auto.enable(auto_install=True)
            self.assertEqual(auto.run()["status"], "interrupted_check")
            self.assertEqual(config.read_bytes(), original)
            self.assertFalse(installation.files_pending(self.ctx))
            self.assertIsNone(auto.status()["quarantine"])

    def test_automatic_apply_defers_a_new_journal_to_policy_locked_recovery(self):
        from richi_launcher import setup_files
        with self.scheduled_switch():
            config = self.prefix / "pyvenv.cfg"
            change = setup_files.change(config, setup_files.file_value(b"half switched"))
            setup_files.begin(self.ctx, [change], generation="uncommitted")
            result = installation.apply_release(self.release("0.4.0"), require_auto=True,
                                                before_apply=lambda: False)
            self.assertEqual(result["status"], "busy")
            self.assertTrue(installation.files_pending(self.ctx))
            self.assertEqual(config.read_bytes(), b"half switched")

    def test_busy_cache_during_provisioning_retries_without_quarantine(self):
        from richi_launcher import runtime_transition
        with self.scheduled_switch() as auto:
            before = self.state()
            runtime_transition.provision.side_effect = installation._InstallationBusy("cache busy")
            self.assertEqual(auto.run()["status"], "busy")
            self.assertIsNone(auto.status()["quarantine"])
            installation._stage.assert_not_called()
            self.assertEqual(self.state(), before)
            runtime_transition.provision.side_effect = None
            with patch.object(auto, "_now", return_value=auto.status()["next_due"]):
                self.assertEqual(auto.run()["status"], "updated")

    def test_unpublished_environment_sync_retries_without_changing_the_pair(self):
        with self.scheduled_switch() as auto:
            before = self.state()
            with patch("richi_launcher.installation_files.sync_environment", side_effect=OSError("disk full")):
                result = auto.run()
            self.assertEqual(result["status"], "check_failed")
            self.assertIsNone(auto.status()["quarantine"])
            self.assertIsNone(auto.status()["in_progress"])
            self.assertEqual(self.state(), before)
            with patch.object(auto, "_now", return_value=result["next_due"]):
                self.assertEqual(auto.run()["status"], "updated")

    def test_revoke_during_provisioning_stops_before_staging(self):
        from richi_launcher import runtime_transition, update_scheduler
        with self.scheduled_switch() as auto, patch.object(update_scheduler, "remove"):
            before = self.state()
            target = runtime_transition.provision.return_value
            def revoke(ctx):
                auto.disable()
                return target
            runtime_transition.provision.side_effect = revoke
            self.assertEqual(auto.run()["status"], "cancelled")
            installation._stage.assert_not_called()
            self.assertEqual(self.state(), before)
            self.assertFalse(auto.status()["auto_install"])
            self.assertIsNone(auto.status()["quarantine"])

    def test_failed_precommit_journal_writes_retry_without_quarantining(self):
        from richi_launcher import releases
        with self.scheduled_switch() as auto:
            before = self.state()
            write = auto._write
            for prepared, after_replace in ((False, False), (False, True), (True, False), (True, True)):
                releases.download_wheel.reset_mock()
                def fail(ctx, name, state):
                    attempt = state.get("in_progress") or {}
                    if (name == "auto-state.json" and attempt.get("phase") == "applying"
                            and bool(attempt.get("target_generation")) == prepared):
                        if after_replace:
                            write(ctx, name, state)
                        raise OSError("journal sync failed")
                    write(ctx, name, state)
                with patch.object(auto, "_now", return_value=auto.status()["next_due"]), \
                        patch.object(auto, "_write", side_effect=fail):
                    result = auto.run()
                self.assertEqual(result["status"], "check_failed")
                self.assertIn("journal sync failed", result["error"])
                self.assertIsNone(auto.status()["quarantine"])
                self.assertIsNone(auto.status()["in_progress"])
                self.assertEqual(releases.download_wheel.call_count, 2 if prepared else 0)
                self.assertEqual(self.state(), before)
                self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))
            with patch.object(auto, "_now", return_value=auto.status()["next_due"]):
                self.assertEqual(auto.run()["status"], "updated")

    def test_prepared_switch_retries_local_io_before_pointer_commit(self):
        with self.scheduled_switch() as auto:
            before = self.state()
            write = installation._atomic_json
            for name, replaced in (("setup-pending.json", False), ("setup-pending.json", True),
                                   ("state.json", False)):
                def fail(path, value):
                    if path == self.root / name:
                        if replaced:
                            write(path, value)
                        raise OSError("activation write failed")
                    write(path, value)
                with self.subTest(name=name, replaced=replaced), \
                        patch.object(auto, "_now", return_value=auto.status()["next_due"]), \
                        patch.object(installation, "_atomic_json", side_effect=fail):
                    result = auto.run()
                    self.assertEqual(result["status"], "interrupted_check")
                    self.assertIsNone(auto.status()["quarantine"])
                    self.assertIsNone(auto.status()["in_progress"])
                    self.assertFalse(installation.files_pending(self.ctx))
                    self.assertEqual(self.state(), before)
                    self.assertFalse((self.prefix / "bin/python").is_symlink())
            with patch.object(auto, "_now", return_value=auto.status()["next_due"]):
                self.assertEqual(auto.run()["status"], "updated")

    def test_prepared_switch_still_rejects_invalid_plans(self):
        from richi_launcher import setup_files
        with self.scheduled_switch() as auto:
            before = self.state()
            with patch.object(setup_files, "begin", side_effect=ConfigError("plan changed")):
                self.assertEqual(auto.run()["status"], "candidate_failed")
            self.assertEqual(self.state(), before)
            self.assertEqual(auto.status()["quarantine"]["version"], "0.4.0")

    def test_prepared_switch_recovers_committed_generation_after_non_io_failure(self):
        from richi_launcher import setup_files
        with self.scheduled_switch() as auto:
            with patch.object(setup_files, "finish", side_effect=ConfigError("finish interrupted")):
                self.assertEqual(auto.run()["status"], "recovered_updated")
            self.assertFalse(installation.files_pending(self.ctx))
            self.assertIsNone(auto.status()["quarantine"])
            self.assertEqual(auto._state(self.ctx)["approved_generation"], self.state()["current"])

    def test_approval_error_after_pointer_commit_recovers_the_selected_pair(self):
        with self.scheduled_switch() as auto:
            write = auto._write
            failed = False
            def fail_once(ctx, name, state):
                nonlocal failed
                attempt = state.get("in_progress") or {}
                if (not failed and name == "auto-state.json" and attempt.get("target_generation")
                        and attempt["target_generation"] == state.get("approved_generation")):
                    failed = True
                    raise OSError("approval sync failed")
                write(ctx, name, state)
            with patch.object(auto, "_write", side_effect=fail_once):
                self.assertEqual(auto.run()["status"], "recovered_updated")
            state = self.state()
            self.assertEqual(state["generations"][state["current"]]["version"], "0.4.0")
            self.assertEqual(auto._state(self.ctx)["approved_generation"], state["current"])
            self.assertIsNone(auto.status()["quarantine"])
            self.assertIsNone(auto.status()["in_progress"])
            self.assertEqual(installation._stage.call_count, 2)

    def test_interrupted_provision_without_previous_retries_before_staging(self):
        from richi_launcher import releases, runtime_transition
        with self.scheduled_switch() as auto:
            before = dict(self.state(), previous=None)
            installation._atomic_json(self.root / "state.json", before)
            releases.download_wheel.reset_mock()
            runtime_transition.provision.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                auto.run()
            self.assertEqual(auto.run()["status"], "interrupted_check")
            self.assertIsNone(auto.status()["quarantine"])
            self.assertEqual(self.state(), before)
            releases.download_wheel.assert_not_called()
            runtime_transition.provision.side_effect = None
            with patch.object(auto, "_now", return_value=auto.status()["next_due"]):
                self.assertEqual(auto.run()["status"], "updated")
            self.assertEqual(installation.status()["previous"]["version"], "0.3.0")

    def test_disable_while_verifying_cached_python_skips_wheel_download(self):
        from richi_launcher import releases, runtime_transition, update_scheduler
        with self.scheduled_switch() as auto, patch.object(update_scheduler, "remove"):
            target = runtime_transition.provision.return_value
            before = dict(self.state(), managed_python=str(target))
            for key in ("current", "previous"):
                self.link_interpreter(Path(before["generations"][before[key]]["prefix"]), target)
            self.link_interpreter(self.prefix, target)
            installation._atomic_json(self.root / "state.json", before)
            releases.download_wheel.reset_mock()
            def disable(ctx):
                auto.disable()
                return target
            runtime_transition.provision.side_effect = disable
            self.assertEqual(auto.run()["status"], "cancelled")
            runtime_transition.provision.assert_called_once()
            releases.download_wheel.assert_not_called()
            installation._stage.assert_not_called()
            self.assertEqual(self.state(), before)
            self.assertFalse(auto.status()["enabled"])

    def test_revoke_while_staging_stops_before_backup_lookup(self):
        from richi_launcher import releases, update_scheduler
        with self.scheduled_switch() as auto, patch.object(update_scheduler, "remove"):
            before = self.state()
            stage = installation._stage.side_effect
            def revoke(*args, **kwargs):
                record = stage(*args, **kwargs)
                auto.disable()
                return record
            installation._stage.side_effect = revoke
            self.assertEqual(auto.run()["status"], "cancelled")
            releases.fetch_release.assert_called_once_with()
            self.assertEqual(installation._stage.call_count, 1)
            installation._run.assert_not_called()
            self.assertEqual(self.state(), before)
            self.assertIsNone(auto.status()["quarantine"])

    def test_revoke_during_backup_lookup_stops_before_backup_download(self):
        from richi_launcher import releases, update_scheduler
        with self.scheduled_switch() as auto, patch.object(update_scheduler, "remove"):
            before = self.state()
            fetch = releases.fetch_release.side_effect
            def revoke(version=None):
                if version:
                    auto.disable()
                return fetch(version)
            releases.fetch_release.side_effect = revoke
            self.assertEqual(auto.run()["status"], "cancelled")
            self.assertEqual(releases.fetch_release.call_count, 2)
            self.assertEqual(installation._stage.call_count, 1)
            installation._run.assert_not_called()
            self.assertEqual(self.state(), before)
            self.assertIsNone(auto.status()["quarantine"])

    def test_revoke_after_both_stages_blocks_real_pointer_commit(self):
        from richi_launcher import update_scheduler
        with self.scheduled_switch() as auto, patch.object(update_scheduler, "remove"):
            before = self.state()
            def revoke(command, label):
                self.assertEqual(label, "Automatic release self-check")
                self.assertEqual(installation._stage.call_count, 2)
                auto.disable()
            installation._run.side_effect = revoke
            self.assertEqual(auto.run()["status"], "cancelled")
            installation._run.assert_called_once()
            self.assertEqual(self.state(), before)
            self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))
            self.assertFalse(installation.files_pending(self.ctx))
            self.assertFalse(auto.status()["auto_install"])
            self.assertIsNone(auto.status()["quarantine"])

    def test_rate_limited_backup_preserves_both_versions_and_retries(self):
        import io
        from urllib.error import HTTPError
        from richi_launcher import releases
        fetch = releases.fetch_release
        with self.scheduled_switch() as auto:
            before = self.state()
            available = releases.fetch_release.side_effect
            def limit_backup(version=None):
                return fetch(version) if version else available()
            with patch.object(releases, "build_opener") as opener:
                url = releases._API + "tags/v0.3.0"
                opener.return_value.open.side_effect = HTTPError(
                    url, 403, "rate limited", {"Retry-After": "60"}, io.BytesIO())
                releases.fetch_release.side_effect = limit_backup
                failed = auto.run()
                self.assertEqual(failed["status"], "download_failed")
                self.assertIsNone(auto.status()["quarantine"])
                self.assertEqual(self.state(), before)
            releases.fetch_release.side_effect = available
            with patch.object(auto, "_now", return_value=failed["next_due"]):
                self.assertEqual(auto.run()["status"], "updated")

    def test_real_tick_quarantines_interruption_after_python_transfer(self):
        with self.scheduled_switch() as auto:
            before = self.state()
            with patch.object(installation, "_stage", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    auto.run()
            self.assertEqual(self.state(), before)
            self.assertEqual(auto.run()["status"], "interrupted_candidate")
            self.assertEqual(auto.status()["quarantine"]["version"], "0.4.0")

    def test_real_tick_recovers_exact_prepared_generation_on_commit_error(self):
        with self.scheduled_switch() as auto:
            write = installation._atomic_json
            def fail_after_replace(path, value):
                write(path, value)
                if path == self.root / "state.json":
                    attempt = auto._state(self.ctx)["in_progress"]
                    self.assertEqual(attempt.get("target_generation"), value["current"])
                    raise OSError("directory sync failed after replace")
            with patch.object(installation, "_atomic_json", side_effect=fail_after_replace):
                self.assertEqual(auto.run()["status"], "recovered_updated")
            state = self.state()
            self.assertEqual(state["managed_python"], str((self.prefix / "bin/python").resolve()))
            self.assertFalse((self.root / "setup-pending.json").exists())
            self.assertEqual(auto._state(self.ctx)["approved_generation"], state["current"])
            self.assertIsNone(auto._state(self.ctx)["in_progress"])
            self.assertIsNone(auto.status()["quarantine"])

    def test_update_on_private_python_restages_exact_rollback(self):
        with self.transition() as (_, second, target):
            result = self.apply("0.4.0")
            self.assertEqual(result["status"], "updated")
            self.assertEqual(result["managed_python"], str(target))
            self.assertEqual(result["previous"]["version"], "0.3.0")
            self.assertNotEqual(result["previous"]["generation"], second["current"]["generation"])
            self.assertEqual(result["previous"]["wheel_sha256"], second["current"]["wheel_sha256"])

    def test_same_wheel_replaces_both_environments_without_losing_previous(self):
        with self.transition() as (first, second, target):
            result = self.apply("0.3.0")
            self.assertEqual(result["status"], "updated")
            self.assertEqual(result["managed_python"], str(target))
            for key, original in (("current", second), ("previous", first)):
                self.assertEqual(result[key]["wheel_sha256"], original["current"]["wheel_sha256"])
                self.assertNotEqual(result[key]["generation"], original["current"]["generation"])
        with patch.object(installation, "_validate_layout"):
            self.assertEqual(installation.rollback()["current"]["version"], "0.2.0")

    def test_busy_seed_and_revoked_consent_do_not_publish_either_candidate(self):
        with self.transition():
            before = self.state()
            locks = set((self.root / "leases").iterdir())
            with open(before["seed_bootstrap"], "rb") as anchor:
                import fcntl
                fcntl.flock(anchor, fcntl.LOCK_SH)
                self.assertEqual(self.apply("0.4.0")["status"], "busy")
            self.assertEqual(set((self.root / "leases").iterdir()), locks)
            @contextmanager
            def denied():
                yield False
            with patch.object(installation, "_validate_layout"):
                result = installation.apply_release(self.release("0.4.0"), activation_guard=denied)
                self.assertEqual(result["status"], "cancelled")
                self.assertIsNone(result["managed_python"])
            self.assertEqual(self.state(), before)
            self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))

    def test_original_wheel_mismatch_preserves_both_active_versions(self):
        with self.transition(changed=True):
            before = self.state()
            with self.assertRaisesRegex(ConfigError, "original rollback wheel"):
                self.apply("0.4.0")
            self.assertEqual(self.state(), before)
            self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))

    def test_staged_rollback_must_use_the_private_python_home(self):
        with self.transition():
            before = self.state()
            stage = installation._stage.side_effect
            def wrong_home(ctx, name, wheel, manifest, **kwargs):
                record = stage(ctx, name, wheel, manifest, **kwargs)
                if record["version"] == "0.2.0":
                    (Path(record["prefix"]) / "pyvenv.cfg").write_text("home = /external/bin\n")
                return record
            with patch.object(installation, "_stage", side_effect=wrong_home):
                with self.assertRaisesRegex(ConfigError, "managed Python"):
                    self.apply("0.3.0")
            self.assertEqual(self.state(), before)
            self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))

    def test_rollback_rebuild_cannot_change_schema_support(self):
        with self.transition():
            before = self.state()
            stage = installation._stage.side_effect
            def different_schemas(ctx, name, wheel, manifest, **kwargs):
                record = stage(ctx, name, wheel, manifest, **kwargs)
                if record["version"] == "0.2.0":
                    record["database_schemas"] = [1, 2, 3]
                return record
            with patch.object(installation, "_stage", side_effect=different_schemas):
                with self.assertRaisesRegex(ConfigError, "schema support changed"):
                    self.apply("0.3.0")
            self.assertEqual(self.state(), before)
            self.assertEqual({p.name for p in (self.root / "versions").iterdir()}, set(before["generations"]))

    def test_interrupted_download_does_not_change_selected_generation(self):
        first = self.apply("0.2.0")
        before = (self.root / "state.json").read_bytes()
        with patch("richi_launcher.releases.download_wheel", side_effect=ConfigError("connection interrupted")):
            with self.assertRaisesRegex(ConfigError, "interrupted"):
                self.apply("0.3.0")
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.assertEqual(self.state()["current"], first["current"]["generation"])

    def test_staging_does_not_block_new_bootstrap_invocations(self):
        self.apply("0.2.0")
        staging = threading.Event()
        release = threading.Event()
        def paused_stage(*args):
            staging.set()
            if not release.wait(10):
                raise ConfigError("Test staging timed out")
            return self._stage(*args)
        code = ("import json,sys; sys.path.insert(0,sys.argv[1]); import richi_bootstrap as b; "
                "record,generation,fd=b.select(json.loads(sys.argv[2])); print(record['version'])")
        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(installation, "_stage", side_effect=paused_stage):
            future = executor.submit(self.apply, "0.3.0")
            try:
                self.assertTrue(staging.wait(5))
                result = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                                         str(Path(bootstrap.__file__).parent), json.dumps(self.ctx)],
                                        capture_output=True, text=True, timeout=3)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "0.2.0")
            finally:
                release.set()
            self.assertEqual(future.result(timeout=5)["status"], "updated")

    def test_post_replace_fsync_failure_never_deletes_activated_candidate(self):
        self.apply("0.2.0")
        write = installation._atomic_json
        def fail_after_replace(path, data):
            write(path, data)
            if path.name == "state.json":
                raise OSError("directory fsync failed after replace")
        with patch.object(installation, "_atomic_json", side_effect=fail_after_replace):
            with self.assertRaisesRegex(ConfigError, "fsync"):
                self.apply("0.3.0")
        state = self.state()
        record = state["generations"][state["current"]]
        self.assertEqual(record["version"], "0.3.0")
        self.assertTrue((Path(record["site"]) / "richi" / "memory.py").is_file())
        selected, _, descriptor = bootstrap.select(self.ctx)
        os.close(descriptor)
        self.assertEqual(selected["version"], "0.3.0")

    def test_pre_replace_failure_removes_unactivated_candidate(self):
        first = self.apply("0.2.0")
        before = (self.root / "state.json").read_bytes()
        leases = set((self.root / "leases").iterdir())
        write = installation._atomic_json
        def fail_before_replace(path, data):
            if path.name == "state.json":
                raise OSError("state write failed before replace")
            write(path, data)
        with patch.object(installation, "_atomic_json", side_effect=fail_before_replace):
            with self.assertRaisesRegex(ConfigError, "state write"):
                self.apply("0.3.0")
        self.assertEqual((self.root / "state.json").read_bytes(), before)
        self.assertEqual(list((self.root / "versions").iterdir()), [Path(first["current"]["prefix"])])
        self.assertEqual(set((self.root / "leases").iterdir()), leases)


class ReleaseCompilationTests(unittest.TestCase):
    """Compiling a staged release, on a synthetic package tree (the lifecycle tests stage real wheels)."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-compile-test-")
        self.addCleanup(temporary.cleanup)
        # Data directories can contain spaces and regular expression syntax.
        self.site = Path(temporary.name).resolve() / "Application Support" / "a+b (c) [d" / "site-packages"
        for name, text in {"richi/__init__.py": '__version__ = "0.2.0"\n', "richi/memory.py": "SCHEMA = 3\n",
                           "richi_launcher/__init__.py": "", "richi_launcher/maps/__init__.py": "",
                           "richi_launcher/agent_skill/SKILL.md": "name: richi\n",
                           "richi_launcher/agent_skill/scripts/helper.py": "print('skill script')\n",
                           "richi_bootstrap.py": "BOOTSTRAP_PROTOCOL = 1\n"}.items():
            (self.site / name).parent.mkdir(parents=True, exist_ok=True)
            (self.site / name).write_text(text, encoding="utf-8")

    def test_modules_get_hash_checked_bytecode_and_the_skill_stays_as_published(self):
        installation._compile(sys.executable, self.site)
        for name in ("richi/__init__.py", "richi/memory.py", "richi_launcher/__init__.py",
                     "richi_launcher/maps/__init__.py", "richi_bootstrap.py"):
            source = self.site / name
            compiled = source.parent / "__pycache__" / (source.stem + "." + sys.implementation.cache_tag + ".pyc")
            # PEP 552 header: magic number, flags 0b11 (checked hash), source hash.
            self.assertEqual(compiled.read_bytes()[:16], importlib.util.MAGIC_NUMBER + b"\x03\x00\x00\x00"
                             + importlib.util.source_hash(source.read_bytes()), name)
        skill = self.site / "richi_launcher" / "agent_skill"
        self.assertEqual(sorted(path.relative_to(skill).as_posix() for path in skill.rglob("*")),
                         ["SKILL.md", "scripts", "scripts/helper.py"])

    def test_a_module_that_does_not_compile_refuses_the_release(self):
        (self.site / "richi_launcher" / "broken.py").write_text("def broken(:\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, r"Release compilation failed.*broken\.py"):
            installation._compile(sys.executable, self.site)


if __name__ == "__main__":
    unittest.main()
