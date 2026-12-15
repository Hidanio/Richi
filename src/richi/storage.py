"""Read-only workspace accounting and explicit, lossless index maintenance."""
import os
from pathlib import Path
import sqlite3
import stat
import time
from contextlib import contextmanager, nullcontext

from .compact import max_chars
from .output import rendered

BASE_TABLES = ("projects", "entries", "entry_projects", "relations", "entry_history", "entry_events")
GRAPH_TABLES = ("entities", "graph_nodes", "graph_edges", "entity_history", "edge_history")
SCENARIO_TABLES = ("scenario_runs", "scenario_steps", "scenario_events")
LOGICAL_COLUMNS = {
    "entries": ("title", "summary", "sources", "tags", "aliases"),
    "entities": ("title", "summary", "sources", "tags", "aliases"),
    "graph_edges": ("description", "sources"),
    "entry_history": ("before_json", "after_json"),
    "entity_history": ("before_json", "after_json"),
    "edge_history": ("before_json", "after_json"),
    "scenario_runs": ("definition_json", "inputs_json", "meta_json", "feedback_json"),
    "scenario_steps": ("result_json", "matrix_json", "baseline_fingerprints_json", "reason"),
    "scenario_events": ("detail_json",),
}
DERIVED_INDEX_PREFIXES = (
    "richi_search_",
    "richi_source_anchors",
    "richi_artifact_blob_dirty",
    "richi_brief_prefixes",
    "richi_semantic_",
)
FILE_AREAS = ("backups", "artifacts/git", "evaluations", "runtime")
SQL_SECONDS, FILE_SECONDS, FILE_ENTRIES = 5.0, 2.0, 10000
MAX_DIRECTORY_DEPTH, ANALYSIS_LIMIT = 32, 400


def _scope(args, database):
    return {"kind": "workspace_database", "workspace": getattr(args, "storage_workspace", None),
            "database": str(database)}


def _bound(value, maximum, api):
    if type(maximum) is not int or not 2000 <= maximum <= 100000:
        raise api.MemoryError("max_chars must be between 2000 and 100000")
    value["budget"] = {"max_chars": maximum, "output_chars": 0, "omitted_sections": []}
    def measure():
        for _ in range(8):
            size = len(rendered(value))
            if value["budget"]["output_chars"] == size:
                return size
            value["budget"]["output_chars"] = size
        return len(rendered(value))
    for field in ("deep", "files", "counts", "notes"):
        if measure() <= maximum:
            return value
        if field in value:
            value.pop(field)
            value["budget"]["omitted_sections"].append(field)
            value["coverage"]["output_complete"] = False
    if measure() > maximum:
        raise api.MemoryError("Storage report metadata exceeds max_chars; increase the budget")
    return value


@contextmanager
def sql_deadline(conn, seconds=SQL_SECONDS):
    until = time.monotonic() + seconds
    conn.set_progress_handler(lambda: int(time.monotonic() >= until), 1000)
    try:
        yield
    finally:
        conn.set_progress_handler(None, 0)


_deadline = sql_deadline


def _size(path):
    try:
        item = path.lstat()
    except FileNotFoundError:
        return {"status": "absent", "bytes": 0}
    except OSError:
        return {"status": "unavailable", "bytes": None}
    if not stat.S_ISREG(item.st_mode):
        return {"status": "skipped_nonregular", "bytes": None}
    return {"status": "present", "bytes": item.st_size}


