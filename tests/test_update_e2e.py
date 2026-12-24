"""One real offline wheel lifecycle, isolated from the user's installation/data."""

import base64
import csv
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import venv
import zipfile

import richi
from richi import memory as richi_memory
import richi_bootstrap
import richi_launcher
from richi_launcher import maps

from cli_environment import cli_environment, synthetic_port


_REGISTRY_PATHS = """
import json
from richi_launcher import chats, workspaces
print(json.dumps([str(workspaces._registry_path()), str(chats._registry_path())]))
"""


class RefusedConnections:
    """Counts connections refused by a port, as a browser polling a map would see them.

    A map that hands its listening socket over never refuses one; connections
    made while it re-executes wait in its backlog for the new code.
    """

    def __init__(self, port):
        self.port, self.count, self.attempts = port, 0, 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stopped.wait(0.1):
            self.attempts += 1
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
            except ConnectionRefusedError:
                self.count += 1
            except OSError:
                pass

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exception):
        self.stopped.set()
        self.thread.join()


class RegistryPathTests(unittest.TestCase):
    def test_linux_registries_use_config_root_instead_of_workspace_data_root(self):
        with tempfile.TemporaryDirectory(prefix="richi-linux-registry-") as temporary:
            environment = cli_environment(temporary)
            result = subprocess.run([sys.executable, "-I", "-B", "-c",
                                     "import sys; sys.platform = 'linux'\n" + _REGISTRY_PATHS],
                                    env=environment, capture_output=True, text=True, check=True)
            config_root = Path(environment["XDG_CONFIG_HOME"]) / "richi"
            self.assertEqual(json.loads(result.stdout),
                             [str(config_root / name) for name in ("workspaces.json", "chat-workspaces.json")])
            self.assertNotEqual(config_root, Path(environment["XDG_DATA_HOME"]) / "richi")


# Feed bytes and OS scheduler registration are the only replacements: real
# release validation, staging, pip, self-check, activation and collection run.
# Starting in the selected interpreter preserves the mock across bootstrap's
# normal process replacement; direct public entry points are checked separately.
_OFFLINE_COMMAND = r'''
import json, os
from pathlib import Path
import sys
from unittest.mock import patch
import richi_bootstrap as bootstrap

ctx = bootstrap.context()
if (Path(ctx["root"]) / "state.json").exists():
    state = bootstrap.read_state(ctx)
    prefix = Path(state["generations"][state["current"]]["prefix"])
    if prefix != Path(sys.prefix).resolve():
        python = str(prefix / "bin" / "python")
        os.execve(python, [python, "-I", "-B", __file__, *sys.argv[1:]], dict(os.environ))

responses = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

def transfer(url, limit, write, asset=False, *, timeout=None):
    if url not in responses:
        raise AssertionError("Unexpected network request: " + url)
    data = Path(responses[url]).read_bytes()
    if len(data) > limit:
        raise AssertionError("Fixture exceeded the transport limit")
    write(data)
    return len(data)

with patch("richi_launcher.releases._transfer", side_effect=transfer), \
        patch("richi_launcher.update_scheduler.install", return_value={"status": "installed"}), \
        patch("richi_launcher.update_scheduler.remove", return_value={"status": "removed"}), \
        patch("richi_launcher.update_scheduler.status", return_value={
            "supported": True, "installed": True, "registered": True, "active": True,
            "enabled": True, "backend": "synthetic"}):
    raise SystemExit(bootstrap.main(sys.argv[2:]))
'''

# An updater that cannot hand off maps, like the frozen managers up to 1.1.0.
_FROZEN_UPDATE = _OFFLINE_COMMAND.replace(
    'with patch("richi_launcher.releases._transfer", side_effect=transfer), \\',
    'with patch("richi_launcher.maps.after_activation", side_effect=lambda result: result), \\\n'
    '        patch("richi_launcher.releases._transfer", side_effect=transfer), \\')
assert _FROZEN_UPDATE != _OFFLINE_COMMAND

# A rollback performed by such a manager: the previous generation swaps the
# pointer and nothing else. Like 1.0.1, the unchecked variant does not compare
# database schema support.
_FROZEN_ROLLBACK = r'''
import json, os
from pathlib import Path
import sys
import richi_bootstrap as bootstrap
if os.environ.get("SYNTHETIC_UNCHECKED_SCHEMAS"):
    bootstrap.require_schema_compatible = lambda current, target: None

ctx = bootstrap.context()
state = bootstrap.read_state(ctx)
prefix = Path(state["generations"][state["previous"]]["prefix"])
if prefix != Path(sys.prefix).resolve():
    python = str(prefix / "bin" / "python")
    os.execve(python, [python, "-I", "-B", __file__], dict(os.environ))
from richi_launcher import installation
print(json.dumps(installation.rollback()))
'''

# A script in the bundled skill: agents run it, Richi never imports it.
_SKILL_SCRIPT = {"richi_launcher/agent_skill/scripts/synthetic_helper.py": b"print('synthetic skill script')\n"}


def _compiled_path(source):
    # Not cache_from_source: some interpreters (Apple's Python 3.9) redirect it
    # outside isolated mode, while staging and every run use -I.
    return source.parent / "__pycache__" / (source.stem + "." + sys.implementation.cache_tag + ".pyc")


