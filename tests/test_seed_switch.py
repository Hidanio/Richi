"""Migration must leave privately modified virtual environments untouched."""

import base64
import hashlib
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import richi_bootstrap as bootstrap
from richi_launcher import installation, installer, seed_switch, setup_files as files
from richi_launcher.config import ConfigError


class SeedSwitchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.prefix = base / "user home/venv"
        self.root = base / "Richi" / "installations" / "example"
        self.ctx = {"root": str(self.root), "original_prefix": str(self.prefix)}
        self.bin = self.prefix / "bin"
        self.bin.mkdir(parents=True)
        self.console = self.bin / "richi"
        self.console.write_text("#!/bin/sh\n'''exec' \"" + str(self.bin / "python")
                                + "\" \"$0\" \"$@\"\n' '''\nfrom richi_bootstrap import main\n")
        self.site = self.prefix / "lib/python3.15/site-packages"
        self.cfg = self.prefix / "pyvenv.cfg"
        owner = dict(format_version=1, phase="configured", prefix=str(self.prefix),
                     version="1.0.1", wheel_sha256="b" * 64)
        (self.prefix / installer.MARKER).write_text(json.dumps(owner))
        (self.prefix / bootstrap.OWNER_FILE).write_text(json.dumps(installation._owner(self.ctx, "seed")))
        self.stage("3.15.3")

    def stage(self, version):
        self.target = self.root / "runtimes" / version / "bin/python3.15"
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"private")
        prefix = self.root / "versions" / version
        site = prefix / "lib/python3.15/site-packages"
        site.mkdir(parents=True)
        (site / "richi_bootstrap.py").write_bytes(b"new")
        (prefix / "bin").mkdir()
        (prefix / "bin/python").symlink_to(self.target)
        (prefix / "pyvenv.cfg").write_text("version = " + version + "\ninclude-system-site-packages = false\n")
        self.record = dict(prefix=str(prefix), site=str(site))

    def seed(self, version="3.9.25"):
        name = "python" + version.rsplit(".", 1)[0]
        self.base = self.prefix.parent / "old/bin" / name
        self.base.parent.mkdir(parents=True)
        self.base.write_bytes(b"external")
        (self.bin / name).symlink_to(self.base)
        for link in ("python", "python3"):
            (self.bin / link).symlink_to(name)
        self.cfg.write_text("home = " + str(self.base.parent) + "\ninclude-system-site-packages = false\n"
                            "version = " + version + "\n")
        original = self.prefix / "lib" / name / "site-packages"
        info = original / "richi-1.0.1.dist-info"
        info.mkdir(parents=True)
        self.anchor = original / "richi_bootstrap.py"
        self.anchor.write_bytes(b"original")
        (original / "richi").mkdir()
        (original / "richi/__main__.py").write_bytes(b"permanent")
        self.state = dict(current="bridge", previous="seed", original_prefix=str(self.prefix),
                          seed_bootstrap=str(self.anchor))
        rows = []
        for relative in ("../../../bin/richi", "richi_bootstrap.py", "richi/__main__.py"):
            data = (original / relative).read_bytes()
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            rows.append(f"{relative},sha256={digest},{len(data)}\n")
        (info / "RECORD").write_text("".join(rows))

    def plan(self):
        return seed_switch.operations(self.ctx, self.state, self.target, self.record)

    def commit(self):
        self.assertTrue(seed_switch.eligible(self.ctx, self.state))
        transaction = files.begin(self.ctx, self.plan(), generation="new")
        with patch.object(installation, "_state", return_value={"current": "new"}):
            files.finish(self.ctx, transaction)
        for name in ("python", "python3", "python3.15"):
            self.assertEqual((self.bin / name).resolve(strict=True), self.target)
        settings = dict(line.split(" = ", 1) for line in self.cfg.read_text().splitlines())
        self.assertEqual(settings["home"], str(self.target.parent))
        self.assertEqual(settings["executable"], str(self.target))

    def test_versioned_home_link_must_agree_with_the_seed_and_recorded_executable(self):
        self.seed("3.15.2")
        home = self.prefix.parent / "opt/bin"
        home.mkdir(parents=True)
        alias = home / self.base.name
        alias.symlink_to(self.base)
        cfg = self.cfg.read_text().replace(str(self.base.parent), str(home))
        self.cfg.write_text(cfg)
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        other = home / "other"
        other.write_bytes(b"other")
        self.cfg.write_text(cfg + f"executable = {other}\n")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        self.cfg.write_text(cfg + f"executable = {self.base}\n")
        alias.unlink()
        alias.symlink_to(other)
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        alias.unlink()
        alias.symlink_to(self.bin / "python")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        with self.assertRaises(ConfigError):
            self.plan()
        alias.unlink()
        alias.symlink_to(Path("../../old/bin") / self.base.name)
        self.cfg.write_text(cfg.replace(str(home), str(self.bin)) + f"executable = {self.base}\n")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        self.cfg.write_text(cfg + f"executable = {self.base}\n")
        self.commit()
        self.assertEqual(alias.resolve(strict=True), self.base)
        self.assertEqual(self.base.read_bytes(), b"external")

    def test_pending_requires_the_observed_generation(self):
        from richi_launcher import managed_runtime, runtime_transition
        self.seed()
        local = {"supported": True, "current": {"generation": "bridge"}, "previous": {"generation": "seed"}}
        with patch.object(bootstrap, "context", return_value=self.ctx), \
                patch.object(bootstrap, "read_state", return_value=self.state), \
                patch.object(managed_runtime, "target", return_value=self.target.parent.parent.name):
            self.assertTrue(runtime_transition.pending(local))
            extra = self.anchor.parent / "other-1.dist-info"
            extra.mkdir()
            self.assertFalse(runtime_transition.pending(local))
            extra.rmdir()
            self.assertTrue(runtime_transition.pending(local))
            self.state["current"] = "replacement"
            self.assertFalse(runtime_transition.pending(local))

    def test_new_release_rebuilds_current_even_without_a_previous_release(self):
        from richi_launcher import managed_runtime, runtime_transition
        self.seed()
        with patch.object(managed_runtime, "expected", return_value=self.target):
            needed = runtime_transition.needed
            self.assertTrue(needed(self.ctx, self.state, same=False))
            self.assertTrue(needed(self.ctx, self.state, same=True))
            single = dict(self.state, previous=None)
            self.assertTrue(needed(self.ctx, single, same=False))
            self.assertFalse(needed(self.ctx, single, same=True))
            self.assertFalse(needed(self.ctx, dict(single, current="seed"), same=False))
            managed = dict(self.state, managed_python=str(self.target))
            self.assertFalse(needed(self.ctx, managed, same=False))
            self.assertFalse(needed(self.ctx, managed, same=True))

    def test_provision_requires_the_expected_interpreter(self):
        from richi_launcher import managed_runtime, runtime_transition
        self.seed()
        with patch.object(managed_runtime, "expected", return_value=self.target), \
                patch.object(managed_runtime, "resolve") as resolve:
            for path in (None, self.base):
                with self.subTest(path=path), self.assertRaisesRegex(ConfigError, "target changed"):
                    resolve.return_value = path
                    runtime_transition.provision(self.ctx)
            resolve.return_value = self.target
            self.assertEqual(runtime_transition.provision(self.ctx), self.target)

    def test_legacy_seed_rollback_uses_only_the_installer_wheel_hash(self):
        from richi_launcher import releases, runtime_transition
        self.seed()
        record = {"kind": "seed", "version": "1.0.1", "wheel_sha256": "a" * 64}
        release = {"manifest": {"version": "1.0.1", "wheel": {"sha256": "a" * 64}}}
        with patch.object(releases, "fetch_release", return_value=release):
            with self.assertRaisesRegex(ConfigError, "original rollback wheel"):
                runtime_transition.rollback_release(self.ctx, record)
            release["manifest"]["wheel"]["sha256"] = "b" * 64
            self.assertEqual(runtime_transition.rollback_release(self.ctx, record), release)
            marker = self.prefix / installer.MARKER
            owner = json.loads(marker.read_text())
            marker.write_text(json.dumps(dict(owner, version="1.0.2")))
            with self.assertRaisesRegex(ConfigError, "original rollback wheel"):
                runtime_transition.rollback_release(self.ctx, record)
        self.assertEqual((self.bin / "python").resolve(), self.base)

    def test_separate_bin_mount_is_ineligible_before_starting_a_journal(self):
        from types import SimpleNamespace
        self.seed()
        stat = Path.stat
        def mounted(path, *args, **kwargs):
            info = stat(path, *args, **kwargs)
            if path == self.bin:
                return SimpleNamespace(st_dev=info.st_dev + 1, st_mode=info.st_mode)
            return info
        with patch.object(Path, "stat", mounted):
            self.assertFalse(seed_switch.eligible(self.ctx, self.state))
            with self.assertRaisesRegex(ConfigError, "cross-device"):
                self.plan()
        self.assertFalse(installation.files_pending(self.ctx))

    def test_seed_and_original_pip_command_survive_a_runtime_patch(self):
        self.seed()
        console = self.console.stat().st_ino
        lease = self.anchor.stat().st_ino
        self.commit()
        self.assertEqual((self.site / "richi_bootstrap.py").read_bytes(), b"new")
        self.assertEqual((self.bin / "python3.9").resolve(), self.base)
        self.state["managed_python"] = str(self.target)
        self.state["managed_bootstrap_sha256"] = hashlib.sha256(b"new").hexdigest()
        self.base.rename(self.base.with_name("offline"))
        self.stage("3.15.4")
        self.commit()
        self.assertIn("version = 3.15.4", self.cfg.read_text())
        self.assertEqual(self.anchor.stat().st_ino, lease)
        self.assertEqual(self.console.stat().st_ino, console)

    def test_map_restarts_through_the_switched_site_without_importing_the_seed_lease(self):
        from richi_launcher.maps import handoff
        self.seed()
        self.commit()
        self.state["managed_python"] = str(self.target)
        (self.root / "state.json").write_text("{}")
        with patch.object(handoff, "context", return_value=self.ctx), \
                patch.object(bootstrap, "read_state", return_value=self.state):
            for args in (["--version"], ["map", "serve"]):
                command, stable = handoff.stable_command(args)
                self.assertTrue(stable)
                self.assertEqual(command, [str(self.bin / "python"), "-I", "-B", "-m", "richi", *args])
            self.state["managed_python"] = str(self.base)
            with patch("richi_launcher.runtime.bootstrap_command", return_value=["fallback"]):
                self.assertFalse(handoff.stable_command(["--version"])[1])

    def test_console_must_use_an_alias_that_moves_with_the_seed(self):
        prefix = Path("/prefix")
        for alias in ("python", "python3", "python3.15", "python3.9", "python-other"):
            expected = alias in {"python", "python3", "python3.15"}
            path = str(prefix / "bin" / alias)
            for wrapper in (f"#!{path}", f"#!/bin/sh\n'''exec' {path} \"$0\" \"$@\"",
                            f"#!/bin/sh\n'''exec' '{path}' \"$0\" \"$@\""):
                with self.subTest(wrapper=wrapper):
                    self.assertEqual(seed_switch._console_supported(prefix, wrapper.encode()), expected)

    def test_isolated_seed_preserves_pip_body_record_and_switch(self):
        self.seed()
        self.console.chmod(0o751)
        site = self.anchor.parent
        record = site / "richi-1.0.1.dist-info/RECORD"
        old_rows = record.read_bytes().splitlines(keepends=True)
        installer.prepare_seed_console(self.prefix, site, "1.0.1")
        script = self.console.read_bytes()
        self.assertEqual(script, seed_switch.isolated_header(self.prefix) + b"from richi_bootstrap import main\n")
        self.assertEqual(self.console.stat().st_mode & 0o777, 0o751)
        digest = base64.urlsafe_b64encode(hashlib.sha256(script).digest()).decode().rstrip("=")
        expected = f"../../../bin/richi,sha256={digest},{len(script)}\n".encode()
        self.assertEqual(record.read_bytes(), expected + b"".join(old_rows[1:]))
        self.commit()
        self.assertEqual(script, self.console.read_bytes())

    def test_only_the_exact_isolated_preamble_can_switch(self):
        prefix = Path("/an agent's $HOME/venv")
        header = seed_switch.isolated_header(prefix)
        compile(header + b"pass\n", "richi", "exec")
        self.assertEqual(shlex.split(header.decode().splitlines()[1]),
                         ["exec", str(prefix / "bin/python"), "-I", "-B", "$0", "$@"])
        self.assertTrue(seed_switch._console_supported(prefix, header))
        for changed in (header.replace(b"bin/python", b"bin/python3.9"), header.replace(b"-I", b"-E"),
                        header.replace(b"-B ", b""), header.replace(b'"$@"', b'"$1"')):
            with self.subTest(changed=changed):
                self.assertFalse(seed_switch._console_supported(prefix, changed))

    def test_installer_leaves_unknown_pip_scripts_and_bad_records_untouched(self):
        self.seed()
        site = self.anchor.parent
        record = site / "richi-1.0.1.dist-info/RECORD"
        script = self.console.read_bytes()
        rows = record.read_bytes()
        for original, metadata in (
            (script, rows + rows.splitlines(keepends=True)[0]),
            (script, rows.replace(b"sha256=", b"sha256=bad")),
            (script.replace(b"bin/python", b"bin/python3.9"), None),
            (script.replace(b'"$@"', b'--other "$@"'), None),
        ):
            if metadata is None:
                digest = base64.urlsafe_b64encode(hashlib.sha256(original).digest()).decode().rstrip("=")
                metadata = f"../../../bin/richi,sha256={digest},{len(original)}\n".encode()
            with self.subTest(original=original, metadata=metadata):
                self.console.write_bytes(original)
                record.write_bytes(metadata)
                installer.prepare_seed_console(self.prefix, site, "1.0.1")
                self.assertEqual(self.console.read_bytes(), original)
                self.assertEqual(record.read_bytes(), metadata)

    def test_versioned_console_is_ineligible_even_with_matching_record(self):
        self.console.write_text(self.console.read_text().replace("/bin/python", "/bin/python3.9"))
        self.seed()
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        with self.assertRaisesRegex(ConfigError, "unrecognized console script"):
            self.plan()
        self.assertEqual((self.bin / "python").resolve(), self.base)

    def test_same_minor_preserves_seed_lease_and_entry(self):
        self.seed("3.15.0")
        lease = self.anchor.stat().st_ino
        self.commit()
        self.assertEqual(self.anchor.stat().st_ino, lease)
        self.assertEqual((self.site / "richi/__main__.py").read_bytes(), b"permanent")

    def test_pruned_seed_keeps_the_profile_import_and_holds_the_selected_lease(self):
        self.seed("3.15.0")
        launcher = self.site / "richi_launcher.py"
        launcher.write_bytes(b"unrelated")
        record = dict(prefix=str(self.prefix), site=str(self.site), version="1.0.1")
        with self.assertRaises(ConfigError):
            installation._remove_seed(self.ctx, self.state, record)
        self.assertEqual(launcher.read_bytes(), b"unrelated")
        launcher.unlink()
        installation._remove_seed(self.ctx, self.state, record)
        self.assertTrue(seed_switch.eligible(self.ctx, self.state))
        self.commit()
        package = Path(self.record["site"]) / "richi_launcher"
        package.mkdir()
        (package / "chats.py").write_text("selected = True")
        script = """
import os, sys, types
site, selected = sys.argv[1:]
sys.path.insert(0, site)
fd = os.open(os.devnull, os.O_RDONLY)
os.set_inheritable(fd, True)
sys.modules["richi_bootstrap"] = types.SimpleNamespace(
    context=lambda: {}, select=lambda ctx: ({"site": selected}, "current", fd))
from richi_launcher import chats
assert chats.selected and not os.get_inheritable(fd)
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", script, self.site, self.record["site"]],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_aborted_switch_restores_links_and_retry_tolerates_bytecode(self):
        self.seed()
        operations = self.plan()
        files.begin(self.ctx, operations, generation="new")
        cache = self.site / "__pycache__"
        cache.mkdir()
        (cache / "richi_bootstrap.cpython-315.pyc").write_bytes(b"cache")
        (cache / "richi_launcher.cpython-315.pyc.12345").write_bytes(b"partial")
        (cache / "richi_bootstrap.cpython-315.pyc.12345").write_bytes(b"partial")
        with patch.object(installation, "_state", return_value=self.state):
            files.recover(self.ctx)
        for op in operations:
            self.assertEqual(files.snapshot(op["path"]), op["before"])
        self.commit()

    def interrupt(self, action, destination):
        # Hard exit skips finally blocks, leaving the actual staged bytes on disk.
        script = """
