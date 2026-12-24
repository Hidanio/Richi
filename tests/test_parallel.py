"""Coverage and isolation contracts for the parallel test commands."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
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
                mock.patch.object(env, "_ephemeral_start", return_value=20000 + 2 * span), \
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

    def test_matrix_retries_overlapping_scans_and_refuses_exhaustion(self):
        last = 20000 + matrix.maps.PORT_RANGE - 1
        with mock.patch.object(matrix, "synthetic_port", side_effect=[20000, last, last + 1]):
            self.assertEqual(list(matrix.scenario_ports(2)), [20000, last + 1])
        with mock.patch.object(matrix, "synthetic_port", return_value=20000):
            with self.assertRaises(RuntimeError):
                list(matrix.scenario_ports(2))

    def test_concurrent_homes_close_even_when_one_scenario_fails(self):
        homes = {name: mock.Mock(agents=[], schema=8) for name in ("direct", "chain")}
        both_started = threading.Barrier(2, timeout=5)

        def open_home(work, name, source, port, readers):
            self.assertEqual(readers, 4)
            return homes[name]

        def scenario(home):
            both_started.wait()
            if home is homes["direct"]:
                raise RuntimeError("update failed")

        runs = [(name, name, None, scenario) for name in homes]
        with mock.patch.object(matrix, "Home", open_home), redirect_stdout(io.StringIO()), \
                mock.patch.object(matrix, "synthetic_port", side_effect=[20000, 21000]), \
                self.assertRaisesRegex(RuntimeError, "update failed"):
            matrix.run_scenarios(None, runs, jobs=2)
        for home in homes.values():
            home.close.assert_called_once_with()