@unittest.skipUnless(sys.platform in {"darwin", "linux"}, "Managed updater supports macOS/Linux")
class UpdateWheelLifecycleTests(unittest.TestCase):
    def run_process(self, arguments, *, ok=True, timeout=90):
        result = subprocess.run([str(item) for item in arguments], env=self.environment,
                                cwd=self.root, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode == 0, ok,
                         "Command: " + repr(arguments) + "\n" + result.stdout + result.stderr)
        return result

    def console(self, *arguments, **kwargs):
        return self.run_process([self.console_path, *arguments], **kwargs)

    def console_json(self, *arguments):
        return json.loads(self.console(*arguments).stdout)

    def make_wheel(self, version, *, storage_schema=None, extra=None):
        files = {}
        for package in (richi, richi_launcher):
            directory = Path(package.__file__).resolve().parent
            for path in directory.rglob("*"):
                if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                    files[package.__name__ + "/" + path.relative_to(directory).as_posix()] = path.read_bytes()
        original = files["richi/__init__.py"].decode("utf-8")
        changed, count = re.subn(r'(?m)^__version__\s*=.*$', '__version__ = "' + version + '"', original)
        self.assertEqual(count, 1)
        files["richi/__init__.py"] = changed.encode("utf-8")
        if storage_schema is not None:
            # An older runtime whose newest storage schema is lower, as in 1.0.1.
            memory = files["richi/memory.py"].decode("utf-8")
            memory, count = re.subn(r"(?m)^SCHEMA = [0-9]+$", "SCHEMA = %d" % storage_schema, memory)
            self.assertEqual(count, 1)
            if storage_schema < 4:
                memory = "\n".join(line for line in memory.split("\n") if 'BASE / "tracker_schema.sql"' not in line)
            if storage_schema < 5:
                v5_setup = ('BASE / "board_schema.sql"', "graph.index_tracker_sources(conn)")
                memory = "\n".join(line for line in memory.split("\n")
                                   if not any(marker in line for marker in v5_setup))
            if storage_schema < 6:
                # This synthetic older wheel predates the artifact catalog and its registration.
                memory = memory.replace("        install_schema(conn, sys.modules[__name__], store_uuid)\n", "")
                memory = memory.replace('artifact_workspace.provision(settings, conn, "init", sys.modules[__name__])',
                                        "initialize(conn, database)")
            if storage_schema < 8:
                files.pop("richi/scenario_schema.sql")
                memory = "\n".join(line for line in memory.split("\n") if 'BASE / "scenario_schema.sql"' not in line)
            files["richi/memory.py"] = memory.encode()
        files["richi_bootstrap.py"] = Path(richi_bootstrap.__file__).read_bytes()
        files.update(extra or {})
        info = "richi-" + version + ".dist-info/"
        files[info + "METADATA"] = ("Metadata-Version: 2.1\nName: richi\nVersion: " + version
                                     + "\nRequires-Python: >=3.9\n\n").encode()
        files[info + "WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n\n"
        files[info + "entry_points.txt"] = b"[console_scripts]\nrichi = richi_bootstrap:main\n"
        files[info + "licenses/LICENSE.md"] = (Path(__file__).resolve().parents[1] / "LICENSE.md").read_bytes()
        record = io.StringIO(newline="")
        writer = csv.writer(record, lineterminator="\n")
        for name, data in sorted(files.items()):
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            writer.writerow((name, "sha256=" + digest, str(len(data))))
        writer.writerow((info + "RECORD", "", ""))
        files[info + "RECORD"] = record.getvalue().encode()
        wheel = self.root / ("richi-" + version + "-py3-none-any.whl")
        with zipfile.ZipFile(wheel, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in sorted(files.items()):
                archive.writestr(name, data)
        return wheel

    def feed_fixture(self, wheel, version, *, database_schemas=(1, 2)):
        data = wheel.read_bytes()
        filename = wheel.name
        manifest = {"format_version": 1, "version": version, "updater_protocol": 1,
                    "python_min": [3, 9], "database_schemas": list(database_schemas), "map_schema": 2,
                    "wheel": {"filename": filename, "sha256": hashlib.sha256(data).hexdigest(),
                              "size": len(data)}}
        base = "https://github.com/Hidanio/Richi/releases/"
        manifest_path = self.root / (version + "-manifest.json")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        manifest_url = base + "download/v" + version + "/richi-release.json"
        wheel_url = base + "download/v" + version + "/" + filename
        release = {"draft": False, "prerelease": False, "tag_name": "v" + version,
                   "html_url": base + "tag/v" + version, "assets": [
                       {"name": "richi-release.json", "state": "uploaded",
                        "size": manifest_path.stat().st_size, "browser_download_url": manifest_url},
                       {"name": filename, "state": "uploaded", "size": len(data),
                        "browser_download_url": wheel_url}]}
        release_path = self.root / (version + "-release.json")
        release_path.write_text(json.dumps(release), encoding="utf-8")
        responses = {"https://api.github.com/repos/Hidanio/Richi/releases/tags/v" + version: str(release_path),
                     "https://api.github.com/repos/Hidanio/Richi/releases/latest": str(release_path),
                     manifest_url: str(manifest_path), wheel_url: str(wheel)}
        response_path = self.root / (version + "-responses.json")
        response_path.write_text(json.dumps(responses), encoding="utf-8")
        return response_path

    def assert_compiled(self, site):
        """The staged release carries bytecode of every module, compiled once for this interpreter.

        Each file is bound to the exact bytes of its source, and compiling only
        added files: everything the wheel recorded keeps its hash. The bundled
        skill, given a script by the wheels here, stays as published.
        """
        site = Path(site)
        skill = site / "richi_launcher" / "agent_skill"
        sources = [site / "richi_bootstrap.py"] + [path for name in ("richi", "richi_launcher")
                                                   for path in sorted((site / name).rglob("*.py"))
                                                   if skill not in path.parents]
        self.assertIn(site / "richi_launcher" / "maps" / "__init__.py", sources)
        for source in sources:
            compiled = _compiled_path(source)
            # PEP 552 header: magic number, flags 0b11 (checked hash), source hash.
            self.assertEqual(compiled.read_bytes()[:16], importlib.util.MAGIC_NUMBER + b"\x03\x00\x00\x00"
                             + importlib.util.source_hash(source.read_bytes()), compiled)
        with (next(site.glob("richi-*.dist-info")) / "RECORD").open(newline="", encoding="utf-8") as stream:
            recorded = {name: digest for name, digest, _size in csv.reader(stream) if digest}
        for name, digest in recorded.items():
            actual = base64.urlsafe_b64encode(hashlib.sha256((site / name).read_bytes()).digest()).rstrip(b"=")
            self.assertEqual(digest, "sha256=" + actual.decode(), name)
        unrecorded = {path for path in [*(site / "richi").rglob("*"), *(site / "richi_launcher").rglob("*"),
                                        *(site / "__pycache__").glob("richi_bootstrap.*")]
                      if path.is_file() and path.relative_to(site).as_posix() not in recorded}
        self.assertEqual(unrecorded, {_compiled_path(source) for source in sources})
        self.assertTrue(list(skill.rglob("*.py")))
        self.assertEqual([path for path in skill.rglob("*") if path.name == "__pycache__" or path.suffix == ".pyc"], [])

    def assert_runs_compiled(self, record):
        """The release's interpreter, run as every Richi process runs it, loads that bytecode."""
        site = Path(record["site"])
        sources = {"richi_bootstrap": site / "richi_bootstrap.py", "richi.memory": site / "richi/memory.py",
                   "richi_launcher.cli": site / "richi_launcher/cli.py",
                   "richi_launcher.maps": site / "richi_launcher/maps/__init__.py"}
        loaded = self.run_process([Path(record["prefix"]) / "bin/python", "-I", "-B", "-v", "-c",
                                   "import " + ", ".join(sources)]).stderr
        for source in sources.values():
            self.assertIn("# {} matches {}\n".format(_compiled_path(source), source), loaded)
        # Compiling a source instead would report the source path itself.
        self.assertNotIn("# code object from " + str(site / "richi"), loaded)

    def assert_public_version(self, version):
        # Alpha intentionally has broken dev sources. Explicit default checks
        # the installed release while preserving the selected workspace/dev flag.
        arguments = ["--workspace", "default", "--version"]
        self.assertEqual(self.console(*arguments).stdout.strip(), "Richi " + version)
        self.assertEqual(self.run_process([self.python, "-I", "-B", "-m", "richi", *arguments]).stdout.strip(),
                         "Richi " + version)

    def test_project_memory_update_rollback_and_directory_migration(self):
        with tempfile.TemporaryDirectory(prefix="richi-skill-update-") as temporary:
            self.root = Path(temporary).resolve()
            self.environment = cli_environment(self.root, SHELL="/bin/zsh", RICHI_PORT=synthetic_port())
            legacy_skill = b"---\nname: project-memory\ndescription: Synthetic old skill\n---\n"
            older = self.make_wheel("0.1.0", extra={"richi_launcher/agent_skill/SKILL.md": legacy_skill})
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.python, self.console_path = seed / "bin/python", seed / "bin/richi"
            self.run_process([self.python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
                              "install", "--no-index", "--no-deps", "--no-compile", older])
            home = self.root / "cli-home"
            instructions = home / ".codex/AGENTS.md"
            instructions.parent.mkdir(parents=True)
            personal = b"# My instructions\r\nKeep the original line endings.\r\n"
            instructions.write_bytes(personal)
            agents = {"codex": ".agents", "claude": ".claude", "cursor": ".cursor",
                      "antigravity": ".gemini/config"}
            for agent in agents:
                self.console("setup", "--agent", agent, "--yes", "--no-path")
            offline = self.root / "offline.py"
            offline.write_text(_OFFLINE_COMMAND)

            def update(version):
                feed = self.feed_fixture(self.make_wheel(version), version)
                self.run_process([self.python, "-I", offline, feed, "update", "apply"])

            def check(directory, skill_name):
                self.assertTrue(instructions.read_bytes().startswith(personal))
                for agent, profile in agents.items():
                    status = self.console_json("setup", "--status", "--agent", agent)
                    parent = home / profile / "skills"
                    self.assertEqual((status["status"], status["changes"], status["skill"]),
                                     ("configured", [], str(parent / directory)))
                    self.assertEqual([p.name for p in parent.iterdir()], [directory])
                    skill = (parent / directory / "SKILL.md").read_text()
                    frontmatter = skill.split("---", 2)[1].splitlines()
                    self.assertIn("name: " + skill_name, frontmatter)
                    # Up to 1.2.0 the frozen manager checks this literal anywhere
                    # in the bundle before it will activate or roll back a release.
                    self.assertIn("name: project-memory", skill)

            legacy_instructions = instructions.read_bytes()
            check("project-memory", "project-memory")
            update("0.2.0")
            check("project-memory", "richi")
            self.console("update", "rollback")
            check("project-memory", "project-memory")
            self.assertEqual(instructions.read_bytes(), legacy_instructions)
            self.console("update", "rollback")  # Return to 0.2.0.
            update("0.3.0")
            check("richi", "richi")
            self.assertIn(b"`richi` skill", instructions.read_bytes())
            self.console("update", "rollback")
            check("richi", "richi")

    def test_current_schema_release_installs_in_place_and_blocks_rollback(self):
        for schema in (2, 7):
            with self.subTest(schema=schema):
                self.check_schema_update(schema)

    def check_schema_update(self, schema):
        # The manifest keeps the [1, 2] declaration that 1.0.1 updaters require;
        # the manager learns real support from the release's self-check.
        with tempfile.TemporaryDirectory(prefix="richi-schema-in-place-") as temporary:
            self.root = Path(temporary).resolve()
            # After an update the first command looks for maps on its port.
            self.environment = cli_environment(self.root, RICHI_PORT=synthetic_port())
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                self.environment.pop(key, None)
            older = self.make_wheel("0.1.0", storage_schema=schema)
            latest = self.make_wheel("0.2.0")
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.run_process([seed / "bin/python", "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                              "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", older])
            self.python, self.console_path = seed / "bin/python", seed / "bin/richi"
            runner = self.root / "offline_update.py"
            runner.write_text(_OFFLINE_COMMAND, encoding="utf-8")
            feed = self.feed_fixture(latest, "0.2.0")
            self.assertEqual(json.loads(self.run_process([self.python, "-I", "-B", runner, feed, "update", "check"]).stdout)["status"],
                             "update_available")
            self.console("workspace", "create", "example")
            self.console("--chat", "example:review", "chat", "bind", "example")
            store = self.console_json("--chat", "example:review", "init")
            self.assertEqual(store["schema_version"], schema)
            preference = self.root / "preference.json"
            preference.write_text(json.dumps({"id": "preference:branch", "kind": "note", "title": "Branch names",
                                              "summary": "Keep branch names short."}), encoding="utf-8")
            self.console("--chat", "example:review", "entry", "put", "--json", preference)
            updated = json.loads(self.run_process([self.python, "-I", "-B", runner, feed, "--chat", "example:review",
                                                   "update", "apply", "--review-preferences"]).stdout)
            self.assertEqual(updated["current"]["version"], "0.2.0")
            self.assertEqual(updated["current"]["database_schemas"], sorted(richi_memory.SUPPORTED_VERSIONS))
            review = updated["preference_review"]
            self.assertEqual(review["workspace"], "example")
            candidate, = review["candidates"]
            self.assertEqual((candidate["text"], candidate["scope"]), ("Keep branch names short.", "global"))
            self.assertEqual(self.console_json("--chat", "example:review", "rules", "show")["rules"], [])
            unbound = json.loads(self.run_process([self.python, "-I", "-B", runner, feed, "--chat", "example:unbound",
                                                   "update", "apply", "--review-preferences"]).stdout)
            self.assertEqual(unbound["status"], "already_current")
            self.assertEqual(unbound["preference_review"]["code"], "chat_workspace_required")
            self.assert_public_version("0.2.0")
            refused = self.run_process([self.python, "-I", "-B", runner, feed, "update", "rollback"], ok=False)
            self.assertIn("drops database schema support for " + str(schema + 1), refused.stdout + refused.stderr)
            self.assert_public_version("0.2.0")
            if schema == 7:
                result = self.console_json("--chat", "example:review", "migrate")
                self.assertEqual((result["from_version"], result["schema_version"]), (7, 8))
                self.assertTrue(self.console_json("--chat", "example:review", "scenario", "catalog")["execution_available"])

    def test_release_that_does_not_compile_is_refused_without_a_trace(self):
        with tempfile.TemporaryDirectory(prefix="richi-uncompilable-release-") as temporary:
            self.root = Path(temporary).resolve()
            self.environment = cli_environment(self.root, RICHI_PORT=synthetic_port())
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                self.environment.pop(key, None)
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.python, self.console_path = seed / "bin/python", seed / "bin/richi"
            self.run_process([self.python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                              "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile",
                              self.make_wheel("0.1.0")])
            root = Path(json.loads(self.run_process([self.python, "-I", "-B", "-c",
                "import json, richi_bootstrap; print(json.dumps(richi_bootstrap.context()))"]).stdout)["root"])
            runner = self.root / "offline_update.py"
            runner.write_text(_OFFLINE_COMMAND, encoding="utf-8")
            # The self-check imports only the main modules; compiling reads every one.
            broken = self.make_wheel("0.2.0", extra={"richi_launcher/synthetic_broken.py": b"def broken(:\n"})
            refused = self.run_process([self.python, "-I", "-B", runner, self.feed_fixture(broken, "0.2.0"),
                                        "update", "apply"], ok=False)
            self.assertIn("Release compilation failed", refused.stderr)
            self.assertIn("synthetic_broken.py", refused.stderr)
            self.assertFalse((root / "state.json").exists())
            self.assertEqual(list((root / "versions").iterdir()), [])
            self.assert_public_version("0.1.0")
            # A release that compiles installs next, and rollback returns to the seed.
            fixed = self.make_wheel("0.2.0", extra=_SKILL_SCRIPT)
            updated = json.loads(self.run_process([self.python, "-I", "-B", runner, self.feed_fixture(fixed, "0.2.0"),
                                                   "update", "apply"]).stdout)
            self.assertEqual(updated["status"], "updated", updated)
            self.assert_compiled(updated["current"]["site"])
            self.assert_runs_compiled(updated["current"])
            self.assert_public_version("0.2.0")
            rolled_back = self.console_json("update", "rollback")
            self.assertEqual((rolled_back["status"], rolled_back["current"]["generation"]), ("rolled_back", "seed"))
            self.assert_public_version("0.1.0")
            self.assert_compiled(rolled_back["previous"]["site"])

    def test_running_map_follows_every_activation_on_the_same_url(self):
        with tempfile.TemporaryDirectory(prefix="richi-map-handoff-") as temporary:
            self.root = Path(temporary).resolve()
            port = int(synthetic_port())
            # Every command addresses this ephemeral port, never a real map. The
            # map never follows by itself until the last step, so each step
            # proves who handed it off however slow the machine is.
            self.environment = cli_environment(self.root, RICHI_PORT=str(port),
                                               **{maps.GRACE_ENV: "3600"})
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                self.environment.pop(key, None)
            wheels = {version: self.make_wheel(version) for version in ("0.1.0", "0.2.0", "0.3.0", "0.4.0", "0.5.0")}
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.python, self.console_path = seed / "bin/python", seed / "bin/richi"
            self.run_process([self.python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                              "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", wheels["0.1.0"]])
            scripts = {}
            for name, text in (("offline", _OFFLINE_COMMAND), ("frozen", _FROZEN_UPDATE),
                               ("frozen-rollback", _FROZEN_ROLLBACK)):
                scripts[name] = self.root / (name + ".py")
                scripts[name].write_text(text, encoding="utf-8")

            def updater(name, *arguments):
                return json.loads(self.run_process([self.python, "-I", "-B", scripts[name], *arguments]).stdout)

            def health():
                return maps.read_health(port, timeout=2)

            def wait_for(version, timeout=30):
                deadline = time.monotonic() + timeout
                while True:
                    current = health()
                    if maps.is_map(current) and current["runtime"]["version"] == version:
                        return current
                    self.assertLess(time.monotonic(), deadline, "Map did not reach " + version + ": " + str(current))
                    time.sleep(0.1)

            def map_log():
                return "\n".join(path.read_text() for path in self.root.rglob("runtime/map-server.log"))

            def assert_handed_off(result, version, previous):
                self.assertFalse(result["restart_maps_required"], json.dumps(result) + "\n" + map_log())
                self.assertEqual([(entry["url"], entry["status"], entry["from_version"], entry["version"], entry["pid"])
                                  for entry in result["maps"]],
                                 [(maps.url(port), "restarted", previous, version, pid)])
                current = health()
                # The map re-executes itself: same process, same URL, new code and lease.
                self.assertEqual((current["pid"], current["runtime"]["version"]), (pid, version))
                return current

            self.console("init")
            started = self.console_json("map", "--no-open")
            self.assertEqual((started["status"], started["url"]), ("started", maps.url(port)))
            pid = started["pid"]
            try:
                self.assertEqual(health()["installation_generation"], "seed")
                # An unmanaged installation writes nothing to its data directory.
                self.assertEqual(list(self.root.rglob("installations")), [])
                with RefusedConnections(port) as refused:
                    applied = updater("offline", self.feed_fixture(wheels["0.2.0"], "0.2.0"), "update", "apply")
                self.assertEqual(applied["status"], "updated")
                current = assert_handed_off(applied, "0.2.0", "0.1.0")
                # The new code took over the listening socket: no connection was refused.
                self.assertIn("Took over the listening socket", map_log())
                self.assertEqual((refused.count, refused.attempts > 0), (0, True))
                self.assertEqual(current["installation_generation"], applied["current"]["generation"])
                # Once managed, the map registers, so updaters find it on any port.
                registry = Path(applied["root"]) / "maps" / ("%d.json" % port)
                self.assertEqual(json.loads(registry.read_text())["pid"], pid)
                self.assertNotIn("restart_maps_required", updater("offline", self.feed_fixture(
                    wheels["0.2.0"], "0.2.0"), "update", "check")["installation"])

                feed = self.feed_fixture(wheels["0.3.0"], "0.3.0")
                self.assertTrue(updater("offline", feed, "update", "auto", "enable", "--install")["auto_install"])
                installed = updater("offline", feed, "update", "auto", "run")
                self.assertEqual(installed["status"], "updated", installed)
                assert_handed_off(installed, "0.3.0", "0.2.0")
                # The seed's code was retired while no map leased it.
                self.assertFalse((Path(applied["previous"]["site"]) / "richi/memory.py").exists())

                rolled_back = self.console_json("update", "rollback")
                self.assertEqual(rolled_back["status"], "rolled_back")
                assert_handed_off(rolled_back, "0.2.0", "0.3.0")

                # A frozen updater activates 0.4.0 and leaves the map behind. The
                # first command of the new generation asks it to switch, once,
                # without waiting for it.
                frozen = updater("frozen", self.feed_fixture(wheels["0.4.0"], "0.4.0"), "update", "apply")
                self.assertEqual(frozen["status"], "updated")
                self.assertNotIn("maps", frozen)
                self.assertEqual(health()["runtime"]["version"], "0.2.0")
                self.console("--version")
                marker = json.loads((Path(frozen["root"]) / "maps" / "handoff.json").read_text())
                self.assertEqual((marker["generation"], marker["scanned"], marker["pending"]),
                                 (frozen["current"]["generation"], [port], []))
                self.assertEqual([(entry["status"], entry["from_version"]) for entry in marker["maps"]],
                                 [("requested", "0.2.0")])
                self.assertEqual(wait_for("0.4.0")["pid"], pid)

                # The desktop shortcut runs richi map right after a frozen
                # update: it asks the map to switch in place on the same URL.
                self.assertEqual(updater("frozen", self.feed_fixture(wheels["0.5.0"], "0.5.0"),
                                         "update", "apply")["status"], "updated")
                with RefusedConnections(port) as refused:
                    shortcut = self.console_json("map", "--no-open")
                self.assertEqual((shortcut["status"], shortcut["url"], shortcut["pid"]),
                                 ("restarted", maps.url(port), pid))
                self.assertEqual(refused.count, 0)
                self.assertEqual((shortcut["previous"]["version"], health()["runtime"]["version"]), ("0.4.0", "0.5.0"))

                # A frozen rollback runs no Richi command at all: the map notices
                # the installation change and follows it by itself after a grace.
                self.environment[maps.GRACE_ENV] = "1"
                restarted = self.console_json("map", "restart", "--no-open")
                self.assertEqual((restarted["status"], restarted["previous"]["pid"]), ("restarted", pid))
                pid = restarted["pid"]
                self.assertEqual(updater("frozen-rollback")["status"], "rolled_back")
                self.assertEqual(wait_for("0.4.0")["pid"], pid)
                self.assertEqual(self.console_json("map", "--no-open")["status"], "existing")
            finally:
                current = health()
                if maps.is_map(current) and current["pid"] == pid:
                    stopped = self.console_json("map", "stop")
                    self.assertEqual((stopped["status"], stopped["pid"], stopped["exited"]), ("stopped", pid, True))
            self.assertTrue(maps.port_free(port))
            cleaned = self.console_json("update", "cleanup")
            self.assertEqual(cleaned["cleanup"]["deferred"], [])
            self.assertEqual(len(list((Path(cleaned["root"]) / "versions").iterdir())), 2)

    def test_running_map_keeps_its_version_when_the_current_release_cannot_read_the_store(self):
        with tempfile.TemporaryDirectory(prefix="richi-map-schema-") as temporary:
            self.root = Path(temporary).resolve()
            port = int(synthetic_port())
            self.environment = cli_environment(self.root, RICHI_PORT=str(port), **{maps.GRACE_ENV: "1"})
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                self.environment.pop(key, None)
            older, newer = self.make_wheel("0.1.0", storage_schema=2), self.make_wheel("0.2.0")
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.python, self.console_path = seed / "bin/python", seed / "bin/richi"
            self.run_process([self.python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                              "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", older])
            offline, rollback = self.root / "offline.py", self.root / "unchecked-rollback.py"
            offline.write_text(_OFFLINE_COMMAND, encoding="utf-8")
            rollback.write_text(_FROZEN_ROLLBACK, encoding="utf-8")
            self.console("init")
            self.assertEqual(json.loads(self.run_process([self.python, "-I", "-B", offline, self.feed_fixture(
                newer, "0.2.0"), "update", "apply"]).stdout)["status"], "updated")
            self.console("backup")
            self.assertEqual(self.console_json("migrate")["schema_version"], richi_memory.SCHEMA)
            started = self.console_json("map", "--no-open")
            pid = started["pid"]
            log = next(self.root.rglob("runtime/map-server.log"))
            try:
                # Like 1.0.1, this rollback does not compare schema support.
                swapped = subprocess.run([str(self.python), "-I", "-B", str(rollback)],
                                         env=dict(self.environment, SYNTHETIC_UNCHECKED_SCHEMAS="1"),
                                         cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True,
                                         text=True, timeout=90)
                self.assertEqual(swapped.returncode, 0, swapped.stdout + swapped.stderr)
                self.assertEqual(json.loads(swapped.stdout)["current"]["version"], "0.1.0")
                refusal = "cannot read database schema %d" % richi_memory.SCHEMA
                deadline = time.monotonic() + 20
                while refusal not in log.read_text():
                    self.assertLess(time.monotonic(), deadline, log.read_text())
                    time.sleep(0.1)
                # The map keeps serving the store on its version instead of exiting.
                time.sleep(2)
                current = maps.read_health(port, timeout=2)
                self.assertEqual((current["pid"], current["runtime"]["version"]), (pid, "0.2.0"))
                self.assertEqual(log.read_text().count(refusal), 1)
                # Rolling forward again needs no restart.
                forward = self.console_json("update", "rollback")
                self.assertEqual((forward["current"]["version"], forward["restart_maps_required"]), ("0.2.0", False))
                self.assertEqual([(entry["status"], entry["pid"], entry["version"]) for entry in forward["maps"]],
                                 [("current", pid, "0.2.0")])
                self.assertEqual(maps.read_health(port, timeout=2)["pid"], pid)
            finally:
                current = maps.read_health(port, timeout=2)
                if maps.is_map(current) and current["pid"] == pid:
                    self.assertEqual(self.console_json("map", "stop")["status"], "stopped")

    def test_running_map_keeps_its_version_while_a_setup_journal_waits_for_recovery(self):
        with tempfile.TemporaryDirectory(prefix="richi-map-journal-") as temporary:
            self.root = Path(temporary).resolve()
            port = int(synthetic_port())
            # The map follows only when asked, so the journal is in place by then.
            self.environment = cli_environment(self.root, RICHI_PORT=str(port), **{maps.GRACE_ENV: "3600"})
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                self.environment.pop(key, None)
            older, newer = self.make_wheel("0.1.0"), self.make_wheel("0.2.0")
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.python, self.console_path = seed / "bin/python", seed / "bin/richi"
            self.run_process([self.python, "-I", "-B", "-m", "pip", "--isolated", "--disable-pip-version-check",
                              "install", "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", older])
            offline, rollback = self.root / "offline.py", self.root / "frozen-rollback.py"
            offline.write_text(_OFFLINE_COMMAND, encoding="utf-8")
            rollback.write_text(_FROZEN_ROLLBACK, encoding="utf-8")
            self.console("init")
            root = json.loads(self.run_process([self.python, "-I", "-B", offline, self.feed_fixture(
                newer, "0.2.0"), "update", "apply"]).stdout)["root"]
            journal, marker = Path(root) / "setup-pending.json", Path(root) / "maps" / "handoff.json"
            pid = self.console_json("map", "--no-open")["pid"]
            log = next(self.root.rglob("runtime/map-server.log"))

            def wait_until_kept(times):
                """Wait until the map has logged this many times that the journal keeps it on its version."""
                deadline = time.monotonic() + 20
                while log.read_text().count("waiting for recovery") < times:
                    self.assertLess(time.monotonic(), deadline, log.read_text())
                    time.sleep(0.1)
            try:
                swapped = json.loads(self.run_process([self.python, "-I", "-B", rollback]).stdout)
                self.assertEqual(swapped["current"]["version"], "0.1.0")
                # An interrupted setup whose file was edited afterwards: recovery
                # refuses to overwrite the edit, so ordinary commands fail, while
                # --version, which skips recovery like all help, still works.
                edited = self.root / "instructions.md"
                edited.write_text("edited after the crash\n", encoding="utf-8")
                change = {"path": str(edited), "before": {"kind": "absent"},
                          "after": {"kind": "file", "data": base64.b64encode(b"managed\n").decode(), "mode": 0o600}}
                journal.write_text(json.dumps({"format_version": 1, "root": root, "generation": None,
                                               "committed": False, "operations": [change]}), encoding="utf-8")
                self.assertIn("Cannot recover setup journal", self.console("status", ok=False).stderr)
                self.assertEqual(self.console("--version").stdout.strip(), "Richi 0.1.0")
                # A conflicting edit cannot prevent inspection or revocation.
                feed = self.feed_fixture(newer, "0.2.0")
                def update(*args):
                    command = [self.python, "-I", "-B", offline, feed, "update", *args]
                    return json.loads(self.run_process(command).stdout)
                before = journal.read_bytes()
                self.assertEqual(update("check")["status"], "update_available")
                self.assertTrue(update("auto", "enable", "--install")["auto_install"])
                self.assertTrue(update("auto", "status")["enabled"])
                self.assertFalse(update("auto", "disable")["enabled"])
                self.assertEqual(update("auto", "run")["status"], "disabled")
                self.assertEqual(journal.read_bytes(), before)
                self.assertEqual(edited.read_text(), "edited after the crash\n")
                # It hands off no map: the map's own command would fail on the journal.
                self.assertFalse(marker.exists())
                # Asked directly, the map keeps serving on its version instead.
                self.assertIsNone(maps.request_handoff(port, maps.read_health(port, timeout=2)))
                wait_until_kept(1)
                time.sleep(2)
                current = maps.read_health(port, timeout=2)
                self.assertEqual((current["pid"], current["runtime"]["version"]), (pid, "0.2.0"))
                # Once the edit is reconciled, the next knowledge command recovers
                # the journal and then asks the map, which switches in place at
                # once rather than at its next recheck.
                edited.unlink()
                self.console("project", "list")
                self.assertFalse(journal.exists())
                self.assertEqual([(entry["status"], entry["from_version"])
                                  for entry in json.loads(marker.read_text())["maps"]], [("requested", "0.2.0")])
                # The map's grace is an hour, so only the request can switch it.
                deadline = time.monotonic() + maps.HANDOFF_TIMEOUT
                while True:
                    current = maps.read_health(port, timeout=2)
                    if maps.is_map(current) and current["installation_generation"] == swapped["current"]["generation"]:
                        break
                    self.assertLess(time.monotonic(), deadline, log.read_text())
                    time.sleep(0.1)
                self.assertEqual((current["pid"], current["runtime"]["version"]), (pid, "0.1.0"))
                # So does richi map, the desktop shortcut: after the next frozen
                # rollback, with a journal that recovery accepts, it switches the
                # map in place instead of waiting for it and then replacing it.
                swapped = json.loads(self.run_process([self.python, "-I", "-B", rollback]).stdout)
                self.assertEqual(swapped["current"]["version"], "0.2.0")
                journal.write_text(json.dumps({"format_version": 1, "root": root, "generation": None,
                                               "committed": False, "operations": []}), encoding="utf-8")
                # First the map finds the journal, as it would after its grace.
                self.assertIsNone(maps.request_handoff(port, current))
                wait_until_kept(2)
                shortcut = self.console_json("map", "--no-open")
                self.assertFalse(journal.exists())
                self.assertEqual((shortcut["status"], shortcut["pid"], shortcut["previous"]),
                                 ("restarted", pid, {"pid": pid, "version": "0.1.0", "exited": False}))
            finally:
                # After a failure above, the journal would refuse map stop too,
                # and richi map may have replaced the map with another process.
                journal.unlink(missing_ok=True)
                if maps.is_map(maps.read_health(port, timeout=2)):
                    self.assertEqual(self.console_json("map", "stop")["status"], "stopped")

    def test_real_wheels_update_prune_and_recover_without_changing_workspaces(self):
        with tempfile.TemporaryDirectory(prefix="richi-wheel-lifecycle-") as temporary:
            self.root = Path(temporary).resolve()
            # After an update the first command looks for maps on its port.
            self.environment = cli_environment(self.root, RICHI_PORT=synthetic_port())
            for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
                self.environment.pop(key, None)
            wheels = {version: self.make_wheel(version, extra=_SKILL_SCRIPT)
                      for version in ("0.1.0", "0.2.0", "0.3.0", "0.4.0")}
            seed = self.root / "seed"
            venv.EnvBuilder(with_pip=True, symlinks=True).create(str(seed))
            self.python = seed / "bin/python"
            self.console_path = seed / "bin/richi"
            self.run_process([self.python, "-I", "-B", "-m", "pip", "--isolated",
                              "--disable-pip-version-check", "install", "--no-index", "--no-deps",
                              "--no-cache-dir", "--no-compile", wheels["0.1.0"]])
            paths = json.loads(self.run_process([self.python, "-I", "-B", "-c",
                "import json, richi_bootstrap; from richi_launcher.config import _platform_dirs; "
                "print(json.dumps({'context': richi_bootstrap.context(), 'dirs': list(map(str, _platform_dirs()))}))"
            ]).stdout)
            context = paths["context"]
            config_dir = Path(paths["dirs"][0])
            alpha = self.console_json("workspace", "create", "alpha")
            self.console("--workspace", "alpha", "config", "set", "development.source", self.root / "missing-dev")
            self.console("--workspace", "alpha", "config", "set", "dev", "true")
            self.console("workspace", "use", "alpha")
            self.console("--chat", "wheel-lifecycle", "chat", "bind", "alpha")
            database = Path(alpha["database"])
            # A sentinel catches even an attempted SQLite migration/open/write.
            database.write_bytes(b"Synthetic workspace bytes: updater must never open this file\n")
            default_config = config_dir / "config.json"
            default_config.write_text('{"dev": false}\n', encoding="utf-8")
            protected_paths = [default_config, Path(alpha["config_file"]), database,
                               config_dir / "workspaces.json", config_dir / "chat-workspaces.json"]
            protected = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in protected_paths}
            console_bytes = self.console_path.read_bytes()
            bootstrap_path = Path(context["bootstrap"])
            bootstrap_bytes = bootstrap_path.read_bytes()
            self.assert_public_version("0.1.0")
            runner = self.root / "offline_update.py"
            runner.write_text(_OFFLINE_COMMAND, encoding="utf-8")
            results = []
            for version in ("0.2.0", "0.3.0", "0.4.0"):
                response_path = self.feed_fixture(wheels[version], version)
                if version == "0.3.0":
                    # Plain enable checks releases without changing the current
                    # version or collecting its previous seed. Omit wheel bytes
                    # from the feed so even an attempted download fails.
                    managed_root = Path(context["root"])
                    state_path = managed_root / "state.json"
                    before_state = (state_path.read_bytes(), state_path.stat().st_mtime_ns)
                    before_versions = sorted(path.name for path in (managed_root / "versions").iterdir())
                    runtime_paths = [Path(context["site"]) / "richi/memory.py",
                                     Path(context["site"]) / "richi_launcher/cli.py",
                                     Path(results[-1]["current"]["site"]) / "richi/memory.py"]
                    before_runtime = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in runtime_paths}
                    check_responses = json.loads(response_path.read_text())
                    check_responses = {url: path for url, path in check_responses.items() if not url.endswith(".whl")}
                    check_feed = self.root / "check-only-responses.json"
                    check_feed.write_text(json.dumps(check_responses))
                    enabled = json.loads(self.run_process([self.python, "-I", "-B", runner, check_feed,
                                                          "update", "auto", "enable"]).stdout)
                    self.assertEqual(enabled["status"], "enabled")
                    self.assertFalse(enabled["auto_install"])
                    available = json.loads(self.run_process([self.python, "-I", "-B", runner, check_feed,
                                                            "update", "auto", "run"]).stdout)
                    self.assertEqual(available["status"], "update_available", available)
                    self.assertEqual(available["version"], version)
                    self.assertEqual(available["action"], "richi update apply --version 0.3.0")
                    self.assert_public_version("0.2.0")
                    self.assertEqual(self.console_json("update", "auto", "run")["status"], "not_due")
                    self.assertEqual((state_path.read_bytes(), state_path.stat().st_mtime_ns), before_state)
                    self.assertEqual(sorted(path.name for path in (managed_root / "versions").iterdir()), before_versions)
                    self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in runtime_paths}, before_runtime)
                    self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in protected_paths}, protected)
                    # The explicit manual apply below remains available while
                    # the background policy only checks for releases.
                if version == "0.4.0":
                    enabled = json.loads(self.run_process([self.python, "-I", "-B", runner, response_path,
                                                          "update", "auto", "enable", "--install", "--interval", "6h"]).stdout)
                    self.assertEqual(enabled["status"], "enabled")
                    self.assertTrue(enabled["auto_install"])
                    self.assertEqual(enabled["interval_seconds"], 21600)
                    self.assertEqual(enabled["installation"]["current"]["version"], "0.3.0")
                    applied = json.loads(self.run_process([self.python, "-I", "-B", runner, response_path,
                                                          "update", "auto", "run"]).stdout)
                    self.assertEqual(applied["status"], "updated", applied)
                    self.assertEqual(applied["version"], version)
                    # A new public invocation selects the activated generation
                    # and returns locally without querying the offline feed.
                    self.assertEqual(self.console_json("update", "auto", "run")["status"], "not_due")
                    checked = json.loads(self.run_process([self.python, "-I", "-B", runner, response_path,
                                                          "update", "check"]).stdout)
                    self.assertEqual(checked["status"], "up_to_date")
                    result = checked["installation"]
                else:
                    result = json.loads(self.run_process([self.python, "-I", "-B", runner, response_path,
                                                          "update", "apply", "--version", version]).stdout)
                    self.assertEqual(result["status"], "updated", result)
                    self.assertEqual(result["cleanup"]["failures"], [])
                self.assertEqual(result["current"]["version"], version)
                results.append(result)
                self.assert_compiled(result["current"]["site"])
                self.assert_public_version(version)
                if version != "0.2.0":
                    self.assertFalse((Path(context["site"]) / "richi_launcher").exists())
                    self.assertFalse((Path(context["site"]) / "richi/memory.py").exists())
                    self.assertTrue((Path(context["site"]) / "richi/__main__.py").is_file())
            last = results[-1]
            self.assertEqual(last["previous"]["version"], "0.3.0")
            self.assertEqual(last["retired"], [])
            self.assertFalse(Path(results[0]["current"]["prefix"]).exists())
            self.assertEqual(len(list((Path(context["root"]) / "versions").iterdir())), 2)
            self.assert_runs_compiled(last["current"])
            # Destroy current launcher imports. The unchanged original bootstrap
            # must route rollback through the previous healthy generation.
            broken_cli = Path(last["current"]["site"]) / "richi_launcher/cli.py"
            compiled_cli = _compiled_path(broken_cli).read_bytes()
            generation_files = sorted(Path(last["current"]["prefix"]).rglob("*"))
            broken_cli.write_text("raise RuntimeError('synthetic broken current launcher')\n", encoding="utf-8")
            broken = self.console("--workspace", "default", "--version", ok=False)
            # The changed source ran instead of its bytecode, and -B kept the
            # release unwritten: nothing replaced that bytecode or joined it.
            self.assertIn("synthetic broken current launcher", broken.stderr)
            self.assertEqual(_compiled_path(broken_cli).read_bytes(), compiled_cli)
            self.assertEqual(sorted(Path(last["current"]["prefix"]).rglob("*")), generation_files)
            recovered = self.console("--compact-json", "--chat=wheel-lifecycle", "update", "rollback")
            rollback = json.loads(recovered.stdout)
            self.assertEqual(recovered.stdout, json.dumps(rollback, ensure_ascii=False,
                                                         separators=(",", ":")) + "\n")
            self.assertEqual(rollback["status"], "rolled_back")
            self.assertEqual(rollback["current"]["version"], "0.3.0")
            self.assert_compiled(rollback["current"]["site"])
            self.assert_public_version("0.3.0")
            paused = self.console_json("update", "auto", "run")
            self.assertEqual(paused["status"], "paused")
            self.assertEqual(paused["pause"]["reason"], "manual_rollback")
            auto_state = json.loads((Path(context["root"]) / "auto-state.json").read_text())
            self.assertEqual([entry["status"] for entry in auto_state["history"]], ["update_available", "updated"])
            self.assertEqual(auto_state["history"][0]["version"], "0.3.0")
            self.assertEqual(auto_state["history"][0]["action"], "richi update apply --version 0.3.0")
            self.assertEqual(auto_state["history"][1]["version"], "0.4.0")
            self.assertEqual(self.console_path.read_bytes(), console_bytes)
            self.assertEqual(bootstrap_path.read_bytes(), bootstrap_bytes)
            self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in protected_paths}, protected)
            self.assertFalse(database.with_name(database.name + "-wal").exists())
            self.assertFalse(database.with_name(database.name + "-shm").exists())


if __name__ == "__main__":
    unittest.main()
