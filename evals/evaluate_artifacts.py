#!/usr/bin/env python3
"""Measure artifact publication and export on an installed Richi in a disposable profile."""

import argparse
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import patch
import hashlib
import json
import os
from pathlib import Path
import platform
import resource
import subprocess
import sys
import tempfile
import time
import tracemalloc

from richi import memory


def fixed_bundle(root, bundle):
    from richi_launcher.config import resolve_settings
    from richi import artifact_workspace as workspace

    store = "a22c0000-0000-4000-8000-000000000001"
    uid = "47b83ce9-b808-4b31-adce-a88e299da2e2"
    expected = "e59edb25e85243a8c5bafb777eb12ba11ec2d078e974cecc82e284e6940ad60d"
    assert hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest() == expected
    db = root / "restored" / "memory.sqlite3"
    settings = resolve_settings(db=str(db))
    workspace.registry_path().parent.mkdir(parents=True, exist_ok=True)
    workspace.persist(
        {
            workspace.key_for(settings): dict(
                uuid=store, database=str(settings.database), data_dir=str(settings.data_dir), state="active"
            )
        }
    )

    def cli(*args):
        return json.loads(
            subprocess.check_output([sys.executable, "-I", "-m", "richi", "--db", str(db), *args])
        )

    recovery = cli("artifact", "restore", str(bundle))
    assert recovery["bundle_id"] == expected
    assert cli("entry", "get", "note")["summary"] == "Independent sample"
    uri = "richi://artifact/" + store + "/trial/versions/" + uid
    assert cli("artifact", "receipt", "trial1")["version_uri"] == uri
    assert cli("artifact", "cat", uri + "/metrics.json")["text"] == '{"p95_ms":8.4}\n'
    return dict(fixed_bundle_id=expected, first_read="metrics.json")


def worker(root, mode, size):
    root = Path(root)
    database = root / "db" / "memory.sqlite3"
    parser = memory.parser()

    def command(*words):
        return memory.run(parser.parse_args(["--db", str(database), *map(str, words)]), parser)

    command("init")
    project = root / "project.json"
    project.write_text(json.dumps({"id": "trial", "name": "Synthetic trial"}))
    command("project", "upsert", "--json", project)
    path = root / "input"
    data_hash = hashlib.sha256()
    if mode == "bytes":
        block = b"x" * (1 << 20)
        with path.open("wb") as file:
            for _ in range(size):
                file.write(block)
                data_hash.update(block)
        del block
    else:
        path.mkdir()
        for i in range(size):
            (path / ("item-%05d.txt" % i)).write_text("stable")

    def submit():
        return command(
            "artifact",
            "put",
            path,
            "--id",
            "trial",
            "--base",
            "0",
            "--type",
            "benchmark",
            "--title",
            "Trial",
            "--project",
            "trial",
            "--request-id",
            "trial",
        )

    start = time.monotonic()
    if mode == "pilot":
        from richi import artifacts

        started = threading.Event()
        timings = {}
        original = artifacts.Catalog.publish

        def contending_writer():
            with closing(memory.connect(database)) as conn:
                started.set()
                before = time.monotonic()
                with memory.transaction(conn):
                    timings["second_writer_wait_seconds"] = time.monotonic() - before

        def observe(*args, **kwargs):
            nonlocal pending
            pending = executor.submit(contending_writer)
            if not started.wait(10):
                raise RuntimeError("Second writer did not start")
            timings["transaction_start"] = time.monotonic()
            return original(*args, **kwargs)

        with (
            ThreadPoolExecutor(max_workers=1) as executor,
            patch.object(artifacts.Catalog, "publish", observe),
        ):
            pending = None
            receipt = submit()
            publish = time.monotonic() - start
            timings["transaction_to_receipt_seconds"] = time.monotonic() - timings.pop("transaction_start")
            pending.result(timeout=30)
        bundle = root / "bundle"
        start = time.monotonic()
        command("artifact", "backup", "--output", bundle)
        timings["backup_seconds"] = time.monotonic() - start
        timings["bundle_bytes"] = sum(p.stat().st_size for p in bundle.rglob("*") if p.is_file())
        with closing(memory.connect(database)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        # Move this disposable database and all its journals aside to model a cold target.
        old = root / "before-loss"
        database.parent.rename(old)
        start = time.monotonic()
        command("artifact", "restore", bundle)
        first = command("artifact", "cat", receipt["files"][0]["uri"])
        assert first["text"] == "stable" and receipt["file_count"] == size
        timings["restore_to_verified_file_seconds"] = time.monotonic() - start
        return dict(manifest_files=size, publish_seconds=publish, **timings)
    receipt = submit()
    publish = time.monotonic() - start
    if mode == "bytes":
        uri = receipt["files"][0]["uri"]
        tracemalloc.start()
        start = time.monotonic()
        result = command("artifact", "export", uri, root / "result")
        duration = time.monotonic() - start
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        with (root / "result").open("rb") as stream:
            counted = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                counted.update(chunk)
        assert counted.hexdigest() == data_hash.hexdigest() and result["size_bytes"] == size * (1 << 20)
        assert peak <= 8 * (1 << 20), peak
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return dict(
            size_mib=size,
            publish_seconds=publish,
            export_seconds=duration,
            peak_python_bytes=peak,
            peak_process_rss_bytes=rss if sys.platform == "darwin" else rss * 1024,
        )
    count = 0
    last = None
    pages = 0
    after = []
    while True:
        result = command(
            "artifact",
            "show",
            receipt["version_uri"],
            "--section",
            "files",
            "--limit",
            "200",
            "--max-chars",
            "100000",
            *after,
        )
        pages += 1
        for item in result["files"]:
            assert last is None or last < item["path"]
            last = item["path"]
            count += 1
        if not result["has_more"]:
            break
        after = ["--after", result["next_after"]]
    assert count == size
    return dict(manifest_files=count, pages=pages, publish_seconds=publish)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", nargs=3, metavar=("ROOT", "MODE", "SIZE"), help=argparse.SUPPRESS)
    parser.add_argument(
        "--fixed-bundle", type=Path, help="Also read the frozen synthetic format-1 compatibility sample"
    )
    args = parser.parse_args()
    if args.worker:
        root, mode, value = args.worker
        result = (
            fixed_bundle(Path(root), Path(value)) if mode == "fixture" else worker(root, mode, int(value))
        )
        print(json.dumps(result))
        return
    results = []
    trials = [("bytes", 64), ("bytes", 256), ("manifest", 4096), ("pilot", 10000)]
    if args.fixed_bundle:
        trials.append(("fixture", args.fixed_bundle.resolve()))
    for mode, size in trials:
        with tempfile.TemporaryDirectory(prefix="richi-artifact-eval-") as tmp:
            profile = Path(tmp) / "profile"
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(("RICHI_", "CODEX_", "CLAUDE", "CURSOR_", "ANTIGRAVITY_"))
            }
            env.update(
                HOME=str(profile),
                XDG_CONFIG_HOME=str(profile / "config"),
                XDG_DATA_HOME=str(profile / "data"),
            )
            raw = subprocess.check_output(
                [sys.executable, __file__, "--worker", tmp, mode, str(size)], env=env
            )
            results.append(json.loads(raw))
    print(
        json.dumps(
            dict(platform=platform.platform(), python=platform.python_version(), results=results), indent=2
        )
    )


if __name__ == "__main__":
    main()