import json, os, sys
from pathlib import Path
action, destination, ctx, state, operations, launcher = json.load(sys.stdin)
sys.path.insert(0, launcher)
from richi_launcher import setup_files, installation
original = os.replace
def stop(source, path):
    if str(path) == destination:
        os._exit(73)
    original(source, path)
os.replace = stop
installation._state = lambda _: state
if action == "begin":
    setup_files.begin(ctx, operations, generation="new")
elif action == "recover":
    setup_files.recover(ctx)
else:
    installation._remove_seed(ctx, state, {"prefix": ctx["original_prefix"], "version": "1.0.1",
                                          "site": str(Path(state["seed_bootstrap"]).parent)})
"""
        args = [action, str(destination), self.ctx, self.state, self.plan() if action == "begin" else [],
                str(Path(files.__file__).parent.parent)]
        result = subprocess.run([sys.executable, "-I", "-B", "-c", script], input=json.dumps(args),
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr)

    def test_hard_exit_before_file_and_link_rename_allows_retry(self):
        self.seed()
        for destination in (self.site / "richi_bootstrap.py", self.bin / "python"):
            self.interrupt("begin", destination)
            with patch.object(installation, "_state", return_value=self.state):
                files.recover(self.ctx)
            self.assertTrue(seed_switch.eligible(self.ctx, self.state))
        files.begin(self.ctx, self.plan(), generation="new")
        self.interrupt("recover", self.bin / "python")
        with patch.object(installation, "_state", return_value=self.state):
            files.recover(self.ctx)
        self.commit()

    def test_hard_exit_before_pruning_allows_retry(self):
        self.seed()
        self.interrupt("prune", self.anchor.parent / "richi/__main__.py")
        record = dict(prefix=str(self.prefix), site=str(self.anchor.parent), version="1.0.1")
        installation._remove_seed(self.ctx, self.state, record)
        self.commit()

    def test_unregistered_script_sharing_the_seed_excludes_it_from_migration(self):
        self.seed()
        for name in ("activate", "activate.csh", "activate.fish", "Activate.ps1"):
            (self.bin / name).write_bytes(b"fixture")
        info = self.anchor.parent / "pip-25.dist-info"
        info.mkdir()
        entries = []
        digest = base64.urlsafe_b64encode(hashlib.sha256(b"fixture").digest()).decode().rstrip("=")
        for name in ("pip", "pip3", "pip3.9"):
            (self.bin / name).write_bytes(b"fixture")
            entries.append(f"../../../bin/{name},sha256={digest},7\n")
        (info / "RECORD").write_text("".join(entries))
        self.assertTrue(seed_switch.eligible(self.ctx, self.state))
        worker = self.bin / "worker"
        worker.write_text("#!" + str(self.bin / "python") + "\n")
        worker.chmod(0o700)
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        with self.assertRaisesRegex(ConfigError, "additional command worker"):
            self.plan()
        self.assertEqual((self.bin / "python").resolve(), self.base)
        self.assertTrue(worker.is_file())
        worker.unlink()
        (self.bin / "pip").write_bytes(b"edited")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))

    def test_third_party_or_active_seed_is_ineligible(self):
        self.seed()
        self.assertFalse(seed_switch.eligible(self.ctx, dict(self.state, current="seed")))
        extra = self.anchor.parent / "other-1.dist-info"
        extra.mkdir()
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        extra.rmdir()
        for path in (self.prefix / installer.MARKER, self.prefix / bootstrap.OWNER_FILE,
                     self.console, self.anchor, self.cfg):
            with self.subTest(path=path):
                data = path.read_bytes()
                path.write_bytes(data + b"# edit")
                self.assertFalse(seed_switch.eligible(self.ctx, self.state))
                with self.assertRaises(ConfigError):
                    self.plan()
                self.assertEqual(path.read_bytes(), data + b"# edit")
                path.write_bytes(data)

    def test_preserve_local_changes_in_packages_before_collection(self):
        self.seed()
        for name in ("richi/custom.py", "richi_launcher/private.txt", "richi/__main__.py"):
            path = self.anchor.parent / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"edited")
            self.assertFalse(seed_switch.eligible(self.ctx, self.state))
            with self.assertRaises(ConfigError):
                self.plan()
            self.assertEqual(path.read_bytes(), b"edited")
            path.unlink()

    def test_seed_without_package_record_is_preserved(self):
        self.seed()
        (self.prefix / installer.MARKER).unlink()
        (self.anchor.parent / "richi-1.0.1.dist-info/RECORD").unlink()
        record = dict(prefix=str(self.prefix), site=str(self.anchor.parent), version="1.0.1")
        with self.assertRaises(ConfigError):
            installation._remove_seed(self.ctx, self.state, record)
        self.assertEqual((self.anchor.parent / "richi/__main__.py").read_bytes(), b"permanent")

    def test_missing_installer_marker_does_not_authorize_deleting_local_seed_files(self):
        self.seed()
        (self.prefix / installer.MARKER).unlink()
        record = dict(prefix=str(self.prefix), site=str(self.anchor.parent), version="1.0.1")
        for name in ("local.txt", "__pycache__/other.cpython-311.pyc"):
            extra = self.anchor.parent / "richi" / name
            extra.parent.mkdir(exist_ok=True)
            extra.write_bytes(b"keep")
            with self.assertRaises(ConfigError):
                installation._remove_seed(self.ctx, self.state, record)
            self.assertEqual(extra.read_bytes(), b"keep")
            extra.unlink()
        installation._remove_seed(self.ctx, self.state, record)
        self.assertFalse((self.anchor.parent / "richi_launcher").exists())

    def test_bootstrap_directory_sync_precedes_any_link_switch_even_on_retry(self):
        from richi_launcher import installation_files, runtime_transition
        self.seed()
        def fail(parent):
            if parent == self.prefix / "lib":
                raise OSError("ancestor sync")
        with patch.object(bootstrap, "read_state", return_value=self.state), \
                patch.object(installation_files, "sync_directory", side_effect=fail) as sync:
            for _ in range(2):
                with self.assertRaisesRegex(OSError, "ancestor sync"):
                    with runtime_transition.switch(self.ctx, self.state, {}, self.target, self.record):
                        self.fail("Cannot start activation")
                self.assertEqual((self.bin / "python").resolve(), self.base)
                self.assertEqual([call.args[0] for call in sync.call_args_list],
                                 [self.site, self.site.parent, self.prefix / "lib"])
                sync.reset_mock()

    def test_incomplete_seed_import_permits_switch_but_not_recursive_removal(self):
        self.seed()
        cache = self.anchor.parent / "richi/__pycache__"
        cache.mkdir()
        partial = cache / "__main__.cpython-39.pyc.12345"
        partial.write_bytes(b"partial")
        record = dict(prefix=str(self.prefix), site=str(self.anchor.parent), version="1.0.1")
        with self.assertRaises(ConfigError):
            installation._remove_seed(self.ctx, self.state, record)
        self.commit()
        self.assertEqual(partial.read_bytes(), b"partial")

    def test_collection_never_skips_an_unreadable_subdirectory(self):
        self.seed()
        nested = self.anchor.parent / "richi/nested"
        nested.mkdir()
        local = nested / "personal.txt"
        local.write_bytes(b"keep")
        original = Path.iterdir
        def fail(path):
            if path == nested:
                raise OSError("directory scan")
            return original(path)
        record = dict(prefix=str(self.prefix), site=str(self.anchor.parent), version="1.0.1")
        with patch.object(Path, "iterdir", fail):
            with self.assertRaisesRegex(OSError, "directory scan"):
                installation._remove_seed(self.ctx, self.state, record)
            self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        self.assertEqual(local.read_bytes(), b"keep")

    def test_collection_refuses_an_edited_installer_seed_and_allows_pruned_entry(self):
        self.seed()
        record = dict(prefix=str(self.prefix), site=str(self.anchor.parent), version="1.0.1")
        entry = self.anchor.parent / "richi/__main__.py"
        extra = self.anchor.parent / "richi/private.txt"
        extra.write_bytes(b"keep")
        with self.assertRaises(ConfigError):
            installation._remove_seed(self.ctx, self.state, record)
        self.assertEqual(extra.read_bytes(), b"keep")
        self.assertEqual(entry.read_bytes(), b"permanent")
        extra.unlink()
        installation._remove_seed(self.ctx, self.state, record)
        self.assertTrue(seed_switch.eligible(self.ctx, self.state))

    def test_cache_rename_during_locked_seed_validation_rechecks_the_destination(self):
        from richi_launcher import installation_files
        self.seed()
        self.commit()
        self.state["managed_python"] = str(self.target)
        self.state["managed_bootstrap_sha256"] = hashlib.sha256(b"new").hexdigest()
        self.stage("3.15.4")
        cache = self.site / "__pycache__"
        cache.mkdir()
        final = cache / "richi_bootstrap.cpython-315.pyc"
        partial = final.with_name(final.name + ".12345")
        partial.write_bytes(b"partial")
        original = Path.lstat
        def finish(path):
            if path == partial:
                partial.rename(final)
            return original(path)
        with patch.object(Path, "lstat", finish):
            self.assertTrue(self.plan())
        self.assertTrue(final.exists())
        def changing(path):
            if path == final:
                raise FileNotFoundError(2, "gone", str(path))
            return original(path)
        with patch.object(Path, "lstat", changing):
            self.assertFalse(seed_switch.eligible(self.ctx, self.state))
            with self.assertRaises(installation_files.InstallationBusy):
                self.plan()

    def test_trampoline_cache_handles_partial_writes_without_accepting_other_files(self):
        self.seed()
        self.commit()
        self.state["managed_python"] = str(self.target)
        self.state["managed_bootstrap_sha256"] = hashlib.sha256(b"new").hexdigest()
        self.stage("3.15.4")
        cache = self.site / "richi/__pycache__"
        cache.mkdir()
        partial = cache / "__main__.cpython-315.opt-1.pyc.12345"
        partial.write_bytes(b"partial")
        other = cache / "__main__.cpython-315.pyc.backup"
        other.write_bytes(b"unrelated")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        other.unlink()
        partial.unlink()
        partial.symlink_to(self.anchor)
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        partial.unlink()
        partial.write_bytes(b"partial")
        self.commit()
        self.assertEqual(partial.read_bytes(), b"partial")

    def test_cross_minor_patch_rechecks_active_site(self):
        self.seed()
        self.commit()
        self.state["managed_python"] = str(self.target)
        self.state["managed_bootstrap_sha256"] = hashlib.sha256(b"new").hexdigest()
        self.stage("3.15.4")
        for name in ("local.pth", "other-1.dist-info", "richi/__main__.py", "richi_bootstrap.py",
                     "richi_launcher.py"):
            path = self.site / name
            before = path.read_bytes() if path.exists() else None
            self.assertTrue(seed_switch.eligible(self.ctx, self.state))
            path.write_bytes(b"edited")
            self.assertFalse(seed_switch.eligible(self.ctx, self.state))
            with self.assertRaises(ConfigError):
                self.plan()
            self.assertEqual(path.read_bytes(), b"edited")
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)

    def test_unregistered_module_or_package_keeps_original_interpreter(self):
        self.seed()
        site = self.anchor.parent
        for path in (site / "local_helper.py", site / "helpers/__init__.py"):
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"custom")
            self.assertFalse(seed_switch.eligible(self.ctx, self.state))
            with self.assertRaises(ConfigError):
                self.plan()
            self.assertEqual((self.bin / "python").resolve(), self.base)
            self.assertEqual(path.read_bytes(), b"custom")
            path.unlink()

    def test_only_the_recorded_setuptools_startup_hook_is_allowed(self):
        self.seed()
        site = self.anchor.parent
        for name in ("shared.pth", "local.start", "sitecustomize.py", "usercustomize.py", "sitecustomize"):
            with self.subTest(name=name):
                path = site / name
                path.write_bytes(b"custom")
                self.assertFalse(seed_switch.eligible(self.ctx, self.state))
                with self.assertRaises(ConfigError):
                    self.plan()
                self.assertEqual(path.read_bytes(), b"custom")
                path.unlink()
        hook = site / "distutils-precedence.pth"
        hook.write_bytes(b"fixture")
        info = site / "setuptools-79.0.dist-info"
        info.mkdir()
        digest = base64.urlsafe_b64encode(hashlib.sha256(hook.read_bytes()).digest()).decode().rstrip("=")
        (info / "RECORD").write_text(f"{hook.name},sha256={digest},7\n")
        self.assertTrue(seed_switch.eligible(self.ctx, self.state))
        hook.write_bytes(b"changed")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))

    def test_foreign_alias_and_occupied_destination_are_preserved(self):
        self.seed()
        alias = self.bin / "python3.15"
        alias.symlink_to(self.base)
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        alias.unlink()
        self.site.mkdir(parents=True)
        (self.site / "richi").symlink_to(self.anchor.parent / "richi")
        self.assertFalse(seed_switch.eligible(self.ctx, self.state))
        with self.assertRaises(ConfigError):
            self.plan()
        self.assertEqual((self.site / "richi/__main__.py").read_bytes(), b"permanent")

    def test_plan_rejects_replaced_candidate_and_detects_concurrent_changes(self):
        self.seed()
        operations = self.plan()
        path = Path(self.record["prefix"]) / "bin/python"
        path.unlink()
        path.symlink_to(self.base)
        with self.assertRaises(ConfigError):
            self.plan()
        self.cfg.write_text("private\n")
        with self.assertRaises(ConfigError):
            files.begin(self.ctx, operations, generation="new")
        self.assertEqual(self.cfg.read_text(), "private\n")