def _inventory(database, artifact_root=None):
    """Use anchored directory descriptors, refusing symlinks at every level."""
    remaining, deadline = [FILE_ENTRIES], time.monotonic() + FILE_SECONDS
    reports, flags = {}, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root = os.open(str(database.parent), flags)
    except OSError:
        return {"areas": {}, "complete": False, "reason": "workspace_directory_unavailable"}
    def walk(descriptor, report, depth):
        with os.scandir(descriptor) as iterator:
            for item in iterator:
                if remaining[0] <= 0 or time.monotonic() >= deadline:
                    report.update(complete=False, reason="scan_budget")
                    return
                remaining[0] -= 1
                report["entries_examined"] += 1
                try:
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode):
                        report["skipped_links"] += 1
                        report["complete"] = False
                    elif stat.S_ISREG(info.st_mode):
                        report["file_count"] += 1
                        report["bytes"] += info.st_size
                    elif stat.S_ISDIR(info.st_mode):
                        if depth >= MAX_DIRECTORY_DEPTH:
                            report.update(complete=False, reason="depth_limit")
                            continue
                        child = os.open(item.name, flags, dir_fd=descriptor)
                        try:
                            walk(child, report, depth + 1)
                        finally:
                            os.close(child)
                    else:
                        report["skipped_special"] += 1
                        report["complete"] = False
                except OSError:
                    report["unavailable_entries"] += 1
                    report["complete"] = False
    try:
        areas = FILE_AREAS + (("artifact_objects",) if artifact_root is not None else ())
        for area in areas:
            report = {"file_count": 0, "bytes": 0, "entries_examined": 0, "skipped_links": 0,
                      "skipped_special": 0, "unavailable_entries": 0, "complete": True, "status": "present"}
            reports[area], descriptors, parent = report, [], root
            try:
                if area == "artifact_objects":
                    from .artifact_objects import directory_fd

                    with directory_fd(artifact_root / "blobs" / "sha256") as directory:
                        walk(directory, report, 0)
                    continue
                for part in area.split("/"):
                    parent = os.open(part, flags, dir_fd=parent)
                    descriptors.append(parent)
                walk(parent, report, 0)
            except FileNotFoundError:
                report["status"] = "absent"
            except OSError:
                report.update(status="unavailable_or_link", complete=False)
            finally:
                for descriptor in reversed(descriptors):
                    os.close(descriptor)
    finally:
        os.close(root)
    return {"areas": reports, "complete": all(item["complete"] for item in reports.values()),
            "limits": {"entries": FILE_ENTRIES, "seconds": FILE_SECONDS, "depth": MAX_DIRECTORY_DEPTH},
            "measurement": "regular-file logical bytes; hard links counted per entry; no contents read"}


def _deep(conn, tables):
    result = {"logical_text_bytes": {}, "logical_complete": True}
    try:
        for table, columns in LOGICAL_COLUMNS.items():
            if table not in tables:
                continue
            expression = " + ".join("coalesce(length(CAST(%s AS BLOB)),0)" % column for column in columns)
            result["logical_text_bytes"][table] = conn.execute(
                "SELECT coalesce(sum(" + expression + "),0) FROM " + table).fetchone()[0]
    except sqlite3.OperationalError as exc:
        if "interrupted" not in str(exc).lower():
            raise
        result["logical_complete"] = False
    try:
        objects = {row[0]: (row[1], row[2]) for row in conn.execute(
            "SELECT name, type, tbl_name FROM sqlite_master WHERE type IN ('table','index')")}
        grouped = {}
        for row in conn.execute("SELECT name, sum(pgsize), sum(unused), count(*) FROM dbstat GROUP BY name ORDER BY name"):
            # Do not expose custom schema names; report only size categories.
            name = row[0]
            kind, table = objects.get(name, (None, None))
            if name.startswith("entries_fts"):
                category = "fts"
            elif name.startswith(DERIVED_INDEX_PREFIXES) or (table and table.startswith(DERIVED_INDEX_PREFIXES)):
                category = "derived_indexes"
            elif table in ("entry_history", "entity_history", "edge_history"):
                category = "history"
            elif table == "entry_events":
                category = "idempotency"
            elif kind == "index":
                category = "secondary_indexes"
            elif table in SCENARIO_TABLES:
                category = "scenarios"
            elif table in ("entries", "entities", "graph_edges", "projects", "relations"):
                category = "current_records"
            else:
                category = "metadata_and_links"
            sums = grouped.setdefault(category, {"allocated_bytes": 0, "unused_bytes": 0, "pages": 0})
            for key, count in zip(("allocated_bytes", "unused_bytes", "pages"), row[1:]):
                sums[key] += count
        result["physical_pages"] = {"status": "measured", "by_category": grouped,
                                    "excludes": "freelist, WAL and external files"}
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if not any(phrase in message for phrase in ("no such table: dbstat", "no such module", "interrupted")):
            raise
        result["physical_pages"] = {"status": "incomplete" if "interrupted" in message else "unavailable"}
    result["logical_measurement"] = "UTF-8 bytes of named text columns, not complete rows or physical allocation"
    result["columns"] = {table: list(columns) for table, columns in LOGICAL_COLUMNS.items() if table in tables}
    return result


