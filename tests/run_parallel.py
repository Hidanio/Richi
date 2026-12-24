"""Run the unittest suite in parallel, keeping each module's fixtures together."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import io
import multiprocessing
from pathlib import Path
import sys
import time
import unittest

import cli_environment


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def plan(modules):
    loader = unittest.TestLoader()
    if modules:
        suite = unittest.TestSuite()
        for name in modules:
            selected = loader.loadTestsFromName(name)
            if not selected.countTestCases() and not loader.errors:
                raise ValueError(f"No tests discovered in {name}")
            suite.addTest(selected)
    else:
        suite = loader.discover(str(Path(__file__).resolve().parent))
    if loader.errors:
        raise RuntimeError("\n".join(loader.errors))
    groups = {}
    for test in cases(suite):
        groups.setdefault(type(test).__module__, []).append(test.id())
    if not groups:
        raise ValueError("No tests discovered")
    return groups


def start_worker(counter, jobs):
    with counter.get_lock():
        slot = counter.value
        counter.value += 1
    cli_environment.partition_ports(slot, jobs)


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []

    def startTest(self, test):
        self.started.append(test.id())
        super().startTest(test)


def run_module(module):
    started = time.monotonic()
    suite = unittest.TestLoader().loadTestsFromName(module)
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=Result).run(suite)
    return (time.monotonic() - started, result.wasSuccessful(), result.started,
            [(test.id(), reason) for test, reason in result.skipped], stream.getvalue())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), required=True)
    parser.add_argument("modules", nargs="*", help="Test module names (default: discover tests/)")
    args = parser.parse_args(argv)
    if any(not name.isidentifier() for name in args.modules):
        parser.error("Specify module names without paths or test method names")
    try:
        groups = plan(args.modules)
    except SystemExit as exc:
        raise RuntimeError("Test discovery exited early") from exc
    # Start the slow end-to-end and documentation suites early so they do
    # not leave the other workers idle at the end of a run.
    slow = ("test_update_e2e", "test_cli_docs", "test_card_maintenance", "test_memory_growth_eval",
            "test_installer_e2e", "test_runtime_selection", "test_map_control")
    order = [name for name in slow if name in groups]
    order.extend(sorted(groups.keys() - set(slow), key=lambda name: (-len(groups[name]), name)))
    context = multiprocessing.get_context("spawn")
    started = time.monotonic()
    total = skipped = 0
    failed = []
    durations = []
    with ProcessPoolExecutor(max_workers=args.jobs, mp_context=context,
                             initializer=start_worker, initargs=(context.Value("i", 0), args.jobs)) as pool:
        futures = {pool.submit(run_module, name): name for name in order}
        for future in as_completed(futures):
            name = futures[future]
            try:
                seconds, success, ids, skips, log = future.result()
            except SystemExit as exc:
                print(f"{name} exited before reporting results ({exc.code})", flush=True)
                failed.append(name)
                continue
            if Counter(ids) != Counter(groups[name]):
                print("Discovery mismatch in", name, "missing", Counter(groups[name]) - Counter(ids),
                      "extra", Counter(ids) - Counter(groups[name]))
                success = False
            if not success:
                print(log, end="")
                failed.append(name)
            else:
                for test, reason in skips:
                    print(f"{test} ... skipped {reason}")
            total += len(ids)
            skipped += len(skips)
            durations.append((seconds, name))
            print(f"{name}: {len(ids)} tests in {seconds:.2f}s ({len(skips)} skipped)", flush=True)

    print(f"Ran {total} tests in {time.monotonic() - started:.2f}s ({args.jobs} workers, {skipped} skipped)")
    for seconds, name in sorted(durations, reverse=True)[:10]:
        print(f"{seconds:7.2f}s  {name}")
    if failed:
        print("Failed modules:", ", ".join(failed))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
