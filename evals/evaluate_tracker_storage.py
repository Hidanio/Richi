"""Synthetic tracker storage study. Run with an installed Richi from this checkout."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import math
import multiprocessing as mp
from multiprocessing.connection import wait
import os
from pathlib import Path
import platform
import sqlite3
import tempfile
from threading import Barrier
import time
from types import SimpleNamespace

from richi import graph, memory
from evaluate_memory_growth import cli


SIZES = (1000, 10000, 100000)
PROJECTS = 16
STATES = ("planned", "in_progress", "done", "blocked")
STAMP = "2026-01-01T00:00:00Z"
BOARD = """SELECT e.id FROM entry_projects ep JOIN entries e ON e.id=ep.entry_id
WHERE ep.project_id=? AND e.kind='task' AND e.work_state='planned'
ORDER BY e.updated_at DESC,e.id LIMIT 25"""
PROJECTED = """SELECT entry_id FROM board_page WHERE project_id=? AND work_state='planned'
ORDER BY updated_at DESC,entry_id LIMIT 25"""
LINKS = """SELECT id,from_ref,to_ref,kind FROM graph_links
WHERE (from_ref=:ref OR to_ref=:ref) AND knowledge_state='confirmed' ORDER BY id LIMIT 51"""
TASK_LINKS = """SELECT 'edge:'||id AS id,from_ref,to_ref,kind FROM graph_edges
WHERE (from_ref=:ref OR to_ref=:ref) AND knowledge_state='confirmed'
UNION ALL SELECT 'membership:'||length(ep.entry_id)||':'||ep.entry_id||':'||ep.project_id,
'entry:'||ep.entry_id,'project:'||ep.project_id,'belongs_to_project'
FROM entry_projects ep JOIN entries e ON e.id=ep.entry_id
WHERE ep.entry_id=:task AND e.knowledge_state='confirmed' ORDER BY 1 LIMIT 51"""


def task_id(n):
    return "task:bench-%06d" % n


def stats(samples):
    values = sorted(samples)
    if not values:
        return {"n": 0}
    return dict(n=len(values), **{
        name: round(values[math.ceil(len(values) * q) - 1], 4)
        for name, q in (("p50_ms", .50), ("p95_ms", .95), ("p99_ms", .99), ("max_ms", 1.0))
    })


def fixture(conn, size):
    for p in range(PROJECTS):
        memory.project_put(conn, {"id": "p%d" % p, "name": "Test project %d" % p})
    conn.executemany("""INSERT INTO entries
        (id,kind,title,summary,work_state,knowledge_state,created_at,updated_at)
        VALUES (?,'task',?,?,?,'confirmed',?,?)""",
        ((task_id(i), "Catalogue %d" % i, "Synthetic artifact report. Key probe%d." % (i % 997),
          STATES[(i // PROJECTS) % len(STATES)], STAMP,
          "2026-01-%02dT00:00:00Z" % (1 + (i * 13) % 28)) for i in range(size)))
    conn.executemany("INSERT INTO entry_projects VALUES (?,?)",
                     ((task_id(i), "p%d" % (i % PROJECTS)) for i in range(size)))

    def edges():
        for i in range(size):
            source = "entry:" + task_id(i)
            for offset in (1, 11):
                yield ("%d-%d" % (i, offset), source, "entry:" + task_id((i + offset) % size))
            if i and i % 16 == 0:
                yield ("hub-%d" % i, source, "entry:" + task_id(0))
    conn.executemany("""INSERT INTO graph_edges
        (id,from_ref,to_ref,kind,knowledge_state,created_at,updated_at)
        VALUES (?,?,?,'informs','confirmed',?,?)""", (row + (STAMP, STAMP) for row in edges()))


def measure(call, repeats):
    call()
    samples = []
    for _ in range(repeats):
        start = time.monotonic()
        call()
        samples.append((time.monotonic() - start) * 1000)
    return stats(samples)


def explain(conn, sql, args):
    return [r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args)]


def compact_view(conn, ref):
    view = SimpleNamespace(action="neighbors", ref=ref, limit=20, depth=2, view="compact",
                           max_chars=16000, include_hypotheses=False, include_superseded=False)
    with memory.transaction(conn, write=False):
        return graph.export(conn, view, memory)


def read_case(conn, size):
    project = ("p0",)
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.execute("""CREATE TABLE board_page AS SELECT ep.project_id,e.work_state,e.updated_at,
                 e.id AS entry_id FROM entries e JOIN entry_projects ep ON ep.entry_id=e.id""")
    conn.execute("CREATE INDEX board_order ON board_page(project_id,work_state,updated_at DESC,entry_id)")
    conn.execute("ANALYZE")

    def paired(left, right, args):
        def read(sql):
            return [tuple(row) for row in conn.execute(sql, args)]
        expected = read(left)
        if expected != read(right) or not expected:
            raise AssertionError("Mismatched rows in paired read")
        samples = {left: [], right: []}
        for i in range(31):
            for sql in ((left, right) if i % 2 == 0 else (right, left)):
                started = time.monotonic()
                rows = read(sql)
                samples[sql].append((time.monotonic() - started) * 1000)
                if rows != expected:
                    raise AssertionError("Read changed")
        return {"rows": len(expected), "baseline": stats(samples[left]), "candidate": stats(samples[right]),
                "baseline_plan": explain(conn, left, args), "candidate_plan": explain(conn, right, args)}

    record = task_id(size // 2 + 1)
    ref = "entry:" + record
    def neighborhood():
        return compact_view(conn, ref)
    sample = neighborhood()
    result = {
        "tasks": size, "fixture_bytes_before_projection": pages * page_size,
        "explicit_edges": conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0],
        "board": paired(BOARD, PROJECTED, project),
        "leaf_edges": paired(LINKS, TASK_LINKS, {"task": record, "ref": ref}),
        "hub_edges": paired(LINKS, TASK_LINKS, {"task": task_id(0), "ref": "entry:" + task_id(0)}),
        "task_get": measure(lambda: memory.entry_record(conn, record), 100),
        "compact_depth2": dict(measure(neighborhood, 7), shown_nodes=len(sample["nodes"]),
                               shown_edges=len(sample["edges"]), truncated=sample["truncated"]),
    }
    if memory.backend(conn) == "fts5":
        sql = """SELECT e.id FROM entries_fts JOIN entries e ON e.rowid=entries_fts.rowid
                 JOIN entry_projects ep ON ep.entry_id=e.id
                 WHERE entries_fts MATCH 'probe0' AND ep.project_id='p0' ORDER BY e.id LIMIT 25"""
        result["fixture_fts_exact_term"] = dict(measure(lambda: list(conn.execute(sql)), 31),
                                                rows=len(list(conn.execute(sql))))
    conn.execute("DROP TABLE board_page")
    return result


def payload(index, project, title, work_state):
    return dict(id=task_id(index), kind="task", title=title, summary="Synthetic claim.",
                project_ids=[project], knowledge_state="confirmed", work_state=work_state)


def writer(path, slot, writers, rounds, held_ms, same_project, barrier, out, read_window, full_sync):
    try:
        waits, totals, errors = [], [], []
        with closing(memory.connect(path)) as conn:
            if full_sync:
                conn.execute("PRAGMA synchronous=FULL")
            synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
            index = slot * PROJECTS if same_project else slot
            project = "p%d" % (index % PROJECTS)
            for iteration in range(rounds):
                update = payload(index, project, "Load %d / %d / %d" % (writers, slot, iteration),
                                 "in_progress" if iteration % 2 == 0 else "planned")
                update["expected_updated_at"] = memory.entry_record(conn, task_id(index))["updated_at"]
                barrier.wait(timeout=90)
                if read_window and iteration == 0 and slot == 0:
                    read_window[0].set()
                started = time.monotonic()
                if iteration == 0:
                    first = started
                try:
                    with memory.transaction(conn):
                        acquired = time.monotonic()
                        change = memory.entry_put(conn, update)
                        if change["status"] != "updated":
                            raise AssertionError(change)
                        if held_ms:
                            time.sleep(held_ms / 1000)
                    waits.append((acquired - started) * 1000)
                    totals.append((time.monotonic() - started) * 1000)
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        raise
                    errors.append(str(exc))
            last = time.monotonic()
            if read_window and barrier.wait(timeout=90) == 0:
                read_window[1].set()
        out.put((waits, totals, errors, first, last, synchronous))
    except BaseException:
        barrier.abort()
        raise


def simultaneous_map(path, started, finished):
    durations = []
    with closing(memory.connect(path, readonly=True)) as conn:
        if not started.wait(timeout=90):
            raise RuntimeError("Writers did not start")
        while not finished.is_set():
            begin = time.monotonic()
            result = compact_view(conn, "entry:" + task_id(501))
            if not result["nodes"]:
                raise AssertionError("Lost graph root")
            durations.append((time.monotonic() - begin) * 1000)
    return stats(durations)


def workload(path, writers, rounds, held_ms, same_project, with_map=False, full_sync=False):
    context = mp.get_context("spawn")
    barrier = context.Barrier(writers)
    out = context.Queue()
    window = (context.Event(), context.Event()) if with_map else None
    workers = [context.Process(target=writer, args=(path, slot, writers, rounds, held_ms,
                         same_project, barrier, out, window, full_sync)) for slot in range(writers)]
    reader_pool = ThreadPoolExecutor(max_workers=1)
    reader = reader_pool.submit(simultaneous_map, path, *window) if window else None
    for worker in workers:
        worker.start()
    try:
        results = [out.get(timeout=120) for _ in workers]
        for worker in workers:
            worker.join(15)
            if worker.exitcode != 0:
                raise RuntimeError("Writer failed")
    finally:
        if window:
            for signal in window:
                signal.set()
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        out.close()
        reader_pool.shutdown()
    elapsed = max(x[4] for x in results) - min(x[3] for x in results)
    return {"writers": writers, "rounds": rounds, "held_ms": held_ms,
            "writer_synchronous": sorted({x[5] for x in results}),
            "commits_per_second_in_bursts": round(sum(len(x[1]) for x in results) / elapsed, 1),
            "same_project": same_project, "requested_full": full_sync,
            "busy": sum(len(x[2]) for x in results),
            "lock_wait": stats([v for x in results for v in x[0]]),
            "committed": stats([v for x in results for v in x[1]]),
            "concurrent_map": reader.result() if reader else None}


def cli_bursts(path, workers, rounds):
    durations = []
    gate = Barrier(workers)

    def launch(slot, iteration):
        item = payload(slot, "p%d" % (slot % PROJECTS), "CLI %d/%d/%d" % (workers, iteration, slot), "planned")
        gate.wait(timeout=30)
        _, result, elapsed_ms = cli(path, "entry", "put", "--json", "-", payload=item)
        if result["results"][0]["status"] != "updated":
            raise AssertionError(result)
        return elapsed_ms

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for iteration in range(rounds):
            jobs = [pool.submit(launch, slot, iteration) for slot in range(workers)]
            durations.extend(job.result() for job in jobs)
    return dict(stats(durations), writers=workers, rounds=rounds)


def queued_client(path, index, rounds, gate, pipe, results):
    samples = []
    with closing(memory.connect(path, readonly=True)) as reader, closing(pipe):
        for iteration in range(rounds):
            number = index * PROJECTS
            update = payload(number, "p0", "Queued %d/%d" % (index, iteration),
                             "in_progress" if iteration % 2 == 0 else "planned")
            update["expected_updated_at"] = memory.entry_record(reader, task_id(number))["updated_at"]
            gate.wait(timeout=60)
            started = time.monotonic()
            pipe.send(update)
            if not pipe.poll(60) or pipe.recv() != "updated":
                raise AssertionError("Missing committed receipt")
            samples.append((time.monotonic() - started) * 1000)
    results.put(samples)


def single_owner(path, writers, rounds):
    """One Richi write and durable commit per message, separate OS processes, no batching."""
    ctx = mp.get_context("spawn")
    gate = ctx.Barrier(writers)
    results = ctx.Queue()
    workers, remaining = [], {}
    try:
        for index in range(writers):
            server, client = ctx.Pipe()
            worker = ctx.Process(target=queued_client, args=(path, index, rounds, gate, client, results))
            worker.start()
            workers.append(worker)
            client.close()
            remaining[server] = rounds
        with closing(memory.connect(path)) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            while remaining:
                ready = wait(remaining, timeout=60)
                if not ready:
                    raise RuntimeError("No client made progress")
                for pipe in ready:
                    update = pipe.recv()
                    with memory.transaction(conn):
                        status = memory.entry_put(conn, update)["status"]
                    pipe.send(status)
                    remaining[pipe] -= 1
                    if not remaining[pipe]:
                        del remaining[pipe]
                        pipe.close()
        samples = [sample for _ in workers for sample in results.get(timeout=30)]
        for worker in workers:
            worker.join(15)
            if worker.exitcode != 0:
                raise RuntimeError("Client failed")
        return dict(stats(samples), writers=writers, rounds=rounds)
    finally:
        for pipe in remaining:
            pipe.close()
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()
        results.close()


def correctness(path):
    with closing(memory.connect(path)) as conn:
        before = memory.entry_record(conn, task_id(0))
    gate = Barrier(8)

    def claim(agent):
        with closing(memory.connect(path)) as conn:
            update = payload(0, "p0", "Claim by synthetic agent %d" % agent, "in_progress")
            update["expected_updated_at"] = before["updated_at"]
            gate.wait(timeout=30)
            try:
                with memory.transaction(conn):
                    memory.entry_put(conn, update)
                return "accepted"
            except memory.MemoryError as exc:
                if "update conflict" not in str(exc):
                    raise
                return "stale"

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(claim, range(8)))
    if claims.count("accepted") != 1 or claims.count("stale") != 7:
        raise AssertionError(claims)
    with closing(memory.connect(path)) as conn:
        rev = conn.execute("SELECT count(*) FROM entry_history").fetchone()[0]
        edge_id = "synthetic-atomic-link"
        staged = payload(0, "p0", "Partial task", "planned")
        staged["id"] = "task:synthetic-atomic"
        class InjectedFailure(Exception):
            pass
        try:
            with memory.transaction(conn):
                memory.entry_put(conn, staged)
                graph.put(conn, dict(id=edge_id, from_ref="entry:" + staged["id"],
                                     to_ref="entry:" + task_id(0), kind="informs",
                                     knowledge_state="confirmed", sources=[{"reference": "test://source"}]),
                          "edge", memory)
                raise InjectedFailure
        except InjectedFailure:
            pass
        assert memory.entry_record(conn, staged["id"]) is None
        for table, column in (("graph_edges", "id"), ("edge_history", "object_id")):
            assert conn.execute("SELECT 1 FROM " + table + " WHERE " + column + "=?", (edge_id,)).fetchone() is None
        assert conn.execute("SELECT count(*) FROM entry_history").fetchone()[0] == rev
    return {"stale_version_race": claims.count("stale"), "accepted": 1, "rolled_back_task_edge_history": True}


def interrupted_request(path, mode):
    conn = memory.connect(path)
    item = payload(0, "p0", "Synthetic interrupted request", "planned")
    item.update(id="task:exit-" + mode, event_id="request-" + mode, expected_updated_at=None)
    with memory.transaction(conn):
        memory.entry_put(conn, item)
        graph.put(conn, dict(id="link-" + mode, from_ref="entry:" + item["id"],
                             to_ref="entry:" + task_id(0), kind="informs", knowledge_state="confirmed",
                             sources=[{"reference": "test://request"}]), "edge", memory)
        if mode == "before":
            os._exit(37)  # Child only, disposable store. Skip cleanup to simulate loss of the worker.
    os._exit(38)


def crash_checks(path):
    context = mp.get_context("spawn")
    for mode, code in (("before", 37), ("after", 38)):
        child = context.Process(target=interrupted_request, args=(path, mode))
        child.start()
        child.join(30)
        if child.is_alive():
            child.terminate()
            child.join()
        if child.exitcode != code:
            raise AssertionError(("unexpected child exit", child.exitcode))
        with closing(memory.connect(path)) as conn:
            for table, column, identity in (
                ("entries", "id", "task:exit-" + mode), ("graph_nodes", "ref", "entry:task:exit-" + mode),
                ("entry_history", "entry_id", "task:exit-" + mode), ("entry_events", "event_id", "request-" + mode),
                ("graph_edges", "id", "link-" + mode), ("edge_history", "object_id", "link-" + mode),
            ):
                count = conn.execute("SELECT count(*) FROM " + table + " WHERE " + column + "=?", (identity,)).fetchone()[0]
                assert count == int(mode == "after"), (table, count)
            if mode == "after":
                item = payload(0, "p0", "Synthetic interrupted request", "planned")
                item.update(id="task:exit-after", event_id="request-after", expected_updated_at=None)
                with memory.transaction(conn):
                    assert memory.entry_put(conn, item)["status"] == "replayed"
                assert conn.execute("SELECT count(*) FROM entry_history WHERE entry_id=?", (item["id"],)).fetchone()[0] == 1
    return {"exit_before_commit": "absent", "exit_after_commit": "task_and_edge_once",
            "entry_only_retry_after_lost_reply": "replayed"}


def pinned_reader(path):
    with closing(memory.connect(path)) as writer_conn, closing(memory.connect(path, readonly=True)) as reader:
        writer_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        with memory.transaction(reader, write=False):
            before = memory.entry_record(reader, task_id(0))
            for i in range(96):
                with memory.transaction(writer_conn):
                    memory.entry_put(writer_conn, payload(0, "p0", "Snapshot %d" % i, "in_progress"))
            pinned = list(writer_conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
            assert memory.entry_record(reader, task_id(0)) == before
            wal_bytes = Path(str(path) + "-wal").stat().st_size
        released = list(writer_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
        assert memory.entry_record(reader, task_id(0))["title"] == "Snapshot 95"
        return {"writes": 96, "wal_bytes_pinned": wal_bytes, "passive_checkpoint": pinned,
                "checkpoint_after_reader": released, "wal_bytes_after": Path(str(path) + "-wal").stat().st_size}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Write a new JSON report")
    parser.add_argument("--sizes", nargs="+", type=int, default=SIZES)
    parser.add_argument("--compare-owner", action="store_true",
                        help="Compare direct writes with one local IPC writer on a fresh 1000-task store")
    args = parser.parse_args()
    if args.output.exists() or min(args.sizes) < 1000:
        parser.error("Choose a new output file and fixture sizes of at least 1000")
    report = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
              "machine": platform.machine(), "os": platform.system(), "reads": [], "writes": [],
              "runtime_sha256": {mod.__name__: hashlib.sha256(Path(mod.__file__).read_bytes()).hexdigest()
                                 for mod in (memory, graph)}}
    with tempfile.TemporaryDirectory(prefix="richi-tracker-synthetic-") as tmp:
        (Path(tmp) / "config.json").write_text("{}\n", encoding="utf-8")
        if args.compare_owner:
            path = Path(tmp) / "owner.db"
            with closing(memory.connect(path, create=True)) as conn:
                memory.initialize(conn, path)
                with memory.transaction(conn):
                    fixture(conn, 1000)
            report["owner_comparison"] = []
            for writers in (1, 16, 32):
                for kind in ("direct", "owner", "owner", "direct"):
                    if kind == "direct":
                        metrics = workload(path, writers, 40, 0, True, full_sync=True)
                    else:
                        metrics = single_owner(path, writers, 40)
                    report["owner_comparison"].append({"kind": kind, "metrics": metrics})
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, indent=2)
                stream.write("\n")
            return
        for size in args.sizes:
            path = Path(tmp) / ("synthetic-%d.db" % size)
            with closing(memory.connect(path, create=True)) as conn:
                memory.initialize(conn, path)
                with memory.transaction(conn):
                    fixture(conn, size)
                report["pragmas"] = {k: conn.execute("PRAGMA " + k).fetchone()[0]
                                    for k in ("journal_mode", "synchronous", "busy_timeout", "page_size", "wal_autocheckpoint")}
                report["sqlite_source_id"] = conn.execute("SELECT sqlite_source_id()").fetchone()[0]
                report["reads"].append(read_case(conn, size))
            print("Read cases finished:", size, flush=True)
        path = Path(tmp) / ("synthetic-%d.db" % min(args.sizes))
        for workers, rounds, hold, shared, with_map in ((1, 40, 0, True, False), (4, 40, 0, True, False),
                (16, 40, 0, True, False), (16, 40, 0, False, False), (16, 40, 0, True, True),
                (32, 20, 0, True, False),
                (16, 12, 10, True, False)):
            report["writes"].append(workload(path, workers, rounds, hold, shared, with_map))
            print("Write case finished:", workers, hold, shared, with_map, flush=True)
        report["writes"].append(workload(path, 16, 40, 0, True, full_sync=True))
        report["fresh_cli"] = [cli_bursts(path, workers, 8) for workers in (1, 16)]
        report["correctness"] = correctness(path)
        report["wal_reader"] = pinned_reader(path)
        report["worker_exit"] = crash_checks(path)
        with closing(memory.connect(path, readonly=True)) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
