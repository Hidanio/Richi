"""Small, durable snapshots of explicitly linked experiments at task completion."""
import json
import os
from pathlib import Path
import shutil
import subprocess


def _working_directories():
    binary = shutil.which("lsof", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if not binary:
        return None
    try:
        run = subprocess.run([binary, "-nP", "-a", "-u", str(os.getuid()), "-d", "cwd", "-F0pcn"],
                             capture_output=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if run.returncode or not run.stdout:
        return None
    result = []
    pid, command = None, ""
    for field in run.stdout.split(b"\0"):
        field = field.lstrip(b"\n")
        if field.startswith(b"p"):
            pid = int(field[1:]) if field[1:].isdigit() else None
            command = ""
        elif field.startswith(b"c"):
            command = os.fsdecode(field[1:])
        elif field.startswith(b"n/") and pid and pid != os.getpid():
            result.append((Path(os.fsdecode(field[1:])), {"pid": pid, "name": command}))
    return result


def finish_review(settings, experiment, project, *, timeout=None):
    from . import cleanup
    from .errors import MemoryError

    try:
        report = cleanup.finish_report(settings, experiment, checked_project=project, timeout=timeout)
    except MemoryError as exc:
        # The tracker checks for a committed receipt before it needs a new review.
        return None, None, exc
    return report, card(report), None


def card(report):
    processes = _working_directories() if report["items"] else []
    by_directory = {}
    for cwd, proc in processes or ():
        for parent in (cwd, *cwd.parents):
            by_directory.setdefault(str(parent), []).append(proc)
    rows = []
    for item in report["items"]:
        if item["status"] == "missing":
            continue
        path = item["path"]
        active = by_directory.get(path, [])
        outputs = item.get("possible_outputs", [])
        priority = "in_use" if active else "preserve" if outputs or item["status"] == "review" else "inspect"
        rows.append(dict(path=path, kind=item["kind"], priority=priority, reason=item["reason"],
                         size_complete=item["size_complete"], bytes_allocated=item["bytes_allocated"],
                         outputs=outputs, processes=active[:5]))
    order = {"in_use": 0, "preserve": 1, "inspect": 2}
    rows.sort(key=lambda row: (order[row["priority"]], -row["bytes_allocated"], row["path"]))
    return dict(title="Разобрать файлы задачи", experiment=report["experiment"], items=rows[:20],
                items_omitted=max(0, len(rows) - 20) + report.get("unmeasured_items", 0),
                process_check="cwd" if processes is not None else "unavailable")


def recent(conn, receipt=None):
    if conn.execute("PRAGMA user_version").fetchone()[0] < 5:
        return []
    query = """SELECT r.seq, r.result_json, e.title FROM tracker_receipts r
               JOIN entries e ON e.id = r.task_id
               WHERE r.changed=1 AND instr(r.result_json, '"experiment":') > 0"""
    rows = list(conn.execute(query + " ORDER BY r.seq DESC LIMIT 20"))
    if receipt and all(row[0] != receipt for row in rows):
        rows.extend(conn.execute(query + " AND r.seq=?", (receipt,)))
    cards = []
    for seq, payload, title in rows:
        event = json.loads(payload)
        if event.get("action") == "finish" and event.get("experiment"):
            cards.append(dict(event.get("task_files") or {"experiment": event["experiment"], "legacy": True},
                              receipt=seq, task_id=event["task_id"], project=event["project"], task_title=title,
                              recorded_at=event["recorded_at"]))
    return cards