def stats_sql(conn, args, api, database):
    """Collect SQLite-side storage metrics inside an already open read transaction."""
    report = {"status": "observed", "scope": _scope(args, database), "observed_at": api.now(),
              "sqlite_version": sqlite3.sqlite_version,
              "coverage": {"database_complete": True, "files_requested": bool(args.files),
                           "files_complete": None, "deep_requested": bool(args.deep), "output_complete": True}}
    with sql_deadline(conn, SQL_SECONDS):
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        report["schema_version"], report["search_backend"] = version, api.backend(conn)
        pages = {name: conn.execute("PRAGMA " + name).fetchone()[0]
                 for name in ("page_size", "page_count", "freelist_count")}
        report["database_pages"] = dict(pages, allocated_bytes=pages["page_size"] * pages["page_count"],
                                        free_page_bytes=pages["page_size"] * pages["freelist_count"])
        from . import scenario_registry
        from .checkpoint_data import index as checkpoint_index
        tables = BASE_TABLES + (GRAPH_TABLES if version >= 2 else ())
        if version >= 4 and not api.graph.is_artifact_draft(conn):
            tables += ("tracker_items", "tracker_links", "tracker_receipts")
        if version >= 5:
            tables += ("tracker_board",)
        if scenario_registry.has_scenario_tables(conn):
            tables += SCENARIO_TABLES
        report["counts"] = {}
        try:
            for table in tables:
                report["counts"][table] = conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
            report["task_checkpoints"] = checkpoint_index.stats(conn)
            if api.graph.has_artifacts(conn):
                unique = conn.execute(
                    "SELECT count(*),coalesce(sum(size_bytes),0) FROM artifact_blobs"
                ).fetchone()
                logical = conn.execute(
                    "SELECT coalesce(sum(size_bytes),0) FROM artifact_files JOIN artifact_blobs USING(sha256)"
                ).fetchone()[0]
                report["artifact_objects"] = {"logical_bytes": logical, "unique_bytes": unique[1], "unique_objects": unique[0]}
        except sqlite3.OperationalError as exc:
            if "interrupted" not in str(exc).lower():
                raise
            report["coverage"]["database_complete"] = False
        if args.deep:
            report["deep"] = _deep(conn, tables)
            if (not report["deep"]["logical_complete"] or report["deep"]["physical_pages"]["status"] != "measured"):
                report["coverage"]["database_complete"] = False
    return report


def stats_files(report, args, api, database):
    """Measure filesystem files outside the SQLite read transaction so WAL checkpoints are not held."""
    report["database_files"] = {"main": _size(database), "wal": _size(Path(str(database) + "-wal")),
                                "shm": _size(Path(str(database) + "-shm"))}
    if args.files:
        report["files"] = _inventory(database, getattr(args, "artifact_root", None))
        report["coverage"]["files_complete"] = report["files"]["complete"]
    report["notes"] = ["One observation measures size, not growth rate; file sizes are not an atomic snapshot.",
                       "Freelist bytes are reusable inside SQLite, not a promise of reclaimable disk space.",
                       "No checkpoint, integrity check, deletion or knowledge mutation was performed."]
    return _bound(report, args.max_chars, api)


_stats_sql = stats_sql
_stats_files = stats_files


def _stats(conn, args, api, database):
    with api.transaction(conn, write=False):
        report = stats_sql(conn, args, api, database)
    return stats_files(report, args, api, database)


def _planner_action(version):
    if version < (3, 32, 0):
        return {"action": "planner_optimize", "status": "skipped", "reason": "bounded_analysis_unavailable"}
    return {"action": "planner_optimize", "status": "planned", "analysis_limit": ANALYSIS_LIMIT,
            "pragma": "optimize=0x10002" if version >= (3, 46, 0) else "optimize"}


def _fts_action(conn, backend, api):
    if backend != "fts5":
        return {"action": "fts_optimize", "status": "skipped", "reason": "scan_backend"}
    from . import index_check

    try:
        with sql_deadline(conn, SQL_SECONDS):
            kind, fts_errors = index_check.inspect_fts(conn, backend, api)
    except sqlite3.OperationalError as exc:
        if not index_check.is_interrupt(exc):
            raise
        kind, fts_errors = "ok", []
    if kind == "schema_error":
        err = api.MemoryError("Cannot maintain FTS index: " + fts_errors[0] + "; run richi check")
        err.code = "integrity_error"
        raise err
    if kind == "drift":
        return {"action": "fts_rebuild", "status": "planned", "reason": "repair_fts_drift"}
    return {"action": "fts_optimize", "status": "planned", "reason": "merge_fts_segments"}


