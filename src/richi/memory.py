#!/usr/bin/env python3
"""Local project memory. Python 3.9+, stdlib only; see README.md."""

import argparse
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from . import graph
from .artifact_format import digest as payload_digest
from . import compact
from . import measurements
from .compact import bounded
from . import output
from . import projects
from .errors import MemoryError, store_busy as _store_busy
from . import revisions
from . import decision_cards


# Newest storage schema: new stores are created with it and migrate targets it.
# Release contract (docs/RELEASING.md): SCHEMA stays a top-level int literal,
# because bootstrap parses it for generations installed by 1.0.1, and support
# is every schema from 1 to SCHEMA.
SCHEMA = 8
SUPPORTED_VERSIONS = set(range(1, SCHEMA + 1))
# Frozen at 2. Updaters up to 1.0.1 read memory.VERSION in a release's
# self-check as its map wire schema and refuse the update unless it equals 2,
# so changing it would strand those installations. Storage code uses SCHEMA.
VERSION = 2
BASE = Path(__file__).resolve().parent
KINDS = {"task", "decision", "fact", "note", "investigation", "experiment", "procedure"}
STATES = {"planned", "in_progress", "implemented", "merged", "released", "blocked", "done"}
KNOWLEDGE = {"confirmed", "hypothesis", "superseded"}
PROJECT_FIELDS = ("id", "name", "repo_path", "description", "source", "verified_at")
ENTRY_FIELDS = ("id", "kind", "title", "summary", "jira_key", "work_state",
                "knowledge_state", "sources", "tags", "aliases", "created_at", "updated_at", "verified_at")
RELATION_FIELDS = ("id", "from_project", "to_project", "kind", "description", "source",
                   "knowledge_state", "verified_at")
FTS_UPDATE_TRIGGER_SQL = """CREATE TRIGGER entries_fts_update AFTER UPDATE ON entries
WHEN old.rowid IS NOT new.rowid OR old.id IS NOT new.id OR old.title IS NOT new.title
    OR old.summary IS NOT new.summary OR old.jira_key IS NOT new.jira_key
    OR old.tags IS NOT new.tags OR old.aliases IS NOT new.aliases BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, id, title, summary, jira_key, tags, aliases)
    VALUES ('delete', old.rowid, old.id, old.title, old.summary, old.jira_key, old.tags, old.aliases);
    INSERT INTO entries_fts(rowid, id, title, summary, jira_key, tags, aliases)
    VALUES (new.rowid, new.id, new.title, new.summary, new.jira_key, new.tags, new.aliases);
END"""
FTS_SQL = """
CREATE VIRTUAL TABLE entries_fts USING fts5(
    id, title, summary, jira_key, tags, aliases, content='entries', content_rowid='rowid'
)
;
CREATE TRIGGER entries_fts_insert AFTER INSERT ON entries BEGIN
    INSERT INTO entries_fts(rowid, id, title, summary, jira_key, tags, aliases)
    VALUES (new.rowid, new.id, new.title, new.summary, new.jira_key, new.tags, new.aliases);
END
;
CREATE TRIGGER entries_fts_delete AFTER DELETE ON entries BEGIN
    INSERT INTO entries_fts(entries_fts, rowid, id, title, summary, jira_key, tags, aliases)
    VALUES ('delete', old.rowid, old.id, old.title, old.summary, old.jira_key, old.tags, old.aliases);
END
;
""" + FTS_UPDATE_TRIGGER_SQL + "\n;\n"


class NotFoundError(MemoryError):
    """The requested object is absent from the selected knowledge states."""
    code = "not_found"


class UsageError(MemoryError):
    """Invalid command-line arguments; names the help page for the command."""
    code = "usage_error"

    def __init__(self, message, target=None):
        super().__init__(message)
        self.details = dict({"error": message, "code": self.code}, **({"help": target} if target else {}))


def usage(message, target):
    """A UsageError whose message ends with the help page to read."""
    message = message.rstrip()
    if not message.endswith((".", "?", "!")):
        message += "."
    return UsageError(message + " See '" + target + "'.", target)


def _help_target(prog):
    """The `richi help ...` page of a parser, without help presentation."""
    return " ".join(["richi", "help"] + prog.split()[1:])


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def next_updated_at(*previous):
    """Allocate a UTC version while the caller holds the write lock.

    The clock can repeat or go backwards. Advance past versions written by
    Richi, while leaving older formats and opaque versions readable.
    """
    return revisions.next_timestamp(now(), previous)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def git_helpers():
    """Return (git_sources, git_legacy) without forcing leaf callers into the core import cycle."""
    from . import git_legacy, git_sources
    return git_sources, git_legacy


def resolve_project_checkout(conn, project_path, expected_id=None):
    """Return (checked_project_id, checked_checkout_root) for --project-path."""
    from .projects import checkout_root, ensure_project_match
    matched = ensure_project_match(conn, project_path, expected_id=expected_id)
    project = matched["project"]
    return project["id"], checkout_root(matched, project_path)


def string(value, field, nullable=False, empty=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or (not empty and not value.strip()) or "\x00" in value:
        raise MemoryError("{} must be {}string".format(field, "a nonempty " if not empty else "a "))
    return value


def identifier(value, field="id"):
    value = string(value, field)
    if len(value) > 200 or any(ord(ch) < 32 for ch in value):
        raise MemoryError("{} must be at most 200 characters without control characters".format(field))
    return value


def timestamp(value, field):
    if value is None:
        return None
    string(value, field)
    try:
        if len(value) == 10:
            date.fromisoformat(value)
        else:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone required")
    except ValueError:
        raise MemoryError("{} must be an ISO date or ISO timestamp with timezone".format(field))
    return value


def enum(value, field, choices, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or value not in choices:
        raise MemoryError("{} must be one of: {}".format(field, ", ".join(sorted(choices))))
    return value


def fields(obj, allowed):
    unknown = set(obj) - set(allowed)
    if unknown:
        raise MemoryError("Unknown fields: " + ", ".join(sorted(unknown)))


def sources(value):
    if not isinstance(value, list) or len(value) > 100:
        raise MemoryError("sources must be an array of at most 100 objects")
    result = []
    for source in value:
        if not isinstance(source, dict):
            raise MemoryError("Each source must be an object with a reference")
        fields(source, {"reference", "label", "observed_at", "type", "revision", "locator", "sha256", "git",
                        "measurements"})
        item = {"reference": string(source.get("reference"), "source.reference")}
        for key in ("label", "type"):
            if key in source:
                item[key] = string(source[key], "source." + key)
        for key in ("revision", "locator"):
            if key in source:
                text = string(source[key], "source." + key)
                if len(text) > 1024 or any(ord(char) < 32 for char in text):
                    raise MemoryError("source.{} must be at most 1024 characters without control characters".format(key))
                item[key] = text
        if "sha256" in source:
            digest = string(source["sha256"], "source.sha256")
            if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                raise MemoryError("source.sha256 must contain exactly 64 hexadecimal characters")
            item["sha256"] = digest.lower()
        if "observed_at" in source:
            item["observed_at"] = timestamp(source["observed_at"], "source.observed_at")
        if "measurements" in source:
            try:
                measurements.validate(source["measurements"])
            except ValueError as exc:
                raise MemoryError(str(exc)) from exc
            item["measurements"] = source["measurements"]
        if "git" in source:
            from . import git_evidence
            item["git"] = source["git"]
            git_evidence.validate_anchor(item)
        result.append(item)
    return result


def string_list(value, field):
    if not isinstance(value, list) or len(value) > 100:
        raise MemoryError(field + " must be an array of at most 100 nonempty strings")
    return sorted(set(string(item, field) for item in value))


def payload(path):
    try:
        if path == "-":
            data = sys.stdin.read(10_000_001)
        else:
            with open(Path(path).expanduser(), encoding="utf-8") as handle:
                data = handle.read(10_000_001)
        if len(data) > 10_000_000:
            raise MemoryError("JSON input exceeds 10 million characters")
        value = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise MemoryError("Invalid JSON: " + str(exc))
    items = value if isinstance(value, list) else [value]
    if not items or len(items) > 1000 or not all(isinstance(x, dict) for x in items):
        raise MemoryError("JSON input must be an object or an array of 1–1000 objects")
    ids = [identifier(x.get("id")) for x in items]
    if len(ids) != len(set(ids)):
        raise MemoryError("Duplicate IDs in one batch are not allowed")
    return items


@contextmanager
def transaction(conn, write=True):
    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def execute_script(conn, script):
    # Unlike executescript(), this preserves our explicit atomic transaction.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        raise MemoryError("Incomplete schema statement")


def connect(path, create=False, readonly=False, timeout=10):
    """Open the store; timeout is how many seconds a statement waits for a lock.

    A read-only connection is returned after its first read (_first_read), so
    a store that cannot be read fails here with the error of that read.
    """
    if create and readonly:
        raise MemoryError("Cannot create a read-only database")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=timeout, isolation_level=None)
    else:
        if not path.is_file():
            raise MemoryError("Database does not exist; run init first: " + str(path))
        mode = "ro" if readonly else "rw"
        conn = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=timeout, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = %d" % (timeout * 1000))
    conn.execute("PRAGMA temp_store = MEMORY")
    if readonly:
        conn.execute("PRAGMA query_only = ON")
        try:
            _first_read(conn, path, timeout)
        except BaseException:
            conn.close()
            raise
    return conn


def _first_read(conn, path, timeout):
    """Read through a read-only connection, creating missing WAL files once.

    SQLite opens a WAL database's -wal and -shm files at the first read. The
    system SQLite of macOS does not create a missing -wal file for a read-only
    connection, so there a store copied as a single file fails that read with
    "unable to open database file". Only after that error, a read-write
    connection creates the files; the database itself is not changed. If that
    fails too, as in a read-only directory, the first error is raised unchanged.
    """
    try:
        conn.execute("PRAGMA user_version").fetchone()
    except sqlite3.OperationalError as exc:
        # Python reports SQLITE_CANTOPEN as a code only from 3.11; this is its text.
        if str(exc) != "unable to open database file" or not _created_wal_files(conn, path, timeout):
            raise


def connect_workspace(path, **options):
    """Validate the identity on the same connection that will serve the command or map request."""
    from .artifact_workspace import check_registered_database

    conn = connect(path, **options)
    try:
        check_registered_database(path, conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _created_wal_files(conn, path, timeout):
    """True once a read-write connection made the WAL files and conn read the store."""
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout,
                                     isolation_level=None)) as writer:
            writer.execute("PRAGMA query_only = ON")
            writer.execute("PRAGMA user_version").fetchone()
            # Read before the writer closes: SQLite removes the files with the last connection.
            conn.execute("PRAGMA user_version").fetchone()
    except sqlite3.Error:
        return False
    return True


