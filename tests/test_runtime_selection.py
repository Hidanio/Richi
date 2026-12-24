"""Exercise the stable launcher against fixed and development package copies."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import py_compile
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from cli_environment import SCRUBBED_AGENT_VARS
from richi import memory


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from richi_launcher.cli import main; ")
BOOTSTRAP = LAUNCHER + "sys.exit(main(sys.argv[2:]))"
# An exec preserves the PID. Observe it directly and let the real runtime run.
AUDIT_EXEC = ("import sys; sys.addaudithook(lambda event, args: "
              "event == 'os.exec' and print('exec', file=sys.stderr, flush=True)); ")


class RuntimeSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-runtime-selection-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.installed = self.root / "fixed package"
        self.development = self.root / "development checkout"
        self.dev_package = self.development / "src" / "richi"
        ignored = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(ROOT / "launcher" / "richi_launcher",
                        self.installed / "richi_launcher", ignore=ignored)
        shutil.copytree(ROOT / "src" / "richi", self.installed / "richi", ignore=ignored)
        shutil.copytree(ROOT / "src" / "richi", self.dev_package, ignore=ignored)
        shutil.copyfile(ROOT / "pyproject.toml", self.development / "pyproject.toml")
        self.set_version(self.installed / "richi", "release-test")
        self.set_version(self.dev_package, "dev-alpha")
        self.database = self.root / "store" / "knowledge.sqlite3"
        self.config = self.root / "settings.json"
        self.original_config = {"database": str(self.database),
                                "data_dir": str(self.database.parent), "port": 8943}
        self.config.write_text(json.dumps(self.original_config), encoding="utf-8")
        self.environment = {key: value for key, value in os.environ.items()
                            if not key.startswith("RICHI_") and key not in SCRUBBED_AGENT_VARS}
        self.environment.update(HOME=str(self.root / "home"),
                                XDG_CONFIG_HOME=str(self.root / "config"),
                                XDG_DATA_HOME=str(self.root / "data"))
        self.bad_config = self.root / "broken environment config.json"
        self.bad_config.write_text("not JSON", encoding="utf-8")
        self.environment["RICHI_CONFIG"] = str(self.bad_config)

    @staticmethod
    def set_version(package, version):
        (package / "__init__.py").write_text('__version__ = "' + version + '"\n',
                                             encoding="utf-8")

    def command(self, *args, ok=True, cwd=None, input_json=None, flags=("-I", "-B"), runner=BOOTSTRAP):
        result = subprocess.run(
            [sys.executable, *flags, "-c", runner, str(self.installed),
             "--config", str(self.config), *map(str, args)],
            cwd=cwd or self.root, env=self.environment,
            stdin=subprocess.DEVNULL if input_json is None else None,
            input=json.dumps(input_json) if input_json is not None else None,
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result

    def json_command(self, *args, **kwargs):
        return json.loads(self.command(*args, **kwargs).stdout)

    def enable_development(self):
        self.json_command("config", "set", "development.source", self.development)
        result = self.json_command("config", "set", "dev", "true")
        self.assertEqual(result["runtime"]["mode"], "dev")
        self.assertEqual(result["runtime"]["package"], str(self.dev_package))
        return result

    def test_recall_reuses_only_a_clean_isolated_release_interpreter(self):
        self.json_command("init")
        self.json_command("entry", "put", "--json", "-", input_json={
            "id": "note:receipt", "kind": "note", "title": "Receipt transport",
            "summary": "Synthetic example", "knowledge_state": "confirmed",
            "sources": [{"reference": "test://receipt"}]})

        def recall(flags=("-I", "-B"), preload=""):
            return self.command("--compact-json", "recall", "receipt transport", "--no-semantic",
                                flags=flags, runner=AUDIT_EXEC + preload + BOOTSTRAP)

        # A normal read needs no build fingerprint. A stale selection must
        # not leak in, even if a future runtime asks for the identity.
        with (self.installed / "richi" / "__init__.py").open("a", encoding="utf-8") as package:
            package.write('import os\nassert os.environ.get("RICHI_ACTIVE_RUNTIME") != "stale"\n')
        self.environment["RICHI_ACTIVE_RUNTIME"] = "stale"
        release = recall(preload="import pathlib; pathlib.Path.rglob = None; ")
        self.assertEqual(release.stderr, "")
        self.assertEqual(json.loads(release.stdout)["results"][0]["id"], "note:receipt")
        for reason, flags, preload in (
            ("not isolated", ("-E", "-s", "-B"), ""),
            ("bytecode writes enabled", ("-I",), "sys.dont_write_bytecode = False; "),
            ("unbuffered output", ("-I", "-B", "-u"), ""),
            ("warnings as errors", ("-I", "-B", "-W", "error"), ""),
            ("site disabled", ("-I", "-B", "-S"), ""),
            ("optimized interpreter", ("-I", "-B", "-O"), ""),
            ("custom bytecode path", ("-I", "-B", "-X", "pycache_prefix=" + str(self.root / "cache")), ""),
            ("foreign package", ("-I", "-B"),
             f"sys.path.insert(0, {str(self.dev_package.parent)!r}); import richi; sys.path.pop(0); "),
            ("stale submodule", ("-I", "-B"), "sys.modules['richi.memory'] = sys; "),
        ):
            with self.subTest(reason=reason):
                result = recall(flags, preload)
                self.assertEqual(result.stderr, "exec\n")
                self.assertEqual(result.stdout, release.stdout)

        self.enable_development()
        dev = recall()
        self.assertEqual(dev.stderr, "exec\n")
        self.assertEqual(dev.stdout, release.stdout)

    def test_entry_reads_and_version_reuse_only_an_isolated_release(self):
        self.json_command("init")
        self.json_command("entry", "put", "--json", "-", input_json={
            "id": "note:fixture", "kind": "note", "title": "Fixture",
            "summary": "Example", "knowledge_state": "confirmed",
            "sources": [{"reference": "test://fixture"}]})
        self.json_command("project", "upsert", "--json", "-", input_json={
            "id": "demo", "name": "Demo", "repo_path": str(self.installed)})
        for argv in (("--version",), ("entry", "get", "note:fixture", "--history"),
                     ("project", "check", str(self.installed), "--id", "demo"),
                     ("--compact-json", "entry", "read", "note:fixture")):
            with self.subTest(argv=argv):
                isolated = self.command(*argv, runner=AUDIT_EXEC + BOOTSTRAP)
                plain = self.command(*argv, flags=(), runner=AUDIT_EXEC + BOOTSTRAP)
                self.assertEqual(plain.stderr, "exec\n")
                self.assertEqual(isolated.stderr, "")
                self.assertEqual(isolated.stdout, plain.stdout)
        # A write, including one that fails validation, always takes the normal path.
        failed = self.command("entry", "put", "--json", "-", input_json={},
                              ok=False, runner=AUDIT_EXEC + BOOTSTRAP)
        self.assertTrue(failed.stderr.startswith("exec\n"), failed.stderr)
        self.enable_development()
        for argv in (("--version",), ("entry", "get", "note:fixture")):
            self.assertEqual(self.command(*argv, runner=AUDIT_EXEC + BOOTSTRAP).stderr, "exec\n")
        # Even with dev enabled an agent sees the installed version without binding.
        agent = self.command("--chat", "example", "--version", runner=AUDIT_EXEC + BOOTSTRAP)
        self.assertEqual(agent.stdout.strip(), "Richi release-test")
        self.assertEqual(agent.stderr, "")

    def test_launcher_recall_skips_the_full_command_tree(self):
        self.json_command("init")
        runner = (LAUNCHER + "status = main(sys.argv[2:]); "
                  "assert 'richi.scenario_commands' not in sys.modules; sys.exit(status)")
        result = self.command("recall", "receipt", "--no-semantic", runner=AUDIT_EXEC + runner)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout)["results"], [])

    def test_release_import_failure_does_not_suggest_disabling_dev(self):
        module = self.installed / "richi" / "graph.py"
        # Raise on import so the test also works for users who can read mode 000 files.
        module.write_text('raise PermissionError(13, "Permission denied", __file__)\n', encoding="utf-8")
        for flags in (("-I", "-B"), ("-E", "-s", "-B")):
            with self.subTest(flags=flags):
                result = self.command("recall", "receipt", "--no-semantic", flags=flags, ok=False)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                error = json.loads(result.stderr)
                self.assertEqual(error["mode"], "release")
                self.assertIn("Permission denied", error["error"])
                self.assertIn(str(module), error["error"])
                self.assertNotIn("recovery", error)

    def test_recall_requires_a_literal_release_version(self):
        self.json_command("init")
        package = self.installed / "richi"
        # Valid Python, but only a literal version can be read without executing the package.
        (package / "__init__.py").write_text("__version__ = str(1)\n", encoding="utf-8")
        for flags in (("-I", "-B"), ("-E", "-s", "-B")):
            with self.subTest(flags=flags):
                result = self.command("recall", "receipt", "--no-semantic", flags=flags, ok=False)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn("Cannot read Richi version", json.loads(result.stderr)["error"])

    def test_symlinked_release_package_uses_a_fresh_interpreter(self):
        self.json_command("init")
        package = self.installed / "richi"
        target = package.rename(self.root / "richi")
        package.symlink_to(target, target_is_directory=True)
        result = self.command("recall", "receipt", "--no-semantic", runner=AUDIT_EXEC + BOOTSTRAP)
        self.assertEqual(result.stderr, "exec\n")
        self.assertEqual(json.loads(result.stdout)["results"], [])

    def test_interactive_recall_preserves_failure_status(self):
        self.json_command("init")
        args = ("recall", "receipt", "--limit", "0")
        expected = self.command(*args, ok=False)
        result = self.command(*args, flags=("-I", "-B", "-i"), ok=False)
        self.assertEqual(result.returncode, expected.returncode)
        self.assertEqual(result.stderr, expected.stderr)
        self.assertEqual(result.stdout, expected.stdout)

    def test_recall_resets_explicit_encoding_in_c_locale(self):
        self.environment["LC_ALL"] = "C"
        self.json_command("init")
        self.json_command("entry", "put", "--json", "-", input_json={
            "id": "note:receipt", "kind": "note", "title": "Receipt тест",
            "summary": "Synthetic example", "knowledge_state": "confirmed",
            "sources": [{"reference": "test://receipt"}]})
        result = self.command("recall", "receipt", "--no-semantic", flags=("-I", "-B", "-X", "utf8=0"),
                              runner=AUDIT_EXEC + BOOTSTRAP)
        self.assertEqual(result.stderr, "exec\n")
        self.assertEqual(json.loads(result.stdout)["results"][0]["title"], "Receipt тест")

    def test_recall_checks_stale_release_bytecode(self):
        self.json_command("init")
        source = self.installed / "richi" / "memory.py"
        cache = source.parent / "__pycache__" / ("memory." + sys.implementation.cache_tag + ".pyc")
        current = source.read_bytes()
        source.write_text('raise RuntimeError("stale release")\n', encoding="utf-8")
        py_compile.compile(str(source), cfile=str(cache), doraise=True, optimize=0,
                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        source.write_bytes(current)
        result = self.command("recall", "receipt", "--no-semantic",
                              flags=("-I", "-B", "--check-hash-based-pycs", "never"),
                              runner=AUDIT_EXEC + BOOTSTRAP)
        self.assertEqual(result.stderr, "exec\n")
        self.assertEqual(json.loads(result.stdout)["results"], [])

    def test_release_reads_match_a_fresh_interpreter(self):
        self.json_command("init")
        self.json_command("project", "upsert", "--json", "-",
                          input_json={"id": "demo", "name": "Synthetic project"})
        for args in (("search", "demo"), ("context", "--project", "demo"), ("brief", "demo"),
                     ("rules", "show", "--agent", "codex"),
                     ("query", "count"), ("discover", "demo"), ("fetch", "--ref", "project:demo")):
            with self.subTest(command=args[0]):
                runner = AUDIT_EXEC + BOOTSTRAP
                expected = self.command(*args, flags=("-E", "-s", "-B"), runner=runner)
                observed = self.command(*args, runner=runner)
                self.assertEqual(observed.stdout, expected.stdout)
                self.assertEqual(expected.stderr, "exec\n")
                self.assertEqual(observed.stderr, "")

    def test_fixed_runtime_ignores_source_edits_cwd_and_pythonpath(self):
        self.json_command("config", "set", "development.source", self.development)
        self.dev_package.joinpath("__init__.py").write_text("invalid syntax !\n", encoding="utf-8")
        shadow = self.root / "shadow"
        for name in ("richi", "richi_launcher"):
            package = shadow / name
            package.mkdir(parents=True)
            package.joinpath("__init__.py").write_text(
                'raise RuntimeError("must not import cwd or PYTHONPATH package")\n', encoding="utf-8")
        self.environment["PYTHONPATH"] = str(shadow)
        self.assertEqual(self.command("--version", cwd=shadow).stdout.strip(), "Richi release-test")
        shown = self.json_command("config", "show", cwd=shadow)
        self.assertFalse(shown["dev"])
        self.assertEqual(shown["runtime"]["package"], str(self.installed / "richi"))
        self.assertEqual(shown["runtime"]["mode"], "release")
        self.assertFalse(self.database.exists())
        self.assertEqual(self.bad_config.read_text(encoding="utf-8"), "not JSON")

    def test_development_reads_same_size_same_timestamp_edits_then_returns_to_fixed_code(self):
        self.enable_development()
        self.assertEqual(self.command("--version").stdout.strip(), "Richi dev-alpha")
        source = self.dev_package / "__init__.py"
        before = source.stat()
        # Pre-create a valid timestamp-based cache for the old bytes. Ordinary
        # -B alone can still read it after an equal-length, equal-time edit.
        cache = source.parent / "__pycache__" / ("__init__." + sys.implementation.cache_tag + ".pyc")
        py_compile.compile(str(source), cfile=str(cache), doraise=True, optimize=0,
                           invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        self.set_version(self.dev_package, "dev-bravo")
        self.assertEqual(source.stat().st_size, before.st_size)
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(self.command("--version").stdout.strip(), "Richi dev-bravo")
        disabled = self.json_command("config", "set", "dev", "false")
        self.assertEqual(disabled["runtime"]["mode"], "release")
        self.assertEqual(self.command("--version").stdout.strip(), "Richi release-test")
        self.assertFalse(self.database.exists())

    def test_configuration_recovers_from_broken_or_missing_development_sources(self):
        original = (self.dev_package / "memory.py").read_bytes()
        for broken in ("syntax", "import", "version", "missing"):
            with self.subTest(broken=broken):
                self.enable_development()
                if broken == "syntax":
                    (self.dev_package / "memory.py").write_text("def broken(:\n", encoding="utf-8")
                elif broken == "import":
                    (self.dev_package / "memory.py").write_text(
                        'raise RuntimeError("synthetic import failure")\n', encoding="utf-8")
                elif broken == "version":
                    (self.dev_package / "__init__.py").write_text("invalid syntax !\n", encoding="utf-8")
                else:
                    self.development.rename(self.root / "moved checkout")
                failed = self.command("--version", ok=False)
                error = json.loads(failed.stderr)
                self.assertIn("error", error)
                if broken == "import":
                    self.assertEqual(error["recovery"], "richi config set dev false")
                shown = self.json_command("config", "show")
                self.assertTrue(shown["dev"])
                self.assertEqual(shown["runtime"]["mode"], "dev")
                disabled = self.json_command("config", "set", "dev", "false")
                self.assertFalse(disabled["dev"])
                self.assertEqual(self.command("--version").stdout.strip(), "Richi release-test")
                if broken == "missing":
                    (self.root / "moved checkout").rename(self.development)
                (self.dev_package / "memory.py").write_bytes(original)
                self.set_version(self.dev_package, "dev-alpha")
        self.assertFalse(self.database.exists())

    def test_switching_runtime_preserves_storage_schema_history_and_artifacts(self):
        self.json_command("init")
        self.json_command("project", "upsert", "--json", "-",
                          input_json={"id": "demo", "name": "Synthetic project"})
        entry = {"id": "note:runtime-fixture", "kind": "note", "title": "Runtime fixture",
                 "summary": "First observation", "project_ids": ["demo"],
                 "work_state": "done", "knowledge_state": "confirmed",
                 "sources": [{"reference": "test://runtime-selection"}]}
        self.json_command("entry", "put", "--json", "-", input_json=entry)
        first = self.json_command("entry", "get", entry["id"])
        entry.update(summary="Updated observation", expected_updated_at=first["updated_at"])
        self.json_command("entry", "put", "--json", "-", input_json=entry)
        history = self.json_command("entry", "get", entry["id"], "--history")
        self.assertGreater(len(history["history"]), 0)
        artifact = self.database.parent / "artifacts" / "git" / "synthetic-evidence.txt"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"historical source bytes\n")

        def snapshot():
            with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as connection, connection:
                schema = connection.execute("PRAGMA user_version").fetchone()[0]
                contents = tuple(connection.iterdump())
            return (schema, contents, hashlib.sha256(self.database.read_bytes()).hexdigest(),
                    hashlib.sha256(artifact.read_bytes()).hexdigest())

        baseline = snapshot()
        from richi import memory
        self.assertEqual(baseline[0], memory.SCHEMA)
        for enabled in (True, False):
            if enabled:
                result = self.enable_development()
            else:
                result = self.json_command("config", "set", "dev", "false")
            for key, value in self.original_config.items():
                self.assertEqual(result[key], value)
                self.assertEqual(json.loads(self.config.read_text(encoding="utf-8"))[key], value)
            self.assertEqual(self.json_command("check")["status"], "ok")
            self.assertEqual(self.json_command("entry", "get", entry["id"], "--history"), history)
            self.assertEqual(snapshot(), baseline)
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [self.database])
        self.assertEqual(self.bad_config.read_text(encoding="utf-8"), "not JSON")

    def test_abbreviated_config_selectors_cannot_change_runtime_selection(self):
        alternate = self.root / "development settings.json"
        alternate.write_text(json.dumps(dict(self.original_config, dev=True,
                                             development={"source": str(self.development)})),
                             encoding="utf-8")
        for args in (("--conf", alternate, "--version"),
                     ("map", "--conf", alternate, "--no-open")):
            with self.subTest(args=args):
                failed = self.command(*args, ok=False)
                self.assertTrue(json.loads(failed.stderr)["error"])
                self.assertEqual(failed.stdout, "")
        self.assertEqual(self.command("--version").stdout.strip(), "Richi release-test")
        self.assertFalse(self.database.exists())

    def test_map_rejects_removed_mode_flag_in_both_runtimes(self):
        for enabled in (False, True):
            if enabled:
                self.enable_development()
            for args in (("map", "--dev", "--no-open"), ("map", "serve", "--dev")):
                with self.subTest(dev=enabled, args=args):
                    failed = self.command(*args, ok=False)
                    self.assertIn("--dev", json.loads(failed.stderr)["error"])
        self.assertFalse(self.database.exists())


if __name__ == "__main__":
    unittest.main()