def _optimize(conn, args, api, database):
    from . import index_check

    if args.apply:
        if getattr(args, "project_path", None) is not None:
            raise api.MemoryError("storage optimize --apply is workspace-wide; omit --project-path")
        if conn.in_transaction:
            raise api.MemoryError("Storage maintenance requires no active transaction")
        if conn.execute("PRAGMA query_only").fetchone()[0]:
            raise api.MemoryError("Storage maintenance requires a writable connection")
    with index_check.untrusted_schema(conn):
        with (nullcontext() if conn.in_transaction else api.transaction(conn, write=False)):
            backend = api.backend(conn)
            fts_act = _fts_action(conn, backend, api)
        actions = [fts_act, _planner_action(sqlite3.sqlite_version_info)]
        report = {"status": "plan", "scope": _scope(args, database), "actions": actions,
                  "coverage": {"output_complete": True}, "backup": None,
                  "notice": "Index maintenance only: no deletion, VACUUM, checkpoint or application schema change. Speed and disk savings are not guaranteed."}
        if not args.apply:
            return _bound(report, args.max_chars, api)
        # Validate the predictable response before backup/index writes.
        report["backup"] = str(database.parent / "backups" / (database.stem + "-" + "0" * 22 + ".sqlite3"))
        preview = dict(report, status="applied", actions=[dict(action, status="completed")
            if action["status"] == "planned" else dict(action) for action in actions])
        _bound(preview, args.max_chars, api)
        report["backup"] = api.backup(conn, database, None)["backup"]
        original_limit = None
        try:
            with api.transaction(conn), sql_deadline(conn, 30.0):
                if backend == "fts5" and actions[0]["status"] == "planned":
                    valid, reason = index_check.fts_schema_valid(conn, api)
                    if not valid:
                        err = api.MemoryError("Cannot maintain FTS index: " + reason + "; run richi check")
                        err.code = "integrity_error"
                        raise err
                    if actions[0]["action"] == "fts_rebuild":
                        conn.execute("INSERT INTO entries_fts(entries_fts) VALUES ('rebuild')")
                    conn.execute("INSERT INTO entries_fts(entries_fts) VALUES ('optimize')")
                if actions[1]["status"] == "planned":
                    original_limit = conn.execute("PRAGMA analysis_limit").fetchone()[0]
                    conn.execute("PRAGMA analysis_limit=" + str(ANALYSIS_LIMIT))
                    conn.execute("PRAGMA " + actions[1]["pragma"]).fetchall()
        except (sqlite3.Error, OSError) as exc:
            raise api.MemoryError("Storage optimization failed; index transaction rolled back; backup retained at " +
                                  report["backup"] + ": " + str(exc)) from exc
        finally:
            if original_limit is not None:
                conn.execute("PRAGMA analysis_limit=" + str(original_limit))
    for action in actions:
        if action["status"] == "planned":
            action["status"] = "completed"
    report["status"] = "applied"
    return _bound(report, args.max_chars, api)


def add_commands(commands, api):
    parser = commands.add_parser("storage", help="Measure storage use; optionally maintain indexes")
    actions = parser.add_subparsers(dest="action", required=True)
    stats = actions.add_parser("stats", help="Read-only storage size and growth inputs")
    stats.add_argument("--deep", action="store_true", help="Scan text bytes and optional dbstat page attribution")
    stats.add_argument("--files", action="store_true", help="Bounded inventory of known workspace directories")
    stats.add_argument("--max-chars", type=max_chars, default=8000)
    optimize = actions.add_parser("optimize", help="Show a plan; --apply backs up then maintains indexes")
    optimize.add_argument("--apply", action="store_true", help="Make a verified backup, then maintain indexes")
    optimize.add_argument("--max-chars", type=max_chars, default=8000)


def run(conn, args, api, database):
    database = Path(database)
    if args.action == "stats":
        return _stats(conn, args, api, database)
    if args.action == "optimize":
        return _optimize(conn, args, api, database)
    raise api.MemoryError("Unknown storage action")
