"""Pausing and resuming a background map around exclusive store operations."""

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from richi import agents, artifact_workspace, launch_map, map_access, private_files, serve
from richi_launcher import workspaces
from richi_launcher.config import ConfigError, resolve_settings
from richi_launcher.runtime import current_runtime


def clean_environment(test, home):
    patch = mock.patch.dict(os.environ, {"HOME": str(home)})
    patch.start()
    test.addCleanup(patch.stop)
    for key in [key for key in os.environ if key.startswith("RICHI_")
                or key in {"CODEX_THREAD_ID", "CLAUDECODE", "CURSOR_AGENT", "ANTIGRAVITY_AGENT",
                           "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_APP_DATA_DIR", "XDG_CONFIG_HOME",
                           "XDG_DATA_HOME"}]:
        del os.environ[key]
    agents.forget_settings()
    test.addCleanup(agents.forget_settings)


class Temporary(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="richi-map-pause-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        clean_environment(self, self.root / "home")


class ResumedMapEnvironmentTests(Temporary):
    def named_workspace_without_data_dir(self):
        workspaces.create_workspace("alpha")
        config = Path(workspaces.choose_config(workspace="alpha")[0])
        raw = json.loads(config.read_text(encoding="utf-8"))
        raw.pop("data_dir")
        config.write_text(json.dumps(raw), encoding="utf-8")
        return config, config.parent / "memory.sqlite3"

    def test_named_workspace_selected_through_config_keeps_its_data_dir(self):
        config, database = self.named_workspace_without_data_dir()
        # The command that paused the map selected other storage.
        os.environ.update(RICHI_DATA_DIR=str(self.root / "caller"), RICHI_DB=str(self.root / "x.db"),
                          RICHI_PORT="9999")
        environment = launch_map._map_environment(config, "alpha", True, clean_env_overrides=True,
                                                  data_dir=config.parent)
        self.assertEqual(environment["RICHI_DATA_DIR"], str(config.parent))
        self.assertNotIn("RICHI_DB", environment)
        self.assertNotIn("RICHI_PORT", environment)
        self.assertNotIn("RICHI_WORKSPACE", environment)
        self.assertEqual(environment[serve.RESUMED_ENV], "1")
        # The map is started with --config and --db, as richi map starts it.
        settings = resolve_settings(db=str(database), config_file=str(config), environ=environment)
        self.assertEqual((settings.workspace, settings.data_dir), ("alpha", config.parent))
        # Without RICHI_DATA_DIR, the data directory would fall back to the default workspace.
        environment.pop("RICHI_DATA_DIR")
        fallback = resolve_settings(db=str(database), config_file=str(config), environ=environment)
        self.assertNotEqual(fallback.data_dir, config.parent)

    def test_without_config_the_map_runs_as_default_workspace(self):
        config, database = self.named_workspace_without_data_dir()
        environment = launch_map._map_environment(None, "alpha", False, clean_env_overrides=True,
                                                  data_dir=config.parent)
        self.assertEqual(environment["RICHI_WORKSPACE"], "default")
        settings = resolve_settings(db=str(database), environ=environment)
        self.assertEqual(settings.data_dir, config.parent)
        # A named workspace selected by name refuses --db and RICHI_DATA_DIR.
        with self.assertRaises(ConfigError):
            resolve_settings(db=str(database), workspace="alpha", environ=environment)

    def test_an_ordinary_start_keeps_the_callers_environment(self):
        os.environ["RICHI_DATA_DIR"] = str(self.root / "selected")
        environment = launch_map._map_environment(None, None, False)
        self.assertEqual(environment["RICHI_DATA_DIR"], str(self.root / "selected"))
        self.assertNotIn(serve.RESUMED_ENV, environment)

    def test_registered_directory_wins_over_reported_one(self):
        database = self.root / "memory.sqlite3"
        with mock.patch.object(artifact_workspace, "registry", return_value={}), \
                mock.patch.object(artifact_workspace, "database_registration",
                                  return_value=("alpha", {"data_dir": str(self.root / "registered")})):
            self.assertEqual(launch_map._resume_data_dir(database, str(self.root / "reported"), None),
                             self.root / "registered")
        with mock.patch.object(artifact_workspace, "registry", return_value={}), \
                mock.patch.object(artifact_workspace, "database_registration", return_value=(None, None)):
            self.assertEqual(launch_map._resume_data_dir(database, str(self.root / "reported"), None),
                             self.root / "reported")

    def test_started_map_is_recognized_without_the_map_protocol(self):
        database = self.root / "memory.sqlite3"
        runtime = current_runtime()
        health = {"application": "project-memory-map", "database": str(database), "runtime": runtime.as_dict(),
                  "config_file": str(self.root / "config.json")}
        with mock.patch.object(launch_map, "maps", None), mock.patch.object(launch_map, "foreign_answer",
                                                                            return_value=None), \
                mock.patch.object(launch_map, "read_health", return_value=health):
            self.assertTrue(launch_map._started_healthy(1, database, runtime, None, False))
            self.assertFalse(launch_map._started_healthy(1, self.root / "other.sqlite3", runtime, None, False))


class ResumePortTests(unittest.TestCase):
    def test_paused_port_first_then_near_it_skipping_reserved(self):
        free = {8770, 8771, 9001}
        with mock.patch.object(launch_map, "available", side_effect=lambda port: port in free), \
                mock.patch.object(launch_map, "_store_restarts", return_value=([], [9001])):
            # Anchored at the paused map's port, not the configured range of the calling command.
            self.assertEqual(launch_map._resume_port(9000, 8765, Path("/db")), 8770)
        with mock.patch.object(launch_map, "available", side_effect=lambda port: port in {9000, 8765}), \
                mock.patch.object(launch_map, "_store_restarts", return_value=([], [])):
            self.assertEqual(launch_map._resume_port(9000, 8765, Path("/db")), 9000)
        with mock.patch.object(launch_map, "available", return_value=False), \
                mock.patch.object(launch_map, "_store_restarts", return_value=([], [])):
            self.assertIsNone(launch_map._resume_port(9000, 8765, Path("/db")))


@unittest.skipIf(launch_map.maps is None, "the installed launcher has no map protocol")
class PauseLoopTests(Temporary):
    def setUp(self):
        super().setUp()
        self.database = self.root / "store" / "memory.sqlite3"
        self.database.parent.mkdir()
        self.database.touch()
        self.settings = SimpleNamespace(database=self.database, port=8765)

    def run_pause(self, scans, notices=(), fail=False):
        calls, settled = [], []

        def pause(database, resolved, guards, first_port, paused, *, can_read_secret):
            result = scans[len(calls)]
            calls.append(first_port)
            paused.extend(result.get("paused", ()))
            return list(result.get("retry", ()))

        stderr = io.StringIO()
        with mock.patch.object(launch_map, "_pause_matching_maps", side_effect=pause), \
                mock.patch.object(launch_map, "_settle", side_effect=settled.append), \
                mock.patch.object(launch_map, "_resume_paused_maps", return_value=list(notices)) as resume, \
                contextlib.redirect_stderr(stderr):
            if fail:
                with self.assertRaises(ValueError):
                    with launch_map.pause_for_exclusive(self.settings):
                        raise ValueError("the operation failed")
            else:
                with launch_map.pause_for_exclusive(self.settings) as paused:
                    self.assertTrue(paused)
        return calls, settled, resume, stderr.getvalue()

    def test_a_reexecuting_map_is_checked_again_after_another_was_paused(self):
        first = (8765, None, False, None, None, None)
        second = (8766, None, False, None, None, None)
        calls, settled, resume, _ = self.run_pause([{"paused": [first], "retry": [8766, 8767]}, {"paused": [second]}])
        self.assertEqual(len(calls), 2)
        self.assertEqual(settled, [8766, 8767])
        self.assertEqual([item[0] for item in resume.call_args.args[0]], [8765, 8766])

    def test_notices_only_after_a_successful_operation(self):
        paused = [{"paused": [(8765, None, False, None, None, None)]}]
        *_, printed = self.run_pause(paused, notices=["the map moved"])
        self.assertIn("Richi: the map moved", printed)
        *_, printed = self.run_pause(paused, notices=["the map moved"], fail=True)
        self.assertEqual(printed, "")

    def test_an_unready_store_is_not_restarted(self):
        with mock.patch.object(launch_map, "database_schema", return_value=0), \
                mock.patch.object(launch_map, "_start") as start:
            notices = launch_map._resume_paused_maps([(8765, None, False, None, None, None)], self.database,
                                                     8765, self.settings, self.root)
        start.assert_not_called()
        self.assertEqual(len(notices), 1)


class SecretCaptureTests(Temporary):
    def test_key_of_a_map_started_under_another_spelling(self):
        directory = self.root / "Databases"
        directory.mkdir()
        started_as, selected = directory / "LEGACY.SQLITE3", directory / "Legacy.sqlite3"
        map_access._store_secret(started_as, "a" * 64)
        health = {"database": str(started_as), "pid": os.getpid()}
        self.assertEqual(launch_map._capture_secret(selected, health), "a" * 64)
        self.assertIsNone(launch_map._capture_secret(selected, {"database": "relative", "pid": os.getpid()}))

    def test_ports_recorded_under_any_spelling_are_candidates(self):
        directory = self.root / "Databases"
        directory.mkdir()
        map_access.record_port(directory / "LEGACY.SQLITE3", 19900)
        map_access.record_port(directory / "Legacy.sqlite3", 19901)
        self.assertEqual(sorted(map_access.recorded_ports(directory / "Legacy.sqlite3")), [19900, 19901])
        self.assertEqual(map_access.recorded_ports(self.root / "missing" / "db"), [])


class StagedKeyTests(Temporary):
    def setUp(self):
        super().setUp()
        self.database = self.root / "memory.sqlite3"
        self.staged = map_access.handoff_secret_path(self.database, create=True)
        self.key = map_access.secret_path(self.database)

    def stage(self, **record):
        value = dict({"port": 8765, "secret": "c" * 64, "expires": 4102444800.0}, **record)
        private_files.replace(self.staged, json.dumps(value))

    def previous_key(self, pid=999999):
        private_files.replace(map_access.secret_path(self.database, create=True),
                              json.dumps({"pid": pid, "secret": "b" * 64}))

    def test_staged_key_is_claimed_once_on_its_port(self):
        self.stage()
        map_access.resume_secret(self.database, 8765)
        self.assertEqual(map_access.secret(self.database), "c" * 64)
        self.assertFalse(self.staged.exists())

    def test_key_staged_for_another_port_is_left_to_that_map(self):
        self.stage(port=8770)
        self.previous_key()
        map_access.resume_secret(self.database, 8765)
        self.assertIsNone(map_access.secret(self.database))
        self.assertTrue(self.staged.exists())
        self.assertTrue(self.key.exists())

    def test_expired_or_damaged_staging_ends_the_previous_key(self):
        for name, write in (("expired", lambda: self.stage(expires=1.0)),
                            ("damaged", lambda: private_files.replace(self.staged, "{not json")),
                            ("bad token", lambda: self.stage(secret="z" * 64))):
            with self.subTest(name):
                write()
                self.previous_key()
                map_access.resume_secret(self.database, 8765)
                self.assertIsNone(map_access.secret(self.database))
                self.assertFalse(self.staged.exists())
                self.assertFalse(self.key.exists())

    def test_a_link_in_place_of_the_staging_is_removed_not_followed(self):
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"port": 8765, "secret": "c" * 64, "expires": 4102444800.0}))
        os.symlink(target, self.staged)
        map_access.resume_secret(self.database, 8765)
        self.assertIsNone(map_access.secret(self.database))
        self.assertFalse(os.path.lexists(self.staged))
        self.assertTrue(target.exists())

    def test_redeeming_a_ticket_drops_a_leftover_staging(self):
        self.stage()
        self.assertRegex(map_access.redeem(self.database, map_access.issue_ticket(self.database)), r"\A[0-9a-f]{64}\Z")
        self.assertFalse(self.staged.exists())

    def test_runtime_directory_link_is_refused(self):
        other = self.root / "other"
        other.mkdir()
        (other / "runtime").mkdir()
        linked = self.root / "linked"
        linked.mkdir()
        os.symlink(other / "runtime", linked / "runtime")
        with self.assertRaises(OSError) as refused:
            map_access.secret_path(linked / "memory.sqlite3")
        self.assertEqual(refused.exception.errno, errno.ELOOP)
        with self.assertRaises(OSError):
            launch_map._verified_runtime_dir(linked / "memory.sqlite3")

    def test_forgetting_survives_a_removed_runtime_directory(self):
        with mock.patch.object(private_files, "locked", side_effect=FileNotFoundError):
            map_access.forget_secret(self.database)