def add_backlog_task(conn, values, *, run_id=None):
    """Create or replay the tracker receipt for a scenario's backlog task."""
    from . import tracker
    return tracker.command_receipt(conn, "add", values, run_id=run_id)


def require_tracker_v4(conn):
    # Preparing the public tracker layout probe reads no application rows.
    try:
        conn.execute("""SELECT i.project_id, i.entry_id, i.role, i.state, i.task_id, i.source_ref,
                        l.edge_id, r.seq, r.request_id, r.project_id, r.todo_id, r.task_id,
                        r.recorded_at, r.changed, r.payload_hash, r.result_json
                        FROM tracker_items i, tracker_links l, tracker_receipts r LIMIT 0""")
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc) and "no such column" not in str(exc):
            raise
        raise MemoryError("Unrecognized schema 4 layout. Use the Richi runtime that created this store.") from exc


def backend(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in SUPPORTED_VERSIONS:
        raise MemoryError("Unsupported schema version {}; this CLI supports schemas 1 through {}. No migration was attempted.".format(version, SCHEMA))
    if version == 4 and not graph.is_artifact_draft(conn):
        require_tracker_v4(conn)
    row = conn.execute("SELECT value FROM metadata WHERE 1=1 AND key = 'search_backend'").fetchone()
    if row is None or row[0] not in {"fts5", "scan"}:
        raise MemoryError("Missing or invalid search_backend metadata")
    return row[0]


def check_initializable(conn):
    """Refuse incompatible stores before reserving an identity or changing the journal mode."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 4 and not graph.is_artifact_draft(conn):
        require_tracker_v4(conn)
    if 0 < version < SCHEMA:
        raise MemoryError("Existing schema {} requires an explicit migrate command, which backs up the store first".format(version))
    if version not in {0, SCHEMA}:
        backend(conn)
    if version == 0 and conn.execute(
            "SELECT name FROM sqlite_master WHERE 1=1 AND name NOT LIKE 'sqlite_%'").fetchone():
        raise MemoryError("Refusing to initialize a nonempty database with an unknown schema")
    if version == SCHEMA:
        backend(conn)


def initialize(conn, path, store_uuid=None):
    check_initializable(conn)
    conn.execute("PRAGMA journal_mode = WAL")
    with transaction(conn):
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA:
            return {"database": str(path), "schema_version": SCHEMA, "search_backend": backend(conn), "status": "existing"}
        if version != 0:
            backend(conn)
        existing = conn.execute("SELECT name FROM sqlite_master WHERE 1=1 AND name NOT LIKE 'sqlite_%'").fetchall()
        if existing:
            raise MemoryError("Refusing to initialize a nonempty database with an unknown schema")
        execute_script(conn, (BASE / "schema.sql").read_text(encoding="utf-8"))
        execute_script(conn, (BASE / "graph_schema.sql").read_text(encoding="utf-8"))
        execute_script(conn, (BASE / "tracker_schema.sql").read_text(encoding="utf-8"))
        execute_script(conn, (BASE / "board_schema.sql").read_text(encoding="utf-8"))
        graph.index_tracker_sources(conn)
        from .artifact_workspace import install_schema
        install_schema(conn, sys.modules[__name__], store_uuid)
        execute_script(conn, (BASE / "scenario_schema.sql").read_text(encoding="utf-8"))
        measurements.index_inline_sources(conn)
        conn.execute("SAVEPOINT optional_fts")
        try:
            execute_script(conn, FTS_SQL)
            search_backend = "fts5"
        except sqlite3.OperationalError as exc:
            if "no such module: fts5" not in str(exc).lower():
                raise
            conn.execute("ROLLBACK TO optional_fts")
            search_backend = "scan"
        conn.execute("RELEASE optional_fts")
        conn.execute("INSERT INTO metadata(key, value) VALUES ('search_backend', ?)", (search_backend,))
        conn.execute("PRAGMA user_version = " + str(SCHEMA))
    return {"database": str(path), "schema_version": SCHEMA, "search_backend": search_backend, "status": "created"}


def upsert(conn, table, columns, record):
    # Table and column names come exclusively from constants in this module.
    placeholders = ", ".join("?" for _ in columns)
    assignments = ", ".join("{0} = excluded.{0}".format(key) for key in columns if key != "id")
    conn.execute("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT(id) DO UPDATE SET {}".format(
        table, ", ".join(columns), placeholders, assignments), [record[key] for key in columns])
    if table in {"entries", "entities"}:
        from . import search_index, source_anchors
        search_index.refresh_record(conn, table, record["id"])
        source_anchors.refresh_record(conn, table, record["id"], record=record)


def project_put(conn, obj):
    fields(obj, PROJECT_FIELDS)
    record = {"id": identifier(obj.get("id")), "name": string(obj.get("name"), "name"),
              "repo_path": string(obj.get("repo_path"), "repo_path", nullable=True),
              "description": string(obj.get("description", ""), "description", empty=True),
              "source": string(obj.get("source"), "source", nullable=True),
              "verified_at": timestamp(obj.get("verified_at"), "verified_at")}
    old = conn.execute("SELECT * FROM projects WHERE 1=1 AND id = ?", (record["id"],)).fetchone()
    status = "created" if old is None else "unchanged" if dict(old) == record else "updated"
    if status != "unchanged":
        upsert(conn, "projects", PROJECT_FIELDS, record)
    return {"id": record["id"], "status": status}



def project_add(conn, path, project_id=None, name=None, description=""):
    """Register an existing folder in this store without copying code or knowledge."""
    try:
        repository = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise MemoryError("Cannot register project directory: " + str(exc)) from exc
    if not repository.is_dir():
        raise MemoryError("Project path must be an existing directory")
    project_id = identifier(project_id if project_id is not None else repository.name)
    def registered_path(value):
        if value is None:
            return None
        try:
            return Path(value).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            # Historical repository locations can become unavailable. They do
            # not establish identity with a newly selected existing directory.
            return None

    existing = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if existing is not None:
        old_path = existing["repo_path"]
        if registered_path(old_path) == repository:
            return {"status": "unchanged", "project": dict(existing)}
        raise MemoryError("Project ID already belongs to another path; choose --id or explicitly update the project")
    for old in conn.execute("SELECT id, repo_path FROM projects WHERE repo_path IS NOT NULL"):
        if registered_path(old["repo_path"]) == repository:
            raise MemoryError("This directory is already registered as project " + old["id"])
    project_put(conn, {"id": project_id, "name": name if name is not None else repository.name,
                       "repo_path": str(repository), "description": description,
                       "source": str(repository), "verified_at": datetime.now(timezone.utc).isoformat()})
    return {"status": "created", "project": dict(require_project(conn, project_id))}


def require_project(conn, project_id):
    row = conn.execute("SELECT * FROM projects WHERE 1=1 AND id = ?", (project_id,)).fetchone()
    if row is None:
        raise MemoryError("Unknown project: " + project_id)
    return dict(row)


def entry_record(conn, entry_id, *, counts_only=False):
    row = conn.execute("SELECT e.*, m.value AS decision_card FROM entries e LEFT JOIN metadata m "
                       "ON e.kind = 'task' AND m.key = ? WHERE e.id = ?",
                       (decision_cards.KEY_PREFIX + entry_id, entry_id)).fetchone()
    if row is None:
        return None
    record = dict(row)
    raw_card = record.pop("decision_card")
    if raw_card is not None:
        # Older writers advance the entry revision without updating this
        # metadata row. Their edit can revoke an earlier recorded decision.
        saved = json.loads(raw_card)
        if saved.get("updated_at") == record["updated_at"]:
            record["decision_card"] = saved["card"]
    for key in ("sources", "tags", "aliases"):
        record[key] = json.loads(record[key])
    measurements.restore(conn, "entry", record, counts_only=counts_only)
    record["project_ids"] = [x[0] for x in conn.execute(
        "SELECT project_id FROM entry_projects WHERE 1=1 AND entry_id = ? ORDER BY project_id", (entry_id,))]
    return record


def _retain_tracker_context(conn, old, record):
    if not old or (old["kind"] == record["kind"] and old["sources"] == record["sources"] and
                   set(old["project_ids"]).issubset(record["project_ids"])):
        return
    if conn.execute("PRAGMA user_version").fetchone()[0] < 4 or graph.is_artifact_draft(conn):
        return
    references = {source["reference"] for source in record["sources"]}
    for item in conn.execute("SELECT project_id, source_ref FROM tracker_items WHERE entry_id = ?", (record["id"],)):
        if old["kind"] != record["kind"] or item["project_id"] not in record["project_ids"]:
            raise MemoryError("A tracker item must retain its entry kind and project " + item["project_id"])
        if item["source_ref"] and item["source_ref"] not in references:
            raise MemoryError("A tracker item must retain its original source: " + item["source_ref"])


def _event_revision(conn, event):
    """Find the immutable source spellings accepted by this delivery."""
    row = conn.execute("""SELECT after_json FROM entry_history WHERE event_id=?
        UNION ALL SELECT after_json FROM entry_history WHERE entry_id=? AND id=(
            SELECT value FROM metadata WHERE key=?) LIMIT 1""",
        (event["event_id"], event["entry_id"], "entry_event_revision:" + event["event_id"])).fetchone()
    if row:
        return json.loads(row[0])
    # Older unchanged deliveries only have a hash. The matching revision still
    # belongs to this entry, even after later edits replaced all its sources.
    for row in conn.execute("SELECT after_json FROM entry_history WHERE entry_id=? ORDER BY id DESC",
                            (event["entry_id"],)):
        saved = json.loads(row[0])
        saved.pop("created_at", None)
        saved.pop("updated_at", None)
        if payload_digest(saved) == event["payload_hash"]:
            return saved
    return None


def entry_put(conn, obj, settings=None, *, checked_project=None):
    allowed = set(ENTRY_FIELDS) - {"created_at", "updated_at"} | {"project_ids", "event_id", "expected_updated_at", "decision_card"}
    fields(obj, allowed)
    record = {"id": identifier(obj.get("id")), "kind": enum(obj.get("kind"), "kind", KINDS),
              "title": string(obj.get("title"), "title"), "summary": string(obj.get("summary"), "summary"),
              "jira_key": string(obj.get("jira_key"), "jira_key", nullable=True),
              "work_state": enum(obj.get("work_state"), "work_state", STATES, nullable=True),
              "knowledge_state": enum(obj.get("knowledge_state", "hypothesis"), "knowledge_state", KNOWLEDGE),
              "sources": sources(obj.get("sources", [])),
              "tags": string_list(obj.get("tags", []), "tags"),
              "aliases": string_list(obj.get("aliases", []), "aliases"),
              "verified_at": timestamp(obj.get("verified_at"), "verified_at")}
    if obj.get("decision_card") is not None:
        if record["kind"] != "task":
            raise MemoryError("Only a task entry can have a decision_card")
        record["decision_card"] = decision_cards.validate(obj["decision_card"], sys.modules[__name__])
    projects = obj.get("project_ids", [])
    if not isinstance(projects, list) or len(projects) > 100:
        raise MemoryError("project_ids must be an array of at most 100 IDs")
    record["project_ids"] = sorted(set(identifier(x, "project_ids") for x in projects))
    if record["knowledge_state"] == "confirmed" and record["kind"] in {"fact", "decision"} and not record["sources"]:
        raise MemoryError("Confirmed facts and decisions require at least one source")
    event_id = identifier(obj["event_id"], "event_id") if "event_id" in obj else None
    expected_updated_at = timestamp(obj.get("expected_updated_at"), "expected_updated_at")
    from .artifacts import artifact_source, validate_sources

    if event_id:
        event = conn.execute("SELECT * FROM entry_events WHERE 1=1 AND event_id = ?", (event_id,)).fetchone()
        if event:
            # Older events can contain opaque ra: references. Replay their original payload as it was written.
            digest = payload_digest(record)
            if event["entry_id"] == record["id"] and event["payload_hash"] != digest:
                if any(artifact_source(source) for source in record["sources"]):
                    validate_sources(conn, record["sources"], _event_revision(conn, event), settings,
                                     checked_project=checked_project, replaying=True)
                    digest = payload_digest(record)
            if event["entry_id"] != record["id"] or event["payload_hash"] != digest:
                raise MemoryError("event_id already used with a different payload: " + event_id)
            return {"id": record["id"], "status": "replayed"}
    for project_id in record["project_ids"]:
        require_project(conn, project_id)
    old = entry_record(conn, record["id"])
    validate_sources(conn, record["sources"], old, settings, checked_project=checked_project)
    if event_id:
        digest = payload_digest(record)
    comparable = {k: v for k, v in old.items() if k not in {"created_at", "updated_at"}} if old else None
    status = "created" if old is None else "unchanged" if comparable == record else "updated"
    if status != "unchanged" and "expected_updated_at" in obj:
        actual_updated_at = old["updated_at"] if old else None
        if expected_updated_at != actual_updated_at:
            raise MemoryError("Entry update conflict for {}: expected_updated_at does not match the current record; read it again before updating".format(record["id"]))
    if status != "unchanged":
        from . import checkpoints
        checkpoints.retain_task(conn, old, record)
        _retain_tracker_context(conn, old, record)
        changed_at = next_updated_at(old["updated_at"] if old else None)
        record["created_at"] = old["created_at"] if old else changed_at
        record["updated_at"] = changed_at
        stored = dict(record)
        stored["sources"] = dumps(measurements.headers(record["sources"]))
        for key in ("tags", "aliases"):
            stored[key] = dumps(record[key])
        upsert(conn, "entries", ENTRY_FIELDS, stored)
        if "decision_card" in record:
            conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                         (decision_cards.KEY_PREFIX + record["id"],
                          dumps({"updated_at": changed_at, "card": record["decision_card"]})))
        elif old:
            conn.execute("DELETE FROM metadata WHERE key = ?", (decision_cards.KEY_PREFIX + record["id"],))
        conn.execute("DELETE FROM entry_projects WHERE 1=1 AND entry_id = ?", (record["id"],))
        conn.executemany("INSERT INTO entry_projects(entry_id, project_id) VALUES (?, ?)",
                         [(record["id"], x) for x in record["project_ids"]])
        history = conn.execute("INSERT INTO entry_history(entry_id, changed_at, before_json, after_json, event_id) VALUES (?, ?, ?, ?, ?)",
                               (record["id"], changed_at, dumps(old) if old else None, dumps(record), event_id))
        measurements.store(conn, "entry", record, history.lastrowid)
    elif old:
        measurements.separate_inline(conn, "entry", old, dumps)
    if event_id:
        conn.execute("INSERT INTO entry_events(event_id, entry_id, payload_hash) VALUES (?, ?, ?)",
                     (event_id, record["id"], digest))
        if status == "unchanged" and any(artifact_source(source) for source in record["sources"]):
            conn.execute("""INSERT OR REPLACE INTO metadata(key,value) SELECT ?,id FROM entry_history
                WHERE entry_id=? ORDER BY id DESC LIMIT 1""", ("entry_event_revision:" + event_id, record["id"]))
    return {"id": record["id"], "status": status}


def relation_put(conn, obj):
    fields(obj, RELATION_FIELDS)
    record = {"id": identifier(obj.get("id")),
              "from_project": identifier(obj.get("from_project"), "from_project"),
              "to_project": identifier(obj.get("to_project"), "to_project"),
              "kind": string(obj.get("kind"), "kind"),
              "description": string(obj.get("description", ""), "description", empty=True),
              "source": string(obj.get("source"), "source", nullable=True),
              "knowledge_state": enum(obj.get("knowledge_state", "hypothesis"), "knowledge_state", KNOWLEDGE),
              "verified_at": timestamp(obj.get("verified_at"), "verified_at")}
    if record["knowledge_state"] == "confirmed" and not record["source"]:
        raise MemoryError("Confirmed relations require a source")
    if record["from_project"] == record["to_project"]:
        raise MemoryError("A relation must connect two different projects")
    require_project(conn, record["from_project"])
    require_project(conn, record["to_project"])
    old = conn.execute("SELECT * FROM relations WHERE 1=1 AND id = ?", (record["id"],)).fetchone()
    status = "created" if old is None else "unchanged" if dict(old) == record else "updated"
    if status != "unchanged":
        upsert(conn, "relations", RELATION_FIELDS, record)
    return {"id": record["id"], "status": status}


def entry_get(conn, entry_id, history=False, *, counts_only=False):
    record = entry_record(conn, entry_id, counts_only=counts_only)
    if record is None:
        raise MemoryError("Unknown entry: " + entry_id)
    if not history:
        return record
    record["history"] = []
    for row in conn.execute("SELECT * FROM entry_history WHERE 1=1 AND entry_id = ? ORDER BY id", (entry_id,)):
        item = dict(row)
        before_json = item.pop("before_json")
        item["before"] = json.loads(before_json) if before_json else None
        item["after"] = json.loads(item.pop("after_json"))
        record["history"].append(item)
    return record


def search(conn, args, search_backend):
    query = string(args.query, "query")
    if len(query) > 2000:
        raise MemoryError("Search query must be at most 2000 characters")
    tokens = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
    if len(tokens) > 64:
        raise MemoryError("Search query must contain at most 64 words")
    if args.project:
        require_project(conn, args.project)
    from . import query_filters
    selection_filter = query_filters.parse(getattr(args, "where", None), sys.modules[__name__])
    if selection_filter:
        selection_filter.prepare(conn)
    if not tokens:
        return {"entries": [], "search_backend": search_backend, "limit": args.limit}
    parameters = []
    where = " WHERE 1=1"
    if not args.include_superseded:
        where += " AND e.knowledge_state <> 'superseded'"
    if args.project:
        where += " AND EXISTS (SELECT 1 FROM entry_projects ep WHERE 1=1 AND ep.entry_id = e.id AND ep.project_id = ?)"
        parameters.append(args.project)
    if selection_filter:
        clause, values = selection_filter.sql("entry")
        where += " AND (" + clause + ")"
        parameters.extend(values)
    if search_backend == "fts5":
        sql = "SELECT e.id FROM entries e JOIN entries_fts ON entries_fts.rowid = e.rowid" + where
        sql += " AND entries_fts MATCH ? ORDER BY bm25(entries_fts), e.updated_at DESC, e.id LIMIT ?"
        parameters.append(" OR ".join('"' + word.replace('"', '""') + '"*' for word in tokens))
    else:
        # Python casefold also handles Cyrillic, unlike SQLite's default LOWER/LIKE.
        conn.create_function("casefold", 1, lambda value: str(value or "").casefold())
        sql = "SELECT e.id FROM entries e" + where
        conditions = []
        for token in tokens:
            conditions.append("instr(casefold(e.id || ' ' || e.title || ' ' || e.summary || ' ' || coalesce(e.jira_key, '') || ' ' || e.tags || ' ' || e.aliases), ?) > 0")
            parameters.append(token.casefold())
        sql += " AND (" + " OR ".join(conditions) + ")"
        sql += " ORDER BY e.updated_at DESC, e.id LIMIT ?"
    parameters.append(args.limit)
    ids = [row[0] for row in conn.execute(sql, parameters)]
    return {"entries": [entry_record(conn, entry_id) for entry_id in ids], "search_backend": search_backend,
            "match_mode": "any_word_prefix" if search_backend == "fts5" else "any_word_substring", "limit": args.limit}


def context(conn, args):
    project = require_project(conn, args.project)
    relation_sql = "SELECT * FROM relations WHERE 1=1 AND (from_project = ? OR to_project = ?)"
    if not args.include_superseded:
        relation_sql += " AND knowledge_state <> 'superseded'"
    relations = [dict(row) for row in conn.execute(relation_sql + " ORDER BY id", (args.project, args.project))]
    neighbors = sorted({r["to_project"] if r["from_project"] == args.project else r["from_project"] for r in relations})
    ids = [args.project] + neighbors
    sql = "SELECT e.id FROM entries e WHERE 1=1"
    if not args.include_superseded:
        sql += " AND e.knowledge_state <> 'superseded'"
    sql += " AND EXISTS (SELECT 1 FROM entry_projects ep WHERE 1=1 AND ep.entry_id = e.id AND ep.project_id IN ({}))".format(
        ", ".join("?" for _ in ids))
    sql += " ORDER BY EXISTS (SELECT 1 FROM entry_projects ep WHERE 1=1 AND ep.entry_id = e.id AND ep.project_id = ?) DESC, e.updated_at DESC, e.id LIMIT ?"
    rows = conn.execute(sql, ids + [args.project, args.limit]).fetchall()
    return {"project": project, "relations": relations, "related_projects": [require_project(conn, x) for x in neighbors],
            "entries": [entry_record(conn, row[0]) for row in rows], "limit": args.limit,
            "selection": "Entries linked to the project first, then direct neighbors; newest updated first within each group."}


_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


@contextmanager
def _directory_fd(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _ensure_backup_directory(folder):
    if not folder.is_dir():
        _ensure_backup_directory(folder.parent)
        with _directory_fd(folder.parent) as parent:
            folder.mkdir(exist_ok=True)
            os.fsync(parent)


def _backup_destination(database, output, label):
    if output:
        requested = Path(output).expanduser()
        return requested.parent.resolve() / requested.name
    folder = database.parent / "backups"
    # A concurrent first backup may just have created this directory.
    with _directory_fd(folder.parent) as parent:
        folder.mkdir(exist_ok=True)
        os.fsync(parent)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    suffix = ("-" + label if label else "") + "-" + stamp + ".sqlite3"
    stem = database.stem
    limit = os.pathconf(folder, "PC_NAME_MAX")
    if limit > 0 and len(os.fsencode(stem + suffix + "-journal")) > limit:
        stem = "memory"
    return folder / (stem + suffix)


def _check_backup_destination(destination, database):
    if os.path.lexists(destination):
        raise MemoryError("Backup destination already exists: " + str(destination))
    for suffix in _SQLITE_SIDECARS:
        if destination.name.lower().endswith(suffix) and len(destination.name) > len(suffix):
            # Ask the filesystem whether the base names identify the same database.
            base = destination.parent / destination.name[:-len(suffix)]
            if base.is_file() and base.samefile(database):
                raise MemoryError("Backup destination must differ from the active database and sidecar files")
        sidecar = Path(str(destination) + suffix)
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                raise MemoryError("Backup path is too long for SQLite recovery files: " + str(destination)) from exc
            raise
        raise MemoryError("Backup destination has a leftover " + sidecar.name +
                          " file of another database beside it; move it aside first")


def _publish_backup(snapshot, destination):
    try:
        os.link(snapshot, destination)
        return
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.ENOSYS):
            raise
        # Some removable volumes support exclusive rename but cannot make hard links.
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            result = libc.renamex_np(os.fsencode(snapshot), os.fsencode(destination), 4)  # RENAME_EXCL
        elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            # AT_FDCWD resolves relative paths against cwd; 1 is RENAME_NOREPLACE.
            result = libc.renameat2(-100, os.fsencode(snapshot), -100, os.fsencode(destination), 1)
        else:
            raise
        if result != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(destination)) from exc


def backup(conn, database, output, label=None):
    """Publish a verified, standalone SQLite snapshot without replacing an existing file."""
    import tempfile
    from . import artifact_workspace

    destination = _backup_destination(database, output, label)
    _check_backup_destination(destination, database)
    _ensure_backup_directory(destination.parent)
    with artifact_workspace.flat_backup_destination(
        destination, lock=lambda target: _exclusive_workspace_lock(target, create=True)
    ) as (destination, registration), \
            _directory_fd(destination.parent) as directory, \
            tempfile.TemporaryDirectory(dir=destination.parent, prefix=".richi-backup-") as staging:
        # SQLite may create sidecars. Keep all of them private until the snapshot is closed.
        snapshot = Path(staging) / "snapshot.sqlite3"
        snapshot.touch(mode=0o600)
        with closing(sqlite3.connect(str(snapshot))) as target:
            conn.backup(target)
            if registration:
                artifact_workspace.renew_recovered_generation(target, registration)
            busy, _, _ = target.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise MemoryError("Backup checkpoint failed")
        with closing(sqlite3.connect(snapshot.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as standalone:
            if standalone.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise MemoryError("Backup integrity check failed")
        with snapshot.open("rb") as stream:
            os.fsync(stream.fileno())
        _check_backup_destination(destination, database)
        _publish_backup(snapshot, destination)
        try:
            os.fsync(directory)
        except OSError as exc:
            raise MemoryError("Verified backup published at " + str(destination) +
                              "; could not sync its directory: " + str(exc)) from exc
    return {"backup": str(destination), "status": "created"}


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        kwargs["allow_abbrev"] = False
        super().__init__(*args, **kwargs)
        # Python 3.14 colors help in a terminal; a page reads the same everywhere.
        self.color = False

    def error(self, message):
        raise MemoryError(message)


class CommandParser(Parser):
    """Parsers of the richi command tree: corrections, usage errors that name
    a help page, and help pages composed only when one is printed.

    Help presentation is never loaded for a valid command: errors and help
    import it on demand. A line that fails is read again, keeping the
    separate value of a global option written after the command with it
    (help_format.known_args), so that its error names them together.
    """
    root = None  # the tree's root parser; cli_parser.build_parser sets it per tree
    rereading = False  # set on the class of a tree's root while parse_args reads a line again

    def add_argument(self, *args, **kwargs):
        action = super().add_argument(*args, **kwargs)
        # Errors name positionals as help pages do: QUERY, not query.
        if not action.option_strings and action.metavar is None and action.choices is None:
            action.metavar = action.dest.upper()
        return action

    def add_subparsers(self, **kwargs):
        kwargs.setdefault("metavar", "COMMAND")
        return super().add_subparsers(**kwargs)

    def parse_args(self, args=None, namespace=None):
        args = list(sys.argv[1:] if args is None else args)
        tree = type(type(self).root or self)  # one class per tree (cli_parser.build_parser)
        try:
            return self._read(args, namespace)
        except UsageError:
            from .cli_help import style
            if style is None or tree.rereading:
                raise
        # Read the failed line again, keeping the separate value of a global
        # option written after the command with it (parse_known_args), so
        # the error names them together. For the runtime's own commands,
        # doing so only after a failure equals doing so always: such an
        # option is a leftover, so the line fails either way, unless it
        # reaches a help page, which the plain reading prints or, when that
        # reading fails first, the re-read does.
        tree.rereading = True
        try:
            return self._read(args, namespace)
        finally:
            tree.rereading = False

    def _read(self, args, namespace):
        """parse_args without reading a failed line again."""
        namespace, extras = self.parse_known_args(args, namespace)
        if not extras:
            return namespace
        root = type(self).root or self
        # Unknown options before the command are mistyped global options.
        leading = _leading(self, args) if self is root else []
        from .cli_parser import LAUNCHER_COMMANDS
        if not leading and getattr(namespace, "command", None) in LAUNCHER_COMMANDS:
            # Arguments of a launcher command are the launcher's to parse;
            # run() refuses the command whatever they are.
            namespace.arguments = list(namespace.arguments or ()) + extras
            return namespace
        from .cli_help import style
        if style is None:
            raise usage("unrecognized arguments: " + " ".join(leading or extras), _help_target(self.prog))
        if leading:
            self.error(style.unrecognized(self, leading))
        # Report leftovers on the command they were given to, so the error
        # names its page and suggests one of its options.
        parser = style.selected(self, namespace)
        parser.error(_unrecognized(parser, extras, getattr(namespace, "apply", False)))

    def parse_known_args(self, args=None, namespace=None):
        # The root defines the global options; while a line is read again,
        # a command keeps the separate values of those written after it.
        root = type(self).root
        if root in (None, self) or not type(root).rereading:
            return super().parse_known_args(args, namespace)
        from .cli_help import style
        return style.known_args(self, args, namespace, super().parse_known_args, _global_options(root), _unrecognized)

    def _check_value(self, action, value):
        if action.choices is not None and value not in action.choices:
            from .cli_help import style
            error = style.choice_error(self, action, value) if style is not None else None
            if error is not None:
                raise error
        super()._check_value(action, value)

    def format_help(self):
        from . import cli_help
        cli_help.decorate(type(self).root or self)
        if cli_help.style is not None:
            cli_help.style.finish(self)
        return super().format_help()

    def error(self, message):
        from .cli_help import style
        if style is None:
            raise usage(message, _help_target(self.prog))
        raise UsageError(*style.usage_message(self, message))


def _option(options, word):
    """(action, whether WORD carries its value) of an option word in a
    parser's OPTIONS: --name, --name=VALUE, -n or -nVALUE; (None, False)
    for any other word."""
    name = word.split("=", 1)[0]
    if name not in options and not word.startswith("--"):
        name = word[:2]  # -nVALUE
    return options.get(name), name in options and name != word


def _leading(parser, argv):
    """Unknown options of ARGV before its command word."""
    unknown = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--" or token == "-" or not token.startswith("-"):
            break
        action, attached = _option(parser._option_string_actions, token)
        if action is None:
            unknown.append(token)
        index += 2 if action is not None and action.nargs != 0 and not attached else 1
    return unknown


def _global_options(root):
    """{option string: whether it takes a value} of the global options,
    which the tree's ROOT defines."""
    return {name: action.nargs != 0 for action in root._actions for name in action.option_strings}


def _unrecognized(parser, extras, apply=False):
    """The error for EXTRAS, which PARSER does not take, with a correction
    for the first unknown option; a global option is suggested only where
    the command accepts it (apply: whether --apply is given)."""
    from .cli_help import style
    root = type(parser).root or parser
    path = parser.prog.split()[1:]
    options = _global_options(root)
    rules = global_option_rules(path, apply=apply)
    return style.unrecognized(parser, extras, options, [option for option in options if option not in rules],
                              style.subcommands(root).choices[path[0]] if path else None)


limit = bounded(1, 200, "limit")


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("value must be positive")
    return number


scan_depth = bounded(0, 20, "max-depth")


class _FullParserRequired(Exception):
    """Help and diagnostics need the complete command tree."""


class _ReadParser(CommandParser):
    def print_help(self, file=None):
        raise _FullParserRequired

    def error(self, message):
        raise _FullParserRequired


def parser(*, checkpoint_only=False, recall_only=False, only=None):
    from .cli_parser import build_parser
    if recall_only:
        only = "recall"
    return build_parser(_ReadParser if only else CommandParser, limit=limit, positive_int=positive_int,
                        scan_depth=scan_depth, bounded=bounded, checkpoint_only=checkpoint_only, only=only)


_READ_ACTIONS = {"entry": ("get", "read"), "project": ("check",), "rules": ("show",)}


def _read_hint(argv):
    # A fresh interpreter gets no launcher hint. A matching option value can
    # suggest the wrong tree, so always check the parsed command below.
    for index, word in enumerate(argv):
        if word == "recall":
            return word
        if index + 1 < len(argv) and argv[index + 1] in _READ_ACTIONS.get(word, ()):
            return word
    return None


def _parse_cli(argv, selected_command):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--version"]:
        # Use the ordinary version action, including its map handoff probe.
        cli = parser(only="--version")
        return cli, cli.parse_args(argv)
    command = _read_hint(argv) if selected_command is None else selected_command
    if command == "recall" or command in _READ_ACTIONS:
        cli = parser(only=command)
        try:
            args, extras = cli.parse_known_args(argv)
        except _FullParserRequired:
            pass
        else:
            if (args.command == command and not extras
                    and (command == "recall" or args.action in _READ_ACTIONS[command])):
                return cli, args
    cli = parser(checkpoint_only=_bridge_invocation(argv))
    return cli, cli.parse_args(argv)


def global_option_rules(path, apply=False):
    """{global option: why the command PATH rejects it}; apply is whether
    --apply is given. Argument errors and the documentation validator use the
    same rules."""
    command, action = (list(path) + [None, None])[:2]
    rules = {}
    if command == "map":
        rules["--compact-json"] = "--compact-json is for JSON commands, not map."
        rules["--project-path"] = ("--project-path is not supported by map; use project check before opening "
                                   "the workspace map.")
    elif command == "mcp":
        store_msg = "The MCP server opens no store; each tool call selects its chat's workspace."
        rules["--config"] = store_msg
        rules["--db"] = store_msg
        rules["--workspace"] = store_msg
        rules["-w"] = store_msg
        rules["--chat"] = "--chat belongs to a tool call, not to the server; pass chat with the call."
        rules["--compact-json"] = "--compact-json is for JSON commands, not mcp."
        rules["--project-path"] = ("--project-path belongs to a tool call, not to the server; "
                                   "pass project_path with the call.")
    elif command in {"init", "migrate", "backup"} or (command == "project" and action in {"add", "scan"}):
        rules["--project-path"] = ("--project-path is for existing project operations; omit it for "
                                   "initialization, registration or a workspace backup.")
    elif command == "project" and action == "upsert":
        rules["--project-path"] = "Use project upsert without --project-path for deliberate registration changes."
    elif command == "storage" and action == "optimize" and apply:
        rules["--project-path"] = "Storage optimization affects the whole workspace; omit --project-path."
    elif command == "sanitizer":
        rules["--project-path"] = "The sanitizer monitors the whole workspace; omit --project-path."
    elif command == "rules" and action == "clear-log":
        rules["--project-path"] = "Rule history belongs to the whole workspace; omit --project-path to clear it."
    elif command == "skill-sources":
        rules["--project-path"] = "Agents are described for this computer, not for a project; omit --project-path."
    elif command == "notifications":
        rules["--project-path"] = "Notifications belong to the entire workspace; omit --project-path."
    elif command == "semantic-index":
        rules["--project-path"] = "The semantic index covers the whole workspace; omit --project-path."
    elif command == "scenario" and action == "category":
        rules["--project-path"] = "Scenario categories belong to the whole workspace; omit --project-path."
    return rules


def check_global_options(args):
    """Reject global options that the parsed command does not accept."""
    # map's positional action is a mode, not a subcommand.
    action = getattr(args, "action", None) if args.command != "map" else None
    path = [args.command] + ([action] if action else [])
    has_workspace = getattr(args, "workspace", None) is not None
    given = {
        "--compact-json": bool(getattr(args, "compact_json", False)),
        "--project-path": getattr(args, "project_path", None) is not None,
        "--config": getattr(args, "config", None) is not None,
        "--db": getattr(args, "db", None) is not None,
        "--workspace": has_workspace,
        "-w": has_workspace,
        "--chat": getattr(args, "chat", None) is not None,
    }
    for option, message in global_option_rules(path, apply=getattr(args, "apply", False)).items():
        if given[option]:
            raise usage(message, "richi help " + " ".join(path))


@contextmanager
def database_guard(path):
    """Yield the SQLite path whose operation lock and WAL belong to this reader."""
    from types import SimpleNamespace
    from .artifact_workspace import canonical_database, check_pending, operation_lock

    settings = SimpleNamespace(database=canonical_database(Path(path).resolve()))
    with operation_lock(settings):
        check_pending(settings)
        yield settings.database


def run(args, cli=None):
    """Run a parsed knowledge command; cli is the parser tree that parsed it."""
    if args.command == "capabilities":
        from . import capabilities
        return capabilities.run(args, sys.modules[__name__], cli)
    from .cli_parser import LAUNCHER_COMMANDS
    if args.command in LAUNCHER_COMMANDS:
        raise MemoryError("Use the installed richi " + args.command + " command")
    check_global_options(args)
    if args.command == "mcp":
        raise MemoryError("Use the installed richi mcp command")
    if args.command == "sanitizer" and args.action == "configure":
        if all(value is None for value in (args.enabled, args.interval_hours, args.min_free_bytes,
                                           args.leftover_bytes, args.growth_bytes)):
            raise usage("Choose --enable, --disable, --interval-hours, --min-free-gb, --leftover-gb or --growth-gb",
                        "richi help sanitizer configure")
    if args.command == "skill-sources":
        # Agent settings are the user's, shared by every workspace: no store is opened.
        from . import agent_commands
        return agent_commands.run(args, sys.modules[__name__])
    if (
        args.command == "scenario"
        and args.action == "hook"
        and args.db is None
        and getattr(args, "config", None) is None
        and getattr(args, "workspace", None) is None
    ):
        from richi_launcher.chats import current_chat
        chat_state = current_chat(os.environ.get("RICHI_CHAT_ID"))
        if chat_state["detected"] and not chat_state["bound"]:
            from . import scenario_commands
            return scenario_commands.run(None, args, sys.modules[__name__], None)
    from richi_launcher.config import resolve_settings
    settings = resolve_settings(db=args.db, config_file=getattr(args, "config", None),
                                workspace=getattr(args, "workspace", None))
    if args.command == "notifications":
        from . import notifications
        api = sys.modules[__name__]
        if args.action == "read":
            return notifications.mark_read(settings, args.id, all_active=args.all_active, api=api)
        if args.check_punisher:
            from . import punisher
            with database_guard(settings.database) as database:
                with closing(connect_workspace(database, readonly=True)) as conn, transaction(conn, write=False):
                    report = punisher.workspace_map_report(conn, api, database=database)
                return notifications.list_notifications(settings, punisher_report=report, api=api)
        return notifications.list_notifications(settings, api=api)
    if (
        args.command == "scenario"
        and args.action == "hook"
        and getattr(args, "project", None) is None
        and not settings.database.exists()
    ):
        from . import scenario_commands
        return scenario_commands.run(None, args, sys.modules[__name__], settings.database, workspace=settings.workspace)
    from . import artifact_workspace

    if args.command == "artifact":
        return _run_artifact(settings, args)
    settings = artifact_workspace.canonical_settings(settings)
    provisioning = args.command in {"init", "migrate"}
    lock_ctx = (
        _exclusive_workspace_lock(settings, create=True)
        if provisioning
        else artifact_workspace.operation_lock(settings)
    )
    with lock_ctx as held_guards:
        artifact_workspace.check_pending(settings)
        if (args.command == "checkpoint" and args.action == "hook"
                and args.skip is None and args.covered is None):
            # A callback has a short host deadline. Keep the same workspace,
            # read transaction and project check, without loading write handlers.
            from .checkpoint_data import hooks
            event = hooks.read_event(args)
            with closing(connect_workspace(settings.database, readonly=True)) as conn, transaction(conn, write=False):
                backend(conn)
                project = projects.ensure_project_context(conn, args.project_path)["id"] if args.project_path else None
                return hooks.run(conn, project, args, event, settings.workspace, open_journal=None, skip_reason=None)
        return _run_store(args, cli, settings, held_guards)


@contextmanager
def _exclusive_workspace_lock(settings, *, create):
    """Acquire an exclusive workspace guard, pausing this workspace's background map when needed."""
    from contextlib import ExitStack
    from . import artifact_workspace

    with ExitStack() as stack:
        try:
            held = stack.enter_context(
                artifact_workspace.operation_lock(settings, exclusive=True, create=create, wait=0.15)
            )
        except artifact_workspace.ArtifactError as exc:
            if exc.code != "busy":
                raise
            from . import launch_map

            paused = stack.enter_context(launch_map.pause_for_exclusive(settings))
            held = stack.enter_context(
                artifact_workspace.operation_lock(
                    settings, exclusive=True, create=create, wait=1.0 if paused else 0.0
                )
            )
        yield held


def historical_card_filter(expression, project_id, ancestry):
    """Select historical evidence using the pinned Git ancestry for false-positive facts."""
    from . import query_filters, scenario_findings
    return query_filters.HistoricalCardFilter(expression, sys.modules[__name__], project_id, ancestry,
                                              scenario_findings.FP_TAG, scenario_findings.fp_created_revision)


def recall_cards(conn, args):
    from . import recall
    return recall.recall(conn, args, sys.modules[__name__])


def match_project_checkout(conn, project_path, *, expected_id=None):
    from . import projects
    matched = projects.ensure_project_match(conn, project_path, expected_id=expected_id)
    return matched["project"]["id"], projects.checkout_root(matched, project_path)


def brief_cards(conn, args, database):
    from . import task_brief
    return task_brief.brief(conn, args, sys.modules[__name__], database)


def git_impact_cards(conn, args, database, *, states=None):
    from . import git_impact
    return git_impact.impact(conn, args, sys.modules[__name__], database, bounded=False, states=states)


def semantic_settings(conn):
    from . import semantic_index
    return semantic_index.settings(conn)


def embed_semantic_queries(current, queries):
    from . import semantic_index
    cache = {}
    unique_q = [q for q in dict.fromkeys(queries) if isinstance(q, str) and q.strip()]
    if not current or not unique_q:
        return cache
    try:
        endpoint = semantic_index.check_endpoint(current["endpoint"], sys.modules[__name__])
        vecs = semantic_index.embed(
            endpoint, current["model"],
            [semantic_index.TEMPLATES[current["template"]][0].format(query=q) for q in unique_q],
            semantic_index.QUERY_TIMEOUT,
        )
        for q, v in zip(unique_q, vecs):
            cache[(current["endpoint"], current["model"], current["template"], q)] = ("ok", v)
    except (semantic_index.Unavailable, MemoryError, ValueError) as exc:
        for q in unique_q:
            cache[(current["endpoint"], current["model"], current["template"], q)] = ("error", str(exc))
    return cache


def _run_artifact(settings, args):
    from . import artifact_commands, artifact_workspace as workspace

    restoring = args.action == "restore"
    try:
        settings = workspace.canonical_settings(settings)
        if restoring:
            workspace.registration(settings)
        lock_ctx = (
            _exclusive_workspace_lock(settings, create=True)
            if restoring
            else workspace.operation_lock(settings)
        )
        with lock_ctx:
            return artifact_commands.run(settings, args, sys.modules[__name__])
    except workspace.ArtifactError as exc:
        if args.action == "verify" and exc.code in {"busy", "io_error"}:
            exc.details["complete"] = False
        raise
    except (OSError, sqlite3.Error) as exc:
        code = "busy" if _store_busy(exc) else "io_error"
        details = {"complete": False} if args.action == "verify" else {}
        raise workspace.ArtifactError(code, str(exc), **details) from exc


def _run_store(args, cli, settings, held_guards):
    from . import artifact_workspace, freshness
    database = settings.database
    new_file = not database.exists()
    if args.command == "init" and new_file:
        _, registered = artifact_workspace.entry(settings, artifact_workspace.registry())
        if registered:
            raise artifact_workspace.ArtifactError(
                "restore_conflict", "The registered database is missing; restore its artifact bundle"
            )
    source_attach = args.command == "sources" and getattr(args, "action", None) == "attach"
    adding_project = args.command == "project" and args.action == "add"
    scanning = args.command == "project" and args.action == "scan"
    applying_scan = scanning and args.apply
    storage_apply = (args.command == "storage" and args.action == "optimize"
                     and args.apply)
    building_index = args.command == "search-index" and args.action == "build"
    semantic_write = args.command == "semantic-index" and (args.action in {"build", "drop"} or
                                                            (args.action == "questions" and args.json is not None))
    writing_rules = writing_scenarios = False
    if args.command == "rules":
        from . import rules
        writing_rules = rules.writes(args)
    elif args.command == "scenario":
        from . import scenario_commands
        writing_scenarios = scenario_commands.writes(args)
    writing_freshness = freshness.writes(args)
    writing_tracker = args.command == "tracker" and args.action not in {"list", "history"}
    writing_checkpoint = args.command == "checkpoint" and args.action == "confirm"
    project_path = getattr(args, "project_path", None)
    writing = args.command in {"init", "migrate"} or getattr(args, "action", None) in {"put", "upsert"} or source_attach or adding_project or applying_scan or storage_apply or building_index or writing_rules or writing_freshness or semantic_write or writing_scenarios or writing_checkpoint
    # Provisioning performs its own registration check and recovers interrupted legacy migrations.
    open_store = connect if args.command in {"init", "migrate"} else connect_workspace
    conn = open_store(database, create=args.command == "init", readonly=not (writing or writing_tracker))
    try:
        if args.command == "init":
            if new_file:
                os.chmod(database, 0o600)
            with artifact_workspace.initialization_lock(settings, held_guards):
                return artifact_workspace.provision(settings, conn, "init", sys.modules[__name__])
        if args.command == "check":
            conn.execute("PRAGMA trusted_schema = OFF")
        search_backend = backend(conn)
        if args.command == "migrate":
            return artifact_workspace.provision(settings, conn, "migrate", sys.modules[__name__])
        if args.command == "backup":
            return backup(conn, database, args.output)
        finish_experiment = args.command == "tracker" and getattr(args, "experiment", None) is not None
        cleanup_report = task_files = review_error = None
        if args.command == "sanitizer":
            from . import sanitizer
            if args.action == "status":
                from . import sanitizer_tasks
                return dict(sanitizer.status(settings), task_files=sanitizer_tasks.recent(conn))
            if args.action == "check":
                from . import notifications
                return sanitizer.check(settings, notify=args.notify, discover=args.discover, record=notifications.record_sanitizer)
            return sanitizer.configure(settings, enabled=args.enabled, interval_hours=args.interval_hours,
                                       min_free_bytes=args.min_free_bytes, leftover_bytes=args.leftover_bytes,
                                       growth_bytes=args.growth_bytes)
        if args.command in {"cleanup", "storage"} or finish_experiment:
            checked_project = None
            if project_path is not None:
                from .projects import ensure_project_context
                with transaction(conn, write=False):
                    project = ensure_project_context(conn, project_path, expected_id=getattr(args, "project", None))
                    checked_project = project["id"]
            if args.command == "storage":
                from . import storage
                args.storage_workspace = settings.workspace
                if getattr(args, "files", False) and graph.has_artifacts(conn):
                    registration = artifact_workspace.registration(settings, conn)
                    args.artifact_root = artifact_workspace.store_root(registration)
                return storage.run(conn, args, sys.modules[__name__], database)
            from . import cleanup
            if args.command == "cleanup":
                return cleanup.run(settings, args, checked_project=checked_project)
            # Finish only after the inventory succeeds, without holding the board's write lock during the scan.
            from . import sanitizer_tasks
            cleanup_report, task_files, review_error = sanitizer_tasks.finish_review(
                settings, args.experiment, checked_project or args.project)
        if args.command == "semantic-index":
            # Manages its own transactions: embeddings are computed without holding a write lock.
            from . import semantic_index
            return semantic_index.run(conn, args, sys.modules[__name__])
        if args.command == "freshness":
            # Manages its own short read/write transactions so Git subprocesses never hold SQLite locks.
            from . import freshness_ops
            return freshness_ops.run_cli(conn, args, sys.modules[__name__], database, settings,
                                         project_path=project_path)
        writing = getattr(args, "action", None) in {"put", "upsert"}
        items = payload(args.json) if writing else None
        if args.command == "checkpoint" and args.action == "hook":
            from .checkpoint_data import hooks
            items = hooks.read_event(args)
        # Like a payload, a rule or scenario change is read before the store is locked: it may wait for stdin.
        rule_request = rules.read_request(args, sys.modules[__name__]) if writing_rules else None
        scenario_request = scenario_commands.read_request(args, sys.modules[__name__]) if args.command == "scenario" else None
        scenario_preflight = (
            scenario_commands.preflight(conn, args, sys.modules[__name__],
                                        request=scenario_request, project_path=project_path,
                                        database=database)
            if args.command == "scenario" else None
        )
        checked_project = checked_root = unmatched_path = None
        infer_rule_scope = args.command == "rules" and args.action in {"show", "check"} and args.project is None
        infer_hook_scope = args.command == "scenario" and args.action == "hook" and args.project is None
        scenario_post_export = None
        scenario_post_reject = None
        checkpoint_post_report = None
        checkpoint_post_resume = None
        with transaction(conn, write=writing or writing_checkpoint or source_attach or adding_project or applying_scan
                         or building_index or writing_rules or writing_freshness or writing_tracker or writing_scenarios):
            if project_path is not None:
                from .projects import checkout_root, ensure_project_match
                try:
                    matched = ensure_project_match(conn, project_path, expected_id=getattr(args, "project", None))
                    project = matched["project"]
                    checked_root = checkout_root(matched, project_path)
                except MemoryError as exc:
                    # The user's global rules bind an agent in any repository, so loading
                    # them does not depend on this one being registered.
                    # A preflight may pass only if we know which rules apply. In
                    # particular, an ambiguous or unreadable path may have project rules.
                    # Scenario lifecycle hooks degrade cleanly to chat/workspace scope
                    # when --project is not explicitly forced.
                    if not (infer_rule_scope or infer_hook_scope) or (infer_rule_scope and args.action == "check" and exc.code != "project_unregistered"):
                        raise
                    project, unmatched_path = None, str(exc)
                checked_project = project["id"] if project else None
                if writing and args.command == "entry":
                    for item in items:
                        if project["id"] not in (item.get("project_ids") or []):
                            raise MemoryError("Entry must include checked project " + project["id"] + " in project_ids")
                if writing and args.command == "relation":
                    for item in items:
                        if project["id"] not in (item.get("from_project"), item.get("to_project")):
                            raise MemoryError("Relation must include checked project " + project["id"])
            if args.command == "checkpoint":
                from . import checkpoints
                checkpoint_res = checkpoints.run(
                    conn, args, checked_project, items, settings, sys.modules[__name__], defer_post=True
                )
                if args.action == "report" and getattr(args, "output", None) is not None:
                    checkpoint_post_report = checkpoint_res
                elif args.action == "resume":
                    checkpoint_post_resume = checkpoint_res
                else:
                    return checkpoint_res
            if args.command == "tracker":
                from .cli import run_tracker
                result = run_tracker(conn, args, checked_project, task_files=task_files, review_error=review_error)
                if review_error is not None:
                    result["cleanup_report_error"] = str(review_error)
                if cleanup_report is not None:
                    result["cleanup_report"] = cleanup_report
                return result
            if args.command == "rules":
                from .cli import run_rules
                return run_rules(conn, args, sys.modules[__name__], workspace=settings.workspace,
                                 checked_project=checked_project, unmatched_path=unmatched_path, request=rule_request)
            if args.command == "scenario":
                effective_scenario_path = checked_root if checked_root is not None else (None if unmatched_path is not None else project_path)
                scenario_res = scenario_commands.run(conn, args, sys.modules[__name__], database,
                                                     workspace=settings.workspace, checked_project=checked_project,
                                                     project_path=effective_scenario_path,
                                                     request=scenario_request, preflight_io=scenario_preflight)
                if args.action == "export" and getattr(args, "out", None) is not None:
                    scenario_post_export = scenario_res
                elif (
                    args.action == "report"
                    and getattr(args, "fail_on_reject", False)
                    and isinstance(scenario_res, dict)
                    and scenario_res.get("status") == "rejected"
                ):
                    scenario_post_reject = scenario_res
                else:
                    return scenario_res
            if (scenario_post_export is None and scenario_post_reject is None
                    and checkpoint_post_report is None and checkpoint_post_resume is None):
                if scanning:
                    from .projects import project_scan
                    result = project_scan(conn, args.path, apply=args.apply, max_depth=args.max_depth)
                    return dict(result, workspace=settings.workspace, database=str(database))
                if args.command == "query":
                    from . import query_tools
                    return query_tools.run(conn, args, sys.modules[__name__])
                if args.command == "tools":
                    from . import tool_catalog
                    return tool_catalog.run(conn, args, sys.modules[__name__])
                if args.command == "search-index":
                    from . import search_index
                    if args.action == "lexize":
                        from . import lexize, recall
                        return lexize.inspect(
                            conn, args, sys.modules[__name__],
                            checked_project=checked_project, recall=recall, search_index=search_index,
                        )
                    return search_index.build(conn, sys.modules[__name__]) if building_index else search_index.status(conn)
                if args.command == "project" and args.action == "check":
                    from .projects import project_check
                    return dict(project_check(conn, args.path, project_id=args.project_id),
                                workspace=settings.workspace, database=str(database))
                if adding_project:
                    result = project_add(conn, args.path, args.project_id, args.name, args.description)
                    return dict(result, workspace=settings.workspace, database=str(database))
                if args.command == "brief":
                    from . import task_brief
                    args.checked_project = checked_project
                    return task_brief.brief(conn, args, sys.modules[__name__], database)
                if args.command == "sources" and args.action == "impact":
                    from . import git_impact
                    return git_impact.impact(conn, args, sys.modules[__name__], database)
                if args.command == "sources" and args.action not in {"snapshot", "check"}:
                    from . import git_sources
                    return git_sources.run(conn, args, sys.modules[__name__], database)
                if args.command in {"entity", "edge", "graph"}:
                    graph.require_v2(conn, sys.modules[__name__])
                    if writing:
                        return {"results": [
                            graph.put(conn, item, args.command, sys.modules[__name__],
                                      settings=settings, checked_project=checked_project)
                            for item in items
                        ]}
                    if args.command == "graph":
                        return graph.export(conn, args, sys.modules[__name__], checked_project=checked_project)
                    return graph.get(conn, args.command, args.id, sys.modules[__name__], history=getattr(args, "history", False))
                if writing:
                    if args.command == "entry":
                        return {"results": [entry_put(conn, item, settings, checked_project=checked_project)
                                            for item in items]}
                    put = {"project": project_put, "relation": relation_put}[args.command]
                    return {"results": [put(conn, item) for item in items]}
                if args.command == "project":
                    return {"projects": [dict(row) for row in conn.execute("SELECT * FROM projects ORDER BY id")]}
                if args.command == "entry":
                    record = entry_get(conn, args.id, history=getattr(args, "history", False), counts_only=args.action == "read")
                    if args.action == "read":
                        ref = "entry:" + args.id
                        lead = compact.authored_lead(record["summary"])
                        return compact.fit_response({"entry": compact.card(record, ref)}, args.max_chars,
                                                    {ref: lead} if lead and len(lead) <= 1100 else None)
                    return record
                if args.command == "recall":
                    from . import recall
                    args.checked_project = checked_project
                    return recall.recall(conn, args, sys.modules[__name__])
                if args.command in {"discover", "fetch"}:
                    from . import retrieval_tools
                    args.checked_project = checked_project
                    return retrieval_tools.run(conn, args, sys.modules[__name__])
                if args.command == "punisher":
                    from . import punisher
                    return punisher.punisher(conn, args, sys.modules[__name__])
                if args.command == "sources":
                    from . import source_watch
                    if args.action == "snapshot":
                        return source_watch.snapshot(conn, db_path=database, refs=args.refs, project=args.project, output=args.output)
                    return source_watch.check(conn, db_path=database, manifest=args.manifest, max_chars=args.max_chars)
                if args.command == "search":
                    return search(conn, args, search_backend)
                if args.command == "context":
                    return context(conn, args)
                if args.command == "check":
                    import time
                    from . import index_check, search_index, semantic_index, storage
                    from .checkpoint_data import index as checkpoint_index

                    check_deadline = time.monotonic() + 15.0
                    try:
                        with storage.sql_deadline(conn, 15.0):
                            integrity = [row[0] for row in conn.execute("PRAGMA integrity_check")]
                            foreign_keys = [list(row) for row in conn.execute("PRAGMA foreign_key_check")]
                            checkpoint_index.validate_store(conn, sys.modules[__name__])
                            derived, index_errors = index_check.verify(
                                conn, search_backend, sys.modules[__name__], deadline=check_deadline,
                                search_index=search_index, semantic_index=semantic_index,
                            )
                            if graph.has_artifacts(conn):
                                try:
                                    graph.require_artifact_views(conn, sys.modules[__name__])
                                except MemoryError as view_exc:
                                    index_errors.append(str(view_exc))
                                    derived["artifact_catalog"] = "error"
                            schema_ver = conn.execute("PRAGMA user_version").fetchone()[0]
                    except sqlite3.DatabaseError as exc:
                        raise MemoryError("Database check failed: " + dumps({"sqlite_error": str(exc)})) from exc
                    if integrity != ["ok"] or foreign_keys or index_errors:
                        details = {"integrity": integrity, "foreign_keys": foreign_keys}
                        if index_errors:
                            details["index_errors"] = index_errors
                        raise MemoryError("Database check failed: " + dumps(details))
                    return {"status": "ok", "schema_version": schema_ver,
                            "search_backend": search_backend, "integrity": integrity,
                            "foreign_key_violations": foreign_keys, "derived_indexes": derived}
        if checkpoint_post_resume is not None:
            from . import checkpoints
            return checkpoints.finish_resume(checkpoint_post_resume, settings)
        if checkpoint_post_report is not None:
            from . import checkpoints
            return checkpoints.write_report(args.output, checkpoint_post_report, settings)
        if scenario_post_export is not None:
            return scenario_commands.write_export_file(args, scenario_post_export, sys.modules[__name__], database)
        if scenario_post_reject is not None:
            reasons_txt = "; ".join(scenario_post_reject.get("reasons") or ()) or "report validation failed"
            err = MemoryError("Step report rejected: " + reasons_txt)
            err.code = "report_rejected"
            err.details = {k: v for k, v in scenario_post_reject.items() if k not in ("error", "code")}
            raise err
        raise MemoryError("Unknown command")
    finally:
        conn.close()


def _bridge_invocation(argv):
    # Only the canonical, launcher-pinned invocation can skip the full command
    # tree. Help and errors still use the regular parser.
    prefix = argv[:-6]
    return (len(prefix) in (5, 7) and prefix[::2] in (
                ["--db", "--project-path", "--compact-json"],
                ["--db", "--config", "--project-path", "--compact-json"])
            and all(os.path.isabs(value) for value in prefix[1::2])
            and argv[-6:-3] == ["checkpoint", "hook", "--agent"]
            and re.fullmatch(r"[a-z][a-z0-9_-]*", argv[-3]) is not None
            and argv[-2] == "--mode" and argv[-1] in ("once", "remind"))


def main(argv=None, *, selected_command=None):
    try:
        cli, args = _parse_cli(argv, selected_command)
        if args.command in (None, "help"):
            # Help is plain text and never opens a store.
            from . import cli_help
            if args.command is None:
                text = cli_help.overview(cli)
            else:
                def refuse(message, target):
                    raise usage(message, target)
                text = cli_help.page(cli, args.topic, refuse)
            sys.stdout.write(text)
            return 0
        if args.command == "map":
            check_global_options(args)
            from .cli import run_map
            return run_map(args)
        with output.json_mode(compact=args.compact_json):
            result = run(args, cli)
            sys.stdout.write(output.rendered(result))
        return 0
    except (MemoryError, sqlite3.Error, OSError, ValueError) as exc:
        payload = {"error": str(exc)}
        if isinstance(exc, MemoryError) and exc.code:
            payload["code"] = exc.code
        elif _store_busy(exc):
            # Not a mistake in the command: another one holds the store, and trying again helps.
            payload["code"] = "busy"
        payload.update(getattr(exc, "details", None) or {})
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
