"""Coverage and isolation contracts for the parallel test commands."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
import threading
import types
import unittest
from unittest import mock

import cli_environment as env
import run_parallel as runner
import update_matrix_e2e as matrix


class ParallelTests(unittest.TestCase):
    def test_discovery_checks_started_ids_including_skips_and_subtests(self):
        module = types.ModuleType("tiny_parallel_suite")

        class Sample(unittest.TestCase):
            __module__ = module.__name__

            @unittest.skip("optional dependency")
            def test_optional(self):
                pass

            def test_values(self):
                with self.subTest(value=1):
                    self.assertTrue(module.valid)

        module.Sample = Sample

        def run():
            # Keep this synthetic module in the interpreter where it was registered.
            with mock.patch.object(runner.multiprocessing, "get_context"), \
                    mock.patch.object(runner, "ProcessPoolExecutor", return_value=ThreadPoolExecutor(1)), \
                    redirect_stdout(io.StringIO()) as log:
                code = runner.main(["--jobs", "1", module.__name__])
            return code, log.getvalue()

        with mock.patch.dict(sys.modules, {module.__name__: module}):
            module.valid = True
            code, log = run()
            self.assertEqual(code, 0, log)
            self.assertIn("2 tests", log)
            self.assertIn("1 skipped", log)
            module.valid = False
            code, log = run()
            self.assertEqual(code, 1, log)
            self.assertIn("value=1", log)
            # unittest calls a skipped module fixture successful, but no case ran.
            module.setUpModule = mock.Mock(side_effect=unittest.SkipTest("missing fixture"))
            code, log = run()
            self.assertEqual(code, 1, log)
            self.assertIn("Discovery mismatch", log)
            module.setUpModule = mock.Mock(side_effect=SystemExit(0))
            code, log = run()
            self.assertEqual(code, 1, log)
            self.assertIn(module.__name__, log)
            module.load_tests = mock.Mock(side_effect=SystemExit(0))
            with self.assertRaisesRegex(RuntimeError, "discovery exited"):
                run()

    def test_explicit_empty_module_cannot_disappear_from_a_selection(self):
        empty = types.ModuleType("empty_suite")
        with mock.patch.dict(sys.modules, {empty.__name__: empty}), \
                self.assertRaisesRegex(ValueError, "empty_suite"):
            runner.plan([__name__, empty.__name__])

    def test_invalid_worker_counts_fail_before_running(self):
        for command, args, limit in ((runner, [], 8), (matrix, ["dist"], 4)):
            for jobs in (0, limit + 1):
                with self.subTest(command=command.__name__, jobs=jobs), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        command.main([*args, "--jobs", str(jobs)])
                    self.assertEqual(error.exception.code, 2)

    def test_workers_keep_the_whole_map_scan_inside_their_band(self):
        span = env.maps.PORT_RANGE
        with mock.patch.object(env, "_PORT_BAND", None), \
                mock.patch.object(env, "_port_range", return_value=(20000, 20000 + 2 * span)), \
                mock.patch.object(env, "_bindable", return_value=True) as probe:
            for slot in range(2):
                env.partition_ports(slot, 2)
                self.assertEqual(env.free_port(), 20000 + slot * span)
            with self.assertRaises(ValueError):
                env.partition_ports(2, 2)
            with self.assertRaises(ValueError):
                env.partition_ports(0, 3)
            with self.assertRaises(RuntimeError):
                env.free_port(span + 1)
            probe.return_value = False
            with self.assertRaises(RuntimeError):
                env.free_port()

    def test_low_ephemeral_start_still_leaves_room_for_all_update_homes(self):
        span = env.maps.PORT_RANGE
        for start in (10000, 10200, 20200, 32768):
            with self.subTest(start=start), mock.patch.object(env, "_PORT_BAND", None), \
                    mock.patch.object(env, "_ephemeral_start", return_value=start), \
                    mock.patch.object(env, "_bindable", return_value=True):
                floor, end = env._port_range()
                self.assertGreaterEqual(floor, 1024)
                self.assertLessEqual(end, start)
                self.assertTrue(end <= env.maps.DEFAULT_PORT or floor >= env.maps.DEFAULT_PORT + span)
                self.assertGreaterEqual(end - floor, 23 * span)
                ports = sorted(matrix.scenario_ports(23))
                self.assertTrue(all(floor <= port <= end - span for port in ports))
                self.assertTrue(all(b - a >= span for a, b in zip(ports, ports[1:])))
        with mock.patch.object(env, "_PORT_BAND", None), mock.patch.object(env, "_bindable", return_value=False), \
                self.assertRaises(RuntimeError):
            list(matrix.scenario_ports(1))

    def test_matrix_retries_overlapping_scans_and_refuses_exhaustion(self):
        last = 20000 + matrix.maps.PORT_RANGE - 1
        with mock.patch.object(matrix, "free_port", side_effect=[20000, last, last + 1]):
            self.assertEqual(list(matrix.scenario_ports(2)), [20000, last + 1])
        with mock.patch.object(matrix, "free_port", return_value=20000):
            with self.assertRaises(RuntimeError):
                list(matrix.scenario_ports(2))

    def test_concurrent_homes_close_even_when_one_scenario_fails(self):
        homes = {name: mock.Mock(agents=[], schema=8) for name in ("direct", "chain")}
        both_started = threading.Barrier(2, timeout=5)

        def open_home(work, name, source, port, read_lock):
            homes[name].read_lock = read_lock
            return homes[name]

        def scenario(home):
            both_started.wait()
            if home is homes["direct"]:
                raise RuntimeError("update failed")

        runs = [(name, name, None, scenario) for name in homes]
        with mock.patch.object(matrix, "Home", open_home), redirect_stdout(io.StringIO()) as log, \
                mock.patch.object(matrix, "free_port", side_effect=[20000, 21000]), \
                self.assertRaisesRegex(RuntimeError, "direct"):
            matrix.run_scenarios(None, runs, jobs=2)
        self.assertIn("update failed", log.getvalue())
        self.assertIs(homes["direct"].read_lock, homes["chain"].read_lock)
        for home in homes.values():
            home.close.assert_called_once_with()

    def test_one_home_still_runs_eight_reads_together(self):
        home = object.__new__(matrix.Home)
        home.read_lock = threading.Lock()
        batch = threading.Barrier(8, timeout=10)

        def read(*args):
            self.assertTrue(home.read_lock.locked())
            batch.wait()
            return types.SimpleNamespace(stdout="{}")

        home.cli = read
        queries = {str(i): ["project", "list"] for i in range(8)}
        with mock.patch.object(matrix, "QUERIES", queries):
            self.assertCountEqual(home.observe(None), queries)
        self.assertFalse(home.read_lock.locked())

    def test_parallel_failures_are_all_visible_and_serial_stops_immediately(self):
        def fail(error):
            raise error

        for jobs in (1, 2):
            tasks = [("one", SystemExit(0)), ("two", ValueError("broken"))]
            execute = mock.Mock(side_effect=fail)
            with redirect_stdout(io.StringIO()) as log, self.assertRaisesRegex(RuntimeError, "one"):
                matrix.run_tasks(tasks, execute, jobs)
            self.assertEqual(execute.call_count, jobs)
            if jobs == 2:
                self.assertIn("Failed two", log.getvalue())
                self.assertIn("broken", log.getvalue())

    def test_failed_start_cleans_up_the_actual_port_only_for_its_own_map(self):
        home = object.__new__(matrix.Home)
        home.root, home.port = Path("/synthetic").resolve(), 20000
        home.json = mock.Mock(return_value={"url": "http://127.0.0.1/"})
        with self.assertRaises(AssertionError):
            home.start_map(None)
        self.assertEqual(home.port, 20000)
        home.json = mock.Mock(return_value={"url": matrix.maps.url(20001)})
        with self.assertRaises(AssertionError):
            home.start_map(None)
        self.assertEqual(home.port, 20001)
        database = str(home.root / "default.sqlite3")
        for reported, actual in (("/foreign", "/foreign"), (database, "/foreign"), (database, database)):
            health = {"database": reported, "pid": 42}
            # The original PID vanished after replying. Only its replacement
            # can be inspected, and only for the expected synthetic store.
            stale = {"database": database, "pid": 41}
            home.health = mock.Mock(side_effect=[stale, health, None])
            with mock.patch.object(matrix.maps, "is_map", side_effect=bool), \
                    mock.patch.object(matrix.maps, "process_arguments", side_effect=[None, ["--db", actual]]), \
                    mock.patch.object(matrix.maps, "stop") as stop, \
                    mock.patch.object(matrix.maps, "port_free", return_value=True), \
                    mock.patch.object(matrix.time, "sleep"):
                home.close()
                if actual == database:
                    stop.assert_called_once_with(20001, health)
                else:
                    stop.assert_not_called()

    def test_matrix_preserves_all_upgrade_paths_and_limits_filtered_runs(self):
        tags = ["v1.0.1", "v1.1.0", "v1.2.0", "v1.5.2"]
        releases = {tag: types.SimpleNamespace(tag=tag, key=matrix.version_key(tag), schemas=[1],
                                               skill=b"\nname: project-memory\n") for tag in tags}
        releases[tags[-1]].skill = b"\nname: richi\n"
        candidate = types.SimpleNamespace(version="1.5.3", schemas=[1, 2], skill=b"\nname: richi\n")

        def plan(jobs, only, *options):
            with mock.patch.object(matrix, "Release", return_value=candidate), \
                    mock.patch.object(matrix, "discover", return_value=tags), \
                    mock.patch.object(matrix, "build", side_effect=lambda tag, work: releases[tag]) as builds, \
                    mock.patch.object(matrix, "runtime_archive", return_value="archive") as archive, \
                    mock.patch.object(matrix, "fresh_runtime") as fresh, \
                    mock.patch.object(matrix, "run_scenarios") as run, redirect_stdout(io.StringIO()):
                matrix.main(["dist", "--jobs", str(jobs), *only, *options])
            expected_tags = tags[:1] if only else tags
            self.assertCountEqual([call.args[0] for call in builds.call_args_list], expected_tags)
            if "direct" in options:
                archive.assert_not_called()
                fresh.assert_not_called()
            else:
                fresh.assert_called_once_with(mock.ANY, candidate, "archive")
            _, cases, workers = run.call_args.args
            self.assertEqual(workers, jobs)
            for _, name, source, action in cases:
                expected = {"direct": matrix.direct, "auto": matrix.automatic,
                            "skill": matrix.legacy_skill_collision, "chain": matrix.chain}
                self.assertIs(action.func, expected[name.split("-")[0]])
                if name == "chain":
                    self.assertEqual(action.args[0], list(releases.values()))
                elif name.startswith("auto-"):
                    latest = tags[0] if only else tags[-1]
                    self.assertEqual(action.keywords["archive"], "archive" if source.tag == latest else None)
            return [case[1] for case in cases]

        for jobs in (1, 4):
            for only in ([], ["--from", tags[0]]):
                selected = tags[:1] if only else tags
                full = plan(jobs, only)
                self.assertCountEqual(plan(jobs, only, "--require-runtime"), full)
                direct = plan(jobs, only, "--part", "direct")
                automatic = plan(jobs, only, "--part", "automatic", "--require-runtime")
                # v1.2.0 replaces v1.1.0 as the latest release that refuses rollback.
                collisions = ["v1.0.1"] if only else ["v1.0.1", "v1.2.0"]
                self.assertCountEqual(direct, ["direct-" + tag for tag in selected] +
                                      ["skill-collision-" + tag for tag in collisions])
                self.assertCountEqual(automatic, ["auto-" + tag for tag in selected] + ([] if only else ["chain"]))
                self.assertCountEqual(direct + automatic, full)

    def test_runtime_checks_cannot_silently_skip_a_required_archive(self):
        with mock.patch.object(matrix, "Release"), \
                mock.patch.object(matrix, "discover", return_value=["v1.0.1"]), \
                mock.patch.object(matrix, "build_sources"), \
                mock.patch.object(matrix, "verify_other_runtimes") as verify, \
                mock.patch.object(matrix, "runtime_archive", return_value=None), \
                mock.patch.object(matrix, "run_scenarios") as run:
            for part in ("automatic", "all"):
                with self.subTest(part=part), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    matrix.main(["dist", "--part", part, "--require-runtime", "--verify-other-runtimes"])
                self.assertEqual(error.exception.code, 2)
                verify.assert_called_once()
                verify.reset_mock()
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                matrix.main(["dist", "--jobs", "4", "--require-runtime"])
            self.assertEqual(error.exception.code, 2)
            verify.assert_not_called()
            run.assert_not_called()

    def test_direct_part_rejects_runtime_requirements(self):
        for option in (["--require-runtime"], ["--verify-other-runtimes"], ["--python-archive", "archive"]):
            with self.subTest(option=option), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                matrix.main(["dist", "--part", "direct", *option])
            self.assertEqual(error.exception.code, 2)