class ResumedServeTests(Temporary):
    def lock_wait(self, environment):
        database = self.root / "memory.sqlite3"
        database.touch()
        waits = []

        @contextlib.contextmanager
        def lock(settings, **options):
            waits.append(options.get("wait", 0.0))
            raise artifact_workspace.ArtifactError("busy", "The artifact workspace is busy")
            yield  # pragma: no cover

        os.environ.update(environment)
        with mock.patch.object(artifact_workspace, "operation_lock", lock):
            with self.assertRaises(serve.MemoryError):
                serve._main(["--db", str(database), "--port", "8765"])
        self.assertNotIn(serve.RESUMED_ENV, os.environ)
        return waits[0]

    def test_resumed_map_waits_briefly_for_the_store(self):
        self.assertEqual(self.lock_wait({serve.RESUMED_ENV: "1"}), serve.RESUME_LOCK_WAIT)
        self.assertLess(serve.RESUME_LOCK_WAIT, 8)

    def test_foreground_map_does_not_wait(self):
        self.assertEqual(self.lock_wait({}), 0.0)


class PartialSettingsNotificationTests(unittest.TestCase):
    def test_notifications_without_data_dir_are_unavailable_not_an_error(self):
        from email.message import Message

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        database = Path(folder.name).resolve() / "synthetic.db"
        database.touch()
        handler = serve.handler_for(database, workspace="test", settings=SimpleNamespace(database=database,
                                                                                          workspace="test"), store=[])
        page = object.__new__(handler)
        page.path = "/api/notifications"
        page.command = "GET"
        page.server = SimpleNamespace(server_address=("127.0.0.1", 19876))
        page.headers = Message()
        page.headers["Host"] = "127.0.0.1:19876"
        answers = []
        page.send_data = lambda status, data, *args, **kwargs: answers.append((status, data))
        page.do_GET()
        self.assertEqual(answers[0][0], 503)
        self.assertEqual(answers[0][1]["code"], "unavailable")


if __name__ == "__main__":
    unittest.main()
