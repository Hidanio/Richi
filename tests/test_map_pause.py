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


class RuntimeDirectoryTrustTests(Temporary):
    def test_missing_or_same_uid_0755_directory_is_accepted_on_read_and_tightened_on_create(self):
        database = self.root / "shared" / "memory.sqlite3"
        database.parent.mkdir()
        # Non-existent runtime directory on read-only probes returns the path without raising.
        self.assertEqual(map_access.runtime_dir(database, create=False), database.parent / "runtime")
        runtime = database.parent / "runtime"
        runtime.mkdir()
        os.chmod(runtime, 0o755)
        self.assertEqual(map_access.runtime_dir(database, create=False), runtime)
        # Creating files tightens a same-UID directory to 0o700.
        self.assertEqual(map_access.runtime_dir(database, create=True), runtime)
        self.assertEqual(os.lstat(runtime).st_mode & 0o777, 0o700)

    def test_group_or_world_writable_and_foreign_uid_runtime_directories_are_refused(self):
        database = self.root / "shared" / "memory.sqlite3"
        database.parent.mkdir()
        runtime = database.parent / "runtime"
        runtime.mkdir()
        os.chmod(runtime, 0o777)
        try:
            with self.assertRaises(OSError) as writable_err:
                map_access.runtime_dir(database, create=False)
            self.assertEqual(writable_err.exception.errno, errno.EPERM)
            os.chmod(runtime, 0o700)
            with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
                for create in (False, True):
                    with self.assertRaises(OSError) as uid_err:
                        map_access.runtime_dir(database, create=create)
                    self.assertEqual(uid_err.exception.errno, errno.EPERM)
        finally:
            os.chmod(runtime, 0o700)


class UnmockedOperationLockWaitTests(Temporary):
    def test_exclusive_lock_waits_for_transient_shared_reader(self):
        import fcntl
        import threading
        import time

        database = self.root / "memory.sqlite3"
        database.touch()
        settings = SimpleNamespace(database=database)
        guard = artifact_workspace.guard_path(settings)
        guard.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        acquired = threading.Event()

        def brief_reader():
            with guard.open("a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                acquired.set()
                time.sleep(0.08)
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        worker = threading.Thread(target=brief_reader)
        worker.start()
        try:
            self.assertTrue(acquired.wait(5))
            with self.assertRaises(artifact_workspace.ArtifactError) as immediate:
                with artifact_workspace.operation_lock(settings, exclusive=True, create=True, wait=0.0):
                    pass
            self.assertEqual(immediate.exception.code, "busy")
        finally:
            worker.join(5)

        acquired.clear()
        worker = threading.Thread(target=brief_reader)
        worker.start()
        try:
            self.assertTrue(acquired.wait(5))
            with artifact_workspace.operation_lock(settings, exclusive=True, create=True, wait=1.0):
                pass
        finally:
            worker.join(5)


class LinuxSameWorkspaceGuardTests(Temporary):
    def test_linux_inode_guard_matches_unregistered_alias_and_rejects_other_file(self):
        directory = self.root / "stores"
        directory.mkdir()
        database = directory / "Legacy.sqlite3"
        database.touch()
        alias = directory / "LEGACY.SQLITE3"
        if not alias.exists():
            linked_dir = self.root / "stores_link"
            os.symlink(directory, linked_dir)
            alias = linked_dir / "Legacy.sqlite3"
        unrelated = directory / "Other.sqlite3"
        unrelated.touch()
        with mock.patch.object(artifact_workspace, "sys", SimpleNamespace(platform="linux")):
            guards = artifact_workspace.guard_paths(SimpleNamespace(database=database))
            self.assertEqual(len(guards), 2)
            self.assertTrue(
                launch_map._same_workspace_database(str(alias), database, database.resolve(), guards)
            )
            self.assertFalse(
                launch_map._same_workspace_database(str(unrelated), database, database.resolve(), guards)
            )


@unittest.skipIf(launch_map.maps is None, "the installed launcher has no map protocol")
class DirectPauseAndResumeMechanicsTests(Temporary):
    def setUp(self):
        super().setUp()
        workspaces.create_workspace("alpha")
        self.alpha_cfg = Path(workspaces.choose_config(workspace="alpha")[0])
        self.alpha_db = self.alpha_cfg.parent / "memory.sqlite3"
        self.alpha_db.touch()
        self.settings = SimpleNamespace(database=self.alpha_db, port=8765)

    def test_resume_port_drift_and_failure_qualify_workspace_command_and_drop_moved_secret(self):
        paused_entry = (8765, self.alpha_cfg, True, "alpha", str(self.alpha_cfg.parent), "d" * 64)
        runtime_dir = map_access.runtime_dir(self.alpha_db, create=True)
        started_calls = []

        def fake_start(port, database, cfg, rt, req, ws, rdir, **kw):
            started_calls.append((port, kw))
            return {"url": launch_map.url(port), "status": "started", "pid": 4321}

        with mock.patch.object(launch_map, "database_schema", return_value=8), \
                mock.patch.object(launch_map, "_resume_port", return_value=8766), \
                mock.patch.object(launch_map, "_start", side_effect=fake_start):
            notices = launch_map._resume_paused_maps([paused_entry], self.alpha_db, 8765, self.settings, runtime_dir)
        self.assertEqual(len(started_calls), 1)
        self.assertEqual(started_calls[0][0], 8766)
        self.assertIsNone(started_calls[0][1]["resumed_secret"])
        self.assertIn("richi --workspace alpha map", notices[0])

        with mock.patch.object(launch_map, "database_schema", return_value=8), \
                mock.patch.object(launch_map, "_resume_port", return_value=None):
            no_port = launch_map._resume_paused_maps([paused_entry], self.alpha_db, 8765, self.settings, runtime_dir)
        self.assertIn("no free local port; run richi --workspace alpha map", no_port[0])

        custom_db = self.root / "custom.sqlite3"
        custom_db.touch()
        custom_dir = self.root / "custom-data"
        custom_dir.mkdir()
        custom_entry = (8765, None, False, "default", str(custom_dir), None)
        custom_rdir = map_access.runtime_dir(custom_db, create=True)
        with mock.patch.object(launch_map, "database_schema", return_value=8), \
                mock.patch.object(launch_map, "_resume_port", return_value=8765), \
                mock.patch.object(launch_map, "_start", side_effect=RuntimeError("bind failed")):
            failed = launch_map._resume_paused_maps([custom_entry], custom_db, 8765,
                                                    SimpleNamespace(database=custom_db), custom_rdir)
        self.assertIn("RICHI_DATA_DIR=" + str(custom_dir), failed[0])
        self.assertIn("--db " + str(custom_db), failed[0])
        self.assertIn("bind failed", (custom_rdir / "map-server.log").read_text(encoding="utf-8"))

    def test_phase1_foreground_refusal_does_not_stop_sibling_background_map(self):
        bg_health = {"application": "project-memory-map", "database": str(self.alpha_db), "pid": 111, "runtime": {}}
        fg_health = {"application": "project-memory-map", "database": str(self.alpha_db), "pid": 222, "runtime": {}}
        bg_ver = launch_map.maps.Verified("/launcher", False)
        fg_ver = launch_map.maps.Verified("/launcher", True)
        paused = []
        guards = artifact_workspace.guard_paths(self.settings)
        with mock.patch.object(launch_map, "_pause_ports", return_value=[8765, 8766]), \
                mock.patch.object(launch_map, "_store_restarts", return_value=([], [])), \
                mock.patch.object(launch_map, "read_health", side_effect=lambda p, **_: bg_health if p == 8765 else fg_health), \
                mock.patch.object(launch_map.maps, "is_map", return_value=True), \
                mock.patch.object(launch_map.maps, "verify", side_effect=lambda p, _h: ((bg_ver, None) if p == 8765 else (fg_ver, None))), \
                mock.patch.object(launch_map.maps, "stop") as stop_mock:
            with self.assertRaises(artifact_workspace.ArtifactError) as ctx:
                launch_map._pause_matching_maps(self.alpha_db, self.alpha_db.resolve(), guards, 8765, paused,
                                                can_read_secret=False)
        self.assertEqual(ctx.exception.code, "busy")
        stop_mock.assert_not_called()
        self.assertEqual(paused, [])

    def test_mid_scan_restart_triggers_rescan_while_stuck_restart_fails_fast(self):
        guards = artifact_workspace.guard_paths(self.settings)
        restarts = [([], []), ([8765], [8765])]
        with mock.patch.object(launch_map, "_pause_ports", return_value=[8765]), \
                mock.patch.object(launch_map, "_store_restarts", side_effect=lambda *_a, **_kw: restarts.pop(0)), \
                mock.patch.object(launch_map, "read_health", return_value=None):
            with self.assertRaises(launch_map.MapRefused) as changed:
                launch_map._pause_matching_maps(self.alpha_db, self.alpha_db.resolve(), guards, 8765, [],
                                                can_read_secret=False)
        self.assertTrue(changed.exception.retryable)

        with mock.patch.object(launch_map, "_pause_ports", return_value=[8765]), \
                mock.patch.object(launch_map, "_store_restarts", return_value=([8765], [8765])), \
                mock.patch.object(launch_map, "read_health", return_value=None):
            with self.assertRaises(artifact_workspace.ArtifactError) as stuck:
                launch_map._pause_matching_maps(self.alpha_db, self.alpha_db.resolve(), guards, 8765, [],
                                                can_read_secret=False)
        self.assertEqual(stuck.exception.code, "busy")

    def test_in_place_restarted_serve_also_waits_for_store_lock(self):
        helper = ResumedServeTests()
        helper.setUp()
        try:
            self.assertEqual(helper.lock_wait({serve.RESTARTED_ENV: "1"}), serve.RESUME_LOCK_WAIT)
            self.assertEqual(os.environ.get(serve.RESTARTED_ENV), "1")
        finally:
            os.environ.pop(serve.RESTARTED_ENV, None)
            helper.doCleanups()


class PartialNamespaceFullEndpointTests(Temporary):
    def test_partial_namespace_with_and_without_data_dir_across_notifications_sanitizer_and_storage(self):
        from contextlib import closing
        from email.message import Message
        from richi import memory, notifications

        database = self.root / "store.sqlite3"
        with closing(memory.connect(database, create=True)) as conn:
            memory.initialize(conn, database)
        # 1. SimpleNamespace without data_dir: unmocked record_sanitizer and /api/storage/overview degrade cleanly.
        bare = SimpleNamespace(database=database, workspace="test")
        self.assertIsNone(notifications.record_sanitizer(bare))
        bare_handler = serve.handler_for(database, workspace="test", settings=bare, store=[])
        page = object.__new__(bare_handler)
        page.path = "/api/storage/overview"
        page.command = "GET"
        page.server = SimpleNamespace(server_address=("127.0.0.1", 19876))
        page.headers = Message()
        page.headers["Host"] = "127.0.0.1:19876"
        answers = []
        page.send_data = lambda status, data, *args, **kwargs: answers.append((status, data))
        page.do_GET()
        self.assertEqual((answers[0][0], answers[0][1]["store_status"]), (200, "unavailable"))

        # 2. SimpleNamespace with data_dir + future schema exercises canonical_settings & update_required dev source.
        with closing(memory.connect(database)) as conn, conn:
            conn.execute("PRAGMA user_version = 99")
        dev_src = self.root / "checkout"
        with_dir = SimpleNamespace(database=database, workspace="default", data_dir=self.root,
                                   dev=True, development_source=dev_src)
        upd_handler = serve.handler_for(database, workspace="default", settings=with_dir,
                                        store=["--workspace", "default", "--db", str(database)])
        page2 = object.__new__(upd_handler)
        page2.path = "/api/notifications"
        page2.command = "GET"
        page2.server = SimpleNamespace(server_address=("127.0.0.1", 19876))
        page2.headers = Message()
        page2.headers["Host"] = "127.0.0.1:19876"
        answers2 = []
        page2.send_data = lambda status, data, *args, **kwargs: answers2.append((status, data))
        page2.do_GET()
        self.assertEqual(answers2[0][0], 200)
        update_card, = [card for card in answers2[0][1]["active"] if card["action"] == "update"]
        self.assertEqual(update_card["details"]["development_source"], str(dev_src))

        # 3. Omitting dev defaults cleanly to dev=False; missing-db diagnosis handles data_dir=None & unregistered names.
        no_dev = SimpleNamespace(database=database, workspace="default", data_dir=self.root, development_source=dev_src)
        no_dev_handler = serve.handler_for(database, workspace="default", settings=no_dev,
                                           store=["--workspace", "default", "--db", str(database)])
        page3 = object.__new__(no_dev_handler)
        page3.path, page3.command = "/api/notifications", "GET"
        page3.server = SimpleNamespace(server_address=("127.0.0.1", 19876))
        page3.headers = Message()
        page3.headers["Host"] = "127.0.0.1:19876"
        answers3 = []
        page3.send_data = lambda status, data, *args, **kwargs: answers3.append((status, data))
        page3.do_GET()
        self.assertEqual(answers3[0][0], 200)
        upd_no_dev, = [card for card in answers3[0][1]["active"] if card["action"] == "update"]
        self.assertFalse(upd_no_dev["details"]["dev"])
        self.assertIsNone(upd_no_dev["details"]["development_source"])

        missing_db = self.root / "missing.sqlite3"
        for syn in (
            SimpleNamespace(database=missing_db, workspace="default", data_dir=None),
            SimpleNamespace(database=missing_db, workspace="unregistered_synthetic", data_dir=self.root),
        ):
            syn_handler = serve.handler_for(missing_db, workspace=syn.workspace, settings=syn, store=[])
            page4 = object.__new__(syn_handler)
            page4.path, page4.command = "/api/storage/overview", "GET"
            page4.server = SimpleNamespace(server_address=("127.0.0.1", 19876))
            page4.headers = Message()
            page4.headers["Host"] = "127.0.0.1:19876"
            answers4 = []
            page4.send_data = lambda status, data, *args, **kwargs: answers4.append((status, data))
            page4.do_GET()
            self.assertEqual((answers4[0][0], answers4[0][1]["store_status"]), (200, "uninitialized"))


class RoundThreeHardeningTests(Temporary):
    def test_key_for_partial_namespaces_and_clear_port_unsafe_runtime_teardown(self):
        import shutil

        real_default = resolve_settings(workspace="default")
        real_default.data_dir.mkdir(parents=True, exist_ok=True)
        ns_default = SimpleNamespace(database=real_default.database, workspace="default", config_file=None)
        self.assertEqual(artifact_workspace.key_for(ns_default), artifact_workspace.key_for(real_default))

        bare_db = self.root / "bare.sqlite3"
        ns_bare = SimpleNamespace(database=bare_db)
        self.assertEqual(artifact_workspace.key_for(ns_bare), "database:" + str(bare_db.resolve()))

        map_access.record_port(bare_db, 18765)
        rt = bare_db.resolve().parent / "runtime"
        shutil.rmtree(rt)
        (self.root / "decoy").mkdir()
        rt.symlink_to(self.root / "decoy")
        # Teardown must suppress unsafe runtime_dir OSError instead of crashing serve.py finally:.
        map_access.clear_port(bare_db, 18765)

    def test_open_append_log_and_launch_lock_refuse_symlinks_and_non_regular_targets(self):
        database = self.root / "store.sqlite3"
        rt = map_access.runtime_dir(database, create=True)
        target = self.root / "outside.txt"
        target.write_text("secret", encoding="utf-8")
        (rt / "map-server.log").symlink_to(target)
        with self.assertRaises(OSError):
            launch_map._open_append_log(rt / "map-server.log")
        (rt / "map-server.log").unlink()
        os.mkfifo(str(rt / "map-server.log"))
        with self.assertRaises(OSError):
            launch_map._open_append_log(rt / "map-server.log")

        (rt / "map-launch.lock").symlink_to(target)
        with self.assertRaises(OSError):
            with launch_map._launch_lock(database):
                pass

    def test_multi_map_resume_preserves_secret_and_avoids_port_steal_and_failed_op_records_notices(self):
        database = self.root / "multi.sqlite3"
        database.write_bytes(b"sqlite")
        rt = map_access.runtime_dir(database, create=True)
        settings = SimpleNamespace(database=database, data_dir=self.root, workspace="default", config_file=None, port=8765)
        started_order = []

        def fake_resume_port(port, first_port, _db, exclude=()):
            candidates = [port, 8765, 8766, 8767]
            occupied = {8764} | set(exclude)
            return next((c for c in candidates if c not in occupied), None)

        def fake_start(target_port, _db, _cfg, _rt, _req, _ws, _rdir, *, resumed_secret=None, **_kw):
            started_order.append((target_port, resumed_secret))
            return {"url": serve.url(target_port), "status": "started"}

        # p2=8764 (no secret, port 8764 now occupied!) is listed BEFORE p1=8765 (has active secret).
        paused = [
            (8764, None, False, "default", str(self.root), None),
            (8765, None, False, "default", str(self.root), "a" * 64),
        ]
        with mock.patch.object(launch_map, "database_schema", return_value=8), \
                mock.patch.object(launch_map, "_resume_port", side_effect=fake_resume_port), \
                mock.patch.object(launch_map, "_start", side_effect=fake_start):
            notices = launch_map._resume_paused_maps(paused, database, 8765, settings, rt)
        # p1 kept 8765 and started LAST with its secret; p2 drifted to 8766 and started FIRST without stealing 8765!
        self.assertEqual(started_order, [(8766, None), (8765, "a" * 64)])
        self.assertEqual(len(notices), 1)
        self.assertIn("moved from http://127.0.0.1:8764/ to http://127.0.0.1:8766/", notices[0])
        self.assertIn("moved from http://127.0.0.1:8764/", (rt / "map-server.log").read_text(encoding="utf-8"))

        # When an exclusive operation fails and a paused map drifted, stderr stays empty while error details carry map_notices.
        health = {
            "application": "project-memory-map", "pid": 4242, "database": str(database.resolve()),
            "workspace": "default", "config_file": None, "data_dir": str(self.root),
            "store_arguments": ["--workspace", "default"], "runtime": {"identity": "x"}, "capabilities": [],
        }
        with mock.patch.object(launch_map, "_pause_ports", return_value=[8764]), \
                mock.patch.object(launch_map, "_store_restarts", return_value=([], [])), \
                mock.patch.object(launch_map, "read_health", side_effect=lambda p, **_k: health if p == 8764 else None), \
                mock.patch.object(launch_map.maps, "verify", return_value=(SimpleNamespace(terminal=False), None)), \
                mock.patch.object(launch_map.maps, "stop", return_value=SimpleNamespace(pid=4242, exited=True)), \
                mock.patch.object(launch_map, "database_schema", return_value=8), \
                mock.patch.object(launch_map, "_resume_port", return_value=8766), \
                mock.patch.object(launch_map, "_start", return_value={"status": "started"}), \
                mock.patch("sys.stderr", new=io.StringIO()) as err:
            with self.assertRaises(artifact_workspace.ArtifactError) as boom:
                with launch_map.pause_for_exclusive(settings):
                    raise artifact_workspace.ArtifactError("invalid_bundle", "Bad bundle")
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(boom.exception.details["map_notices"]), 1)
        self.assertIn("8766", boom.exception.details["map_notices"][0])

    def test_wait_stopped_drain_cross_runtime_resume_and_registry_same_store(self):
        # 1. _wait_stopped_drain waits until process_arguments / runner_launcher clears.
        alive_states = ["launcher", "launcher", None]
        with mock.patch.object(launch_map.maps, "process_arguments", return_value=["python", "-m", "richi"]), \
                mock.patch.object(launch_map.maps, "runner_launcher", side_effect=lambda *_a: alive_states.pop(0)), \
                mock.patch("time.sleep"):
            launch_map._wait_stopped_drain(9999, {"identity": "id"})
        self.assertEqual(alive_states, [])

        # 2. _resume_runtime resolves cross-workspace runtime when RICHI_ACTIVE_RUNTIME is set.
        other_cfg = self.root / "other.json"
        other_cfg.write_text("{}", encoding="utf-8")
        db = self.root / "db.sqlite3"
        base_rt = launch_map.current_runtime()
        alt_rt = SimpleNamespace(mode="dev", package=self.root, version="1.5.0", identity="alt")
        with mock.patch.dict(os.environ, {launch_map.ACTIVE_RUNTIME: "1"}), \
                mock.patch.object(launch_map, "current_runtime", return_value=base_rt), \
                mock.patch.object(launch_map, "resolve_settings", return_value=SimpleNamespace(config_file=other_cfg)), \
                mock.patch.object(launch_map, "resolve_runtime", return_value=alt_rt), \
                mock.patch.object(launch_map, "preflight") as pf:
            picked = launch_map._resume_runtime(db, other_cfg, True, SimpleNamespace(config_file=self.root / "cur.json"))
        self.assertIs(picked, alt_rt)
        pf.assert_called_once()
        self.assertIsNot(picked, base_rt)

        # 3. registry._same_store matches symlinks and same-inode paths while keeping distinct missing files apart.
        real_db = self.root / "real.sqlite3"
        real_db.write_bytes(b"x")
        alias_dir = self.root / "alias"
        alias_dir.symlink_to(self.root)
        self.assertTrue(launch_map.maps.registry._same_store(str(alias_dir / "real.sqlite3"), real_db))
        self.assertFalse(launch_map.maps.registry._same_store(str(self.root / "one.sqlite3"), self.root / "two.sqlite3"))

    def test_control_stop_retries_sigterm_when_first_signal_is_swallowed_and_server_service_actions_stops(self):
        import signal
        import threading

        # 1. LoopbackHTTPServer.service_actions wakes serve_forever cleanly via request_stop().
        srv = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.BaseHTTPRequestHandler)
        self.addCleanup(srv.server_close)
        stopped_exc = []

        def run_srv():
            try:
                srv.serve_forever(poll_interval=0.02)
            except KeyboardInterrupt as exc:
                stopped_exc.append(exc)

        t = threading.Thread(target=run_srv, daemon=True)
        t.start()
        srv.request_stop()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive())
        self.assertTrue(srv.stopping())
        self.assertEqual(len(stopped_exc), 1)

        # 2. maps.control.stop re-sends SIGTERM after 1s if the verified process swallowed the first signal.
        health = {
            "application": "project-memory-map", "pid": 54321,
            "runtime": {"identity": "rt1", "version": "1.0.1"}, "capabilities": [],
        }
        kills = []
        clock = [100.0]

        def fake_monotonic():
            clock[0] += 0.4
            return clock[0]

        def fake_kill(pid, sig):
            kills.append((pid, sig))

        with mock.patch.object(launch_map.maps.control, "verify", return_value=(SimpleNamespace(terminal=False), None)), \
                mock.patch.object(launch_map.maps.control, "_same_process", return_value=True), \
                mock.patch.object(launch_map.maps.control, "runs_map", return_value=True), \
                mock.patch.object(launch_map.maps.control, "inspect", return_value=(SimpleNamespace(terminal=False), None)), \
                mock.patch.object(launch_map.maps.control, "read_health",
                                  side_effect=lambda *_a, **_k: health if len(kills) < 2 else None), \
                mock.patch.object(launch_map.maps.control, "port_free", side_effect=lambda _p: len(kills) >= 2), \
                mock.patch.object(launch_map.maps.control, "_alive_as", return_value=False), \
                mock.patch.object(launch_map.maps.control.os, "kill", side_effect=fake_kill), \
                mock.patch.object(launch_map.maps.control.time, "monotonic", side_effect=fake_monotonic), \
                mock.patch.object(launch_map.maps.control.time, "sleep"):
            stopped = launch_map.maps.control.stop(18765, health, timeout=5.0)
        self.assertTrue(stopped.exited)
        self.assertEqual(kills, [(54321, signal.SIGTERM), (54321, signal.SIGTERM)])
