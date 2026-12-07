"""Additive knowledge graph API. All calls use the caller's SQLite transaction."""

from collections import deque
from contextlib import closing
from functools import lru_cache
from pathlib import Path
import json
import sqlite3

from . import artifact_catalog, compact, measurements
from .errors import ArtifactError


ENTITY_KINDS = {"pull_request", "metric", "component", "concept", "document", "jira", "tool", "artifact"}
MAP_SCHEMA_VERSION = 2
ENTITY_FIELDS = ("id", "kind", "title", "summary", "sources", "knowledge_state", "verified_at",
                 "tags", "aliases", "created_at", "updated_at")
EDGE_FIELDS = ("id", "from_ref", "to_ref", "kind", "description", "sources", "knowledge_state",
               "verified_at", "created_at", "updated_at")
MAX_NODES = 2000
MAX_EDGES = 10000


# The schema migrate produces; tests require it to equal memory.SCHEMA, so a
# schema bump cannot ship without extending migrate.
MIGRATION_TARGET = artifact_catalog.MIGRATION_TARGET
TRACKER_SOURCE_INDEX = "tracker_items_source"
BASE_TABLES = artifact_catalog.BASE_TABLES
GRAPH_TABLES = artifact_catalog.GRAPH_TABLES
TRACKER_TABLES = artifact_catalog.TRACKER_TABLES
ARTIFACT_TABLES = artifact_catalog.ARTIFACT_TABLES
SCENARIO_TABLES = artifact_catalog.SCENARIO_TABLES
ARTIFACT_VIEWS = artifact_catalog.ARTIFACT_VIEWS
has_artifact_layout = artifact_catalog.has_artifact_layout
is_artifact_draft = artifact_catalog.is_artifact_draft
artifact_task_source = artifact_catalog.artifact_task_source
has_artifacts = artifact_catalog.has_artifacts


def require_link_view(conn, name, api, *, allow_project_id=False):
    expected = ARTIFACT_VIEWS[name]
    columns = tuple(column[0] for column in conn.execute("SELECT * FROM " + name + " LIMIT 0").description)
    if columns != expected and not (allow_project_id and columns == expected + ("project_id",)):
        raise api.MemoryError("Unexpected columns in " + name + ": expected " + ", ".join(expected)
                              + " in order; found " + ", ".join(columns))


def require_artifact_views(conn, api):
    for name in ARTIFACT_VIEWS:
        # Early artifact stores exposed an eighth public column to SQL consumers.
        require_link_view(conn, name, api, allow_project_id=name == "graph_links")


def index_tracker_sources(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS " + TRACKER_SOURCE_INDEX
                 + " ON tracker_items(source_ref, project_id) WHERE role='todo' AND source_ref IS NOT NULL")


def _tracker_source_index_present(conn, api):
    # Tables, views and indexes share SQLite's case-insensitive name space.
    occupied = conn.execute("SELECT 1 FROM sqlite_master WHERE name=? COLLATE NOCASE "
                            "AND type IN ('table', 'view', 'index')", (TRACKER_SOURCE_INDEX,)).fetchone()
    if occupied is None:
        return False
    index = conn.execute("""SELECT 1 FROM pragma_index_list('tracker_items')
                            WHERE name=? COLLATE NOCASE AND "unique"=0 AND partial=1""", (TRACKER_SOURCE_INDEX,)).fetchone()
    if index:
        keys = [tuple(row) for row in conn.execute(
            "SELECT name, upper(coll) FROM pragma_index_xinfo(?) WHERE key=1 ORDER BY seqno", (TRACKER_SOURCE_INDEX,))]
        if keys == [("source_ref", "BINARY"), ("project_id", "BINARY")]:
            # Ask SQLite if the partial predicate covers sticker lookups. Quoting,
            # whitespace and conjunct order in a user-created definition may differ.
            try:
                conn.execute("EXPLAIN SELECT source_ref FROM tracker_items INDEXED BY " + TRACKER_SOURCE_INDEX
                             + " WHERE role='todo' AND source_ref=?", ("entry:probe",))
            except sqlite3.OperationalError as exc:
                if str(exc) != "no query solution":
                    raise
            else:
                return True
    raise api.MemoryError("Cannot migrate: the name " + TRACKER_SOURCE_INDEX
                          + " is used by a different schema object. The store is unchanged.")


def require_v2(conn, api):
    if conn.execute("PRAGMA user_version").fetchone()[0] not in range(2, MIGRATION_TARGET + 1):
        raise api.MemoryError("Graph commands require schema 2 or later; run richi migrate, which backs up the store first")


def _migrate_entities_v3(conn, api):
    """Expand the kind constraint without rewriting IDs, history or indexes.

    The caller disables foreign keys outside its transaction, as required by
    SQLite's table-rebuild procedure, and checks every constraint before commit.
    Dependent tables keep referencing the name `entities` throughout the rebuild.
    """
    # table_info omits generated columns, which a canonical rebuild would discard.
    columns = conn.execute("PRAGMA table_xinfo(entities)").fetchall()
    if not columns:  # SQLite before table_xinfo also predates generated columns.
        columns = conn.execute("PRAGMA table_info(entities)").fetchall()
    if tuple(row[1] for row in columns) != ENTITY_FIELDS or any(len(row) > 6 and row[6] for row in columns):
        raise api.MemoryError("Existing entities columns do not match the migration contract")
    # A rebuild replaces the whole table, including inline constraints, defaults,
    # collations and foreign keys that column metadata alone cannot describe.
    table_sql = (api.BASE / "graph_schema.sql").read_text(encoding="utf-8").split(";", 1)[0]
    current_body = table_sql.split("CREATE TABLE entities (", 1)[1]
    before_artifacts = current_body.replace(", 'artifact'", "")
    known_bodies = (current_body, before_artifacts, before_artifacts.replace(", 'tool'", ""))
    stored_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='entities'").fetchone()[0]
    # An earlier Richi migration may have quoted the table name during RENAME.
    stored_body = stored_sql.partition("(")[2].split()
    if not any(stored_body == body.split() for body in known_bodies):
        raise api.MemoryError("Existing entities table definition differs from the supported migration layouts")
    # SQLite can keep the owner's spelling from ON "EnTiTiEs". Replay the
    # original creation order for triggers attached to the same event.
    schema_objects = conn.execute("""
        SELECT sql FROM sqlite_master
        WHERE tbl_name = 'entities' COLLATE NOCASE AND type IN ('index', 'trigger') AND sql IS NOT NULL
        ORDER BY rowid
    """).fetchall()
    conn.execute(table_sql.replace("CREATE TABLE entities (", "CREATE TABLE richi_entities_v3 (", 1))
    fields = ", ".join(ENTITY_FIELDS)
    conn.execute("INSERT INTO richi_entities_v3 (rowid, " + fields + ") SELECT rowid, " + fields + " FROM entities")
    conn.execute("DROP TABLE entities")
    # Views and triggers on other tables still refer to the final name.
    # Modern ALTER revalidates them while that name is temporarily absent.
    legacy_alter = conn.execute("PRAGMA legacy_alter_table").fetchone()[0]
    try:
        conn.execute("PRAGMA legacy_alter_table = ON")
        conn.execute("ALTER TABLE richi_entities_v3 RENAME TO entities")
    finally:
        conn.execute("PRAGMA legacy_alter_table = " + str(legacy_alter))
    for row in schema_objects:
        conn.execute(row[0])


def _backfill_scenario_log_v4(conn):
    """Preserve any pre-scenario-schema scenario-log:* metadata rows in scenario_events during migration."""
    rows = conn.execute(
        "SELECT CAST(value AS BLOB) FROM metadata WHERE 1=1 AND key >= 'scenario-log:' AND key < 'scenario-log;' "
        "ORDER BY key ASC"
    ).fetchall()
    for (raw,) in rows:
        if isinstance(raw, bytes):
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
        elif isinstance(raw, str):
            text = raw
        else:
            continue
        try:
            entry = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("at"), str):
            continue
        action = entry.get("action")
        if not isinstance(action, str) or not action:
            continue
        if not action.startswith("scenario_"):
            action = "scenario_" + action
        scenario_id = entry.get("id") if isinstance(entry.get("id"), str) else None
        chat_by = entry.get("by") if isinstance(entry.get("by"), str) else None
        agent_by = entry.get("agent") if isinstance(entry.get("agent"), str) else None
        detail = {
            "scope": entry.get("scope"),
            "project_id": entry.get("project_id"),
            "before": entry.get("before"),
            "after": entry.get("after"),
        }
        try:
            detail_json = json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            continue
        conn.execute(
            "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
            "VALUES (?, ?, NULL, NULL, ?, ?, ?, ?)",
            (entry["at"], scenario_id, action, chat_by, agent_by, detail_json),
        )
    conn.execute("DELETE FROM metadata WHERE 1=1 AND key >= 'scenario-log:' AND key < 'scenario-log;'")


def _upgrade_scenarios(conn, api):
    api.execute_script(conn, (api.BASE / "scenario_schema.sql").read_text(encoding="utf-8"))
    _backfill_scenario_log_v4(conn)



def _upgrade_tracker(conn, api, prior_version):
    if prior_version < 4:
        api.execute_script(conn, (api.BASE / "tracker_schema.sql").read_text(encoding="utf-8"))
    if prior_version < 5:
        api.execute_script(conn, (api.BASE / "board_schema.sql").read_text(encoding="utf-8"))
    index_tracker_sources(conn)


@lru_cache(maxsize=1)
def artifact_close_sql():
    # SQLite stores CREATE TRIGGER without its final statement terminator.
    return Path(__file__).with_name("artifact_version_close.sql").read_text(encoding="utf-8").strip().removesuffix(";")


def _close_trigger_current(conn, api):
    row = conn.execute("SELECT tbl_name,sql FROM sqlite_master "
                       "WHERE type='trigger' AND name='artifact_version_close' COLLATE NOCASE").fetchone()
    if row and row[0] != "artifact_versions":
        raise api.MemoryError("Cannot migrate: artifact_version_close belongs to another table")
    return row is not None and row[1] == artifact_close_sql()


def upgrade_artifact_close_trigger(conn, api):
    if not _close_trigger_current(conn, api):
        conn.execute("DROP TRIGGER IF EXISTS artifact_version_close")
        conn.execute(artifact_close_sql())


def _fts_trigger_current(conn, api):
    if api.backend(conn) != "fts5":
        return True
    row = conn.execute("SELECT tbl_name,sql FROM sqlite_master "
                       "WHERE type='trigger' AND name='entries_fts_update' COLLATE NOCASE").fetchone()
    if row and row[0] != "entries":
        raise api.MemoryError("Cannot migrate: entries_fts_update belongs to another table")
    return row is not None and row[1] == api.FTS_UPDATE_TRIGGER_SQL


def upgrade_fts_trigger(conn, api, *, allow_drift=False, verify_integrity=True):
    if _fts_trigger_current(conn, api):
        return False
    fts_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='entries_fts'").fetchone()
    if not fts_row:
        raise api.MemoryError("Cannot migrate: entries_fts is missing while search_backend is fts5")
    conn.execute("SAVEPOINT richi_fts_trigger_upgrade")
    try:
        if verify_integrity:
            conn.execute("INSERT INTO entries_fts(entries_fts, rank) VALUES('integrity-check', 1)")
        conn.execute("DROP TRIGGER IF EXISTS entries_fts_update")
        conn.execute(api.FTS_UPDATE_TRIGGER_SQL)
        conn.execute("RELEASE richi_fts_trigger_upgrade")
        return True
    except sqlite3.DatabaseError as exc:
        conn.execute("ROLLBACK TO richi_fts_trigger_upgrade")
        conn.execute("RELEASE richi_fts_trigger_upgrade")
        if not allow_drift or isinstance(exc, sqlite3.OperationalError):
            if not isinstance(exc, sqlite3.OperationalError):
                raise api.MemoryError(
                    "Cannot upgrade entries_fts_update while entries_fts is out of sync with entries; "
                    "run richi storage optimize --apply first (" + str(exc) + ")"
                ) from exc
            raise
        return False


def upgrade_artifact_schema(conn, api, version, *, allow_fts_drift=False):
    """Upgrade an existing catalog in place, retaining fact rowids and both store identities."""
    from . import artifact_workspace

    if not conn.in_transaction or version not in (4, 6, 7) or not has_artifact_layout(conn, version):
        raise api.MemoryError("Expected an artifact schema 4 draft, schema 6 or schema 7 inside a transaction")
    require_artifact_views(conn, api)
    if version == 4:
        _upgrade_tracker(conn, api, 3)
    else:
        index_tracker_sources(conn)
    upgrade_artifact_close_trigger(conn, api)
    upgrade_fts_trigger(conn, api, allow_drift=allow_fts_drift, verify_integrity=not allow_fts_drift)
    if version in (4, 6):
        triggers = conn.execute("""SELECT sql FROM sqlite_master WHERE type='trigger'
            AND tbl_name='artifact_projected_links' COLLATE NOCASE ORDER BY rowid""").fetchall()
        conn.execute("DROP VIEW artifact_projected_links")
        artifact_workspace.install_task_events(conn, api)
        for (definition,) in triggers:
            conn.execute(definition)
    elif not artifact_workspace.has_task_generations(conn):
        artifact_workspace.install_task_generations(conn, api)
    _upgrade_scenarios(conn, api)
    conn.execute("PRAGMA user_version = " + str(MIGRATION_TARGET))
    from . import source_anchors

    source_anchors.install_artifact_hooks(conn)


def layout_current(conn, api, *, installed_schema=None, existing_tables=None):
    from . import artifact_workspace

    if installed_schema is None:
        installed_schema = conn.execute("PRAGMA user_version").fetchone()[0]
    if existing_tables is None:
        existing_tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return (
        installed_schema == MIGRATION_TARGET
        and artifact_workspace.has_task_generations(conn)
        and _close_trigger_current(conn, api)
        and _fts_trigger_current(conn, api)
        and _tracker_source_index_present(conn, api)
        and SCENARIO_TABLES.issubset(existing_tables)
    )


def _pending_migration(conn, api):
    """Return the version to migrate, or None when the current layout is complete."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in api.SUPPORTED_VERSIONS:
        raise api.MemoryError("Cannot migrate unknown schema version: " + str(version))
    api.backend(conn)
    existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if layout_current(conn, api, installed_schema=version, existing_tables=existing):
        return None
    expected = set(BASE_TABLES)
    if version >= 2:
        expected.update(GRAPH_TABLES)
    if version >= 4 and not is_artifact_draft(conn):
        expected.update(TRACKER_TABLES)
    if version >= 5:
        expected.add("tracker_board")
    if version >= 6:
        expected.update(ARTIFACT_TABLES)
    if version >= 7:
        expected.add("artifact_task_events")
    if version >= 8:
        expected.update(SCENARIO_TABLES)
    if not expected.issubset(existing):
        raise api.MemoryError("Schema {} is missing required tables; migration refused".format(version))
    if version == 3:
        entity_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='entities'").fetchone()[0]
        if "'tool'" not in entity_sql:
            raise api.MemoryError("Unrecognized schema 3 entity layout; migration refused")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise api.MemoryError("Existing foreign key violations; migration refused")
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise api.MemoryError("Existing integrity errors; migration refused")
    return version


def _check_migration_snapshot(conn, store_uuid, api, *, changed):
    from . import artifact_backup, artifact_workspace

    # Check the uncommitted layout under the same SQLite policy used for
    # offline bundles. Keep the caller's setting for its ordinary SQL clients.
    trust = conn.execute("PRAGMA trusted_schema").fetchone()
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        artifact_backup.validate_db(
            conn, store_uuid if store_uuid is not None else artifact_workspace.metadata(conn, "artifact_store_uuid"),
            api, expected_schema=MIGRATION_TARGET, layout_error="migration_required", check_contents=changed,
            allow_task_draft=False,
        )
    except sqlite3.DatabaseError as exc:
        if "unsafe use of" in str(exc):
            raise api.MemoryError("The schema cannot be read in an artifact backup: " + str(exc)) from exc
        raise
    finally:
        if trust and trust[0]:
            conn.execute("PRAGMA trusted_schema=ON")


def migrate(conn, path, api, store_uuid=None):
    """Reserve the writer slot through the snapshot and schema change."""
    if conn.in_transaction:
        raise api.MemoryError("Migration requires a connection without an active transaction")
    foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys = OFF")
    copy = None
    try:
        with api.transaction(conn):
            current = _pending_migration(conn, api)
            if current is None:
                _check_migration_snapshot(conn, store_uuid, api, changed=False)
                return {"status": "existing", "schema_version": MIGRATION_TARGET, "database": str(path)}
            try:
                # SQLite backup needs a reader independent of our write transaction.
                # Keep the writer lock so the snapshot includes every pre-migration commit.
                with closing(api.connect(path, readonly=True)) as reader:
                    copy = api.backup(reader, path, None, label="schema" + str(current))["backup"]
            except (api.MemoryError, sqlite3.Error, OSError) as exc:
                raise api.MemoryError("Cannot back up the store, so migration did not start and nothing changed: " + str(exc)) from exc
            if current in (6, 7) or is_artifact_draft(conn):
                upgrade_artifact_schema(conn, api, current)
                conn.execute("PRAGMA user_version = " + str(MIGRATION_TARGET))
            elif current == MIGRATION_TARGET:
                from . import artifact_workspace, source_anchors

                index_tracker_sources(conn)
                upgrade_artifact_close_trigger(conn, api)
                upgrade_fts_trigger(conn, api)
                if not artifact_workspace.has_task_generations(conn):
                    artifact_workspace.install_task_generations(conn, api)
                existing_tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not SCENARIO_TABLES.issubset(existing_tables):
                    _upgrade_scenarios(conn, api)
                conn.execute("PRAGMA user_version = " + str(MIGRATION_TARGET))
                source_anchors.install_artifact_hooks(conn)
            else:
                from . import source_anchors
                from .artifact_workspace import install_schema
                if current == 1:
                    api.execute_script(conn, (api.BASE / "graph_schema.sql").read_text(encoding="utf-8"))
                else:
                    _migrate_entities_v3(conn, api)
                _upgrade_tracker(conn, api, current)
                install_schema(conn, api, store_uuid)
                _upgrade_scenarios(conn, api)
                upgrade_fts_trigger(conn, api)
                conn.execute("PRAGMA user_version = " + str(MIGRATION_TARGET))
                source_anchors.install_artifact_hooks(conn)
            _check_migration_snapshot(conn, store_uuid, api, changed=True)
        return {"status": "migrated", "from_version": current, "schema_version": MIGRATION_TARGET, "database": str(path),
                "backup": copy}
    except (api.MemoryError, sqlite3.Error, OSError) as exc:
        if copy is None:
            raise
        wrapped = api.MemoryError(
            "Migration failed and was rolled back; the store is unchanged and its backup is retained at "
            + copy + ": " + str(exc)
        )
        if getattr(exc, "code", None) is not None:
            wrapped.code = exc.code
        raw_details = getattr(exc, "details", None)
        if isinstance(raw_details, dict) and raw_details:
            wrapped.details = {k: v for k, v in raw_details.items() if k not in ("error", "code")}
        raise wrapped from exc
    finally:
        conn.execute("PRAGMA foreign_keys = " + str(foreign_keys))


def ref(value, api):
    value = api.string(value, "node reference")
    family, separator, identity = value.partition(":")
    if not separator or family not in {"project", "entry", "entity"}:
        raise api.MemoryError("Node reference must be project:<id>, entry:<id>, or entity:<id>")
    api.identifier(identity, "node ID")
    return value


def require_node(conn, value, api):
    ref(value, api)
    row = conn.execute("SELECT * FROM graph_nodes WHERE 1=1 AND ref = ?", (value,)).fetchone()
    if row is None:
        raise api.MemoryError("Unknown graph endpoint: " + value)
    return dict(row)


def decode(row, arrays):
    record = dict(row)
    for field in arrays:
        record[field] = json.loads(record[field])
    return record


def get(conn, kind, identity, api, history=True, *, counts_only=False):
    table, history_table = ("entities", "entity_history") if kind == "entity" else ("graph_edges", "edge_history")
    row = conn.execute("SELECT * FROM " + table + " WHERE 1=1 AND id = ?", (identity,)).fetchone()
    if row is None:
        raise api.MemoryError("Unknown {}: {}".format(kind, identity))
    record = decode(row, ("sources", "tags", "aliases") if kind == "entity" else ("sources",))
    measurements.restore(conn, kind, record, counts_only=counts_only)
    if history:
        record["history"] = []
        for row in conn.execute("SELECT * FROM " + history_table + " WHERE 1=1 AND object_id = ? ORDER BY id", (identity,)):
            change = dict(row)
            before = change.pop("before_json")
            change["before"] = json.loads(before) if before else None
            change["after"] = json.loads(change.pop("after_json"))
            record["history"].append(change)
    return record


def put(conn, obj, kind, api, *, publishing=False, settings=None, checked_project=None):
    columns = ENTITY_FIELDS if kind == "entity" else EDGE_FIELDS
    api.fields(obj, set(columns) - {"created_at", "updated_at"} | {"expected_updated_at"})
    record = {"id": api.identifier(obj.get("id")),
              "sources": api.sources(obj.get("sources", [])),
              "knowledge_state": api.enum(obj.get("knowledge_state", "hypothesis"), "knowledge_state", api.KNOWLEDGE),
              "verified_at": api.timestamp(obj.get("verified_at"), "verified_at")}
    if record["knowledge_state"] == "confirmed" and not record["sources"]:
        raise api.MemoryError("Confirmed {} records require at least one source".format(kind))
    if kind == "entity":
        record.update(kind=api.enum(obj.get("kind"), "kind", ENTITY_KINDS),
                      title=api.string(obj.get("title"), "title"), summary=api.string(obj.get("summary"), "summary"),
                      tags=api.string_list(obj.get("tags", []), "tags"), aliases=api.string_list(obj.get("aliases", []), "aliases"))
        if record["kind"] == "tool" and conn.execute("PRAGMA user_version").fetchone()[0] < 3:
            raise api.MemoryError("Tool entities require schema 3 or later; run richi migrate, which backs up the store first")
        table, history_table = "entities", "entity_history"
    else:
        record.update(from_ref=ref(obj.get("from_ref"), api), to_ref=ref(obj.get("to_ref"), api),
                      kind=api.identifier(obj.get("kind"), "kind"),
                      description=api.string(obj.get("description", ""), "description", empty=True))
        reserved = record["kind"] in {"belongs_to_project", "produced_artifact", "used_artifact"}
        for endpoint in (record["from_ref"], record["to_ref"]):
            node = require_node(conn, endpoint, api)
            if reserved and node["entity_id"] is not None and conn.execute(
                "SELECT 1 FROM entities WHERE id=? AND kind='artifact'", (node["entity_id"],)
            ).fetchone():
                raise api.MemoryError("Artifact membership and task roles are derived")
        if record["kind"] == "belongs_to_project" and record["from_ref"].startswith("entry:") and record["to_ref"].startswith("project:"):
            raise api.MemoryError("Entry/project membership is derived; use entry put project_ids instead")
        if record["from_ref"].startswith("project:") and record["to_ref"].startswith("project:"):
            duplicate = conn.execute("SELECT id FROM relations WHERE from_project=? AND to_project=? AND kind=?",
                                     (record["from_ref"][8:], record["to_ref"][8:], record["kind"])).fetchone()
            if duplicate:
                raise api.MemoryError("This edge already exists as a derived relationship: relation:" + duplicate[0])
        table, history_table = "graph_edges", "edge_history"
    expected = api.timestamp(obj.get("expected_updated_at"), "expected_updated_at")
    exists = conn.execute("SELECT id FROM " + table + " WHERE 1=1 AND id = ?", (record["id"],)).fetchone()
    old = get(conn, kind, record["id"], api, history=False) if exists else None
    is_artifact = kind == "entity" and (record["kind"] == "artifact" or old and old["kind"] == "artifact")
    if is_artifact and not publishing:
        from .artifacts import projects, short_source, validate_sources, validate_title

        # A caller editing a card can cite its existing managed source by either spelling.
        if old:
            validate_sources(conn, filter(short_source, record["sources"]), old, settings,
                             checked_project=checked_project)
        if not old or any(record[k] != old[k] for k in record if k not in {"title", "tags"}):
            raise api.MemoryError("Artifact fields are managed by artifact put")
        if checked_project is not None and checked_project not in projects(conn, record["id"]):
            raise ArtifactError("not_found", "Artifact not found")
        if "expected_updated_at" not in obj:
            raise api.MemoryError("Editing an artifact card requires expected_updated_at")
        if record["title"] != old["title"]:
            validate_title(record["title"])
    elif not publishing:
        from .artifacts import validate_sources

        validate_sources(conn, record["sources"], old, settings, checked_project=checked_project)
    comparable = {key: value for key, value in old.items() if key not in {"created_at", "updated_at"}} if old else None
    status = "created" if old is None else "unchanged" if comparable == record else "updated"
    if status == "unchanged":
        measurements.separate_inline(conn, kind, old, api.dumps)
        return {"id": record["id"], "status": status}
    if "expected_updated_at" in obj and expected != (old["updated_at"] if old else None):
        if is_artifact and old:
            raise ArtifactError("version_conflict", "Artifact card update conflict: expected_updated_at does not match",
                                expected=expected, actual=old["updated_at"])
        raise api.MemoryError("{} update conflict: expected_updated_at does not match; read the current record".format(kind))
    if old and kind == "edge" and any(record[k] != old[k] for k in ("kind", "from_ref", "to_ref", "knowledge_state")):
        if conn.execute("PRAGMA user_version").fetchone()[0] >= 4 and not is_artifact_draft(conn) and conn.execute(
                "SELECT 1 FROM tracker_links WHERE edge_id = ?", (record["id"],)).fetchone():
            raise api.MemoryError("A tracker link must retain its endpoints, type and knowledge state")
    record["updated_at"] = api.next_updated_at(old["updated_at"] if old else None)
    record["created_at"] = old["created_at"] if old else record["updated_at"]
    stored = dict(record)
    stored["sources"] = api.dumps(measurements.headers(record["sources"]))
    for key in ("tags", "aliases") if kind == "entity" else ():
        stored[key] = api.dumps(record[key])
    api.upsert(conn, table, columns, stored)
    history = conn.execute("INSERT INTO " + history_table + "(object_id, changed_at, before_json, after_json) VALUES (?, ?, ?, ?)",
                           (record["id"], record["updated_at"], api.dumps(old) if old else None, api.dumps(record)))
    measurements.store(conn, kind, record, history.lastrowid)
    return {"id": record["id"], "status": status}


def allowed_states(args):
    states = ["confirmed"]
    if getattr(args, "include_hypotheses", False):
        states.append("hypothesis")
    if getattr(args, "include_superseded", False):
        states.append("superseded")
    return states


def node_state(conn, node_ref):
    row = conn.execute("""
        SELECT coalesce(e.knowledge_state, ent.knowledge_state, 'confirmed')
        FROM graph_nodes gn
            LEFT JOIN entries  e   ON e.id = gn.entry_id
            LEFT JOIN entities ent ON ent.id = gn.entity_id
        WHERE 1=1 AND gn.ref = ?
    """, (node_ref,)).fetchone()
    return row[0] if row else None


def node(conn, node_ref, api, *, counts_only=False):
    registry = require_node(conn, node_ref, api)
    if registry["project_id"] is not None:
        project = api.require_project(conn, registry["project_id"])
        return {"id": node_ref, "native_id": project["id"], "node_type": "project", "kind": "project",
                "title": project["name"], "summary": project["description"], "knowledge_state": "confirmed", "work_state": None,
                "project_ids": [project["id"]], "sources": [{"reference": project["source"]}] if project["source"] else [],
                "tags": [], "aliases": [], "verified_at": project["verified_at"], "repo_path": project["repo_path"]}
    if registry["entry_id"] is not None:
        record = api.entry_record(conn, registry["entry_id"], counts_only=counts_only)
        return dict(record, id=node_ref, native_id=record["id"], node_type="entry")
    record = get(conn, "entity", registry["entity_id"], api, history=False, counts_only=counts_only)
    project_ids = []
    if record["kind"] == "artifact":
        from .artifacts import projects

        project_ids = projects(conn, record["id"])
    return dict(record, id=node_ref, native_id=record["id"], node_type="entity", project_ids=project_ids, work_state=None)


def edge(conn, link, api, *, task_source, counts_only=False, owner=None):
    result = dict(link)
    native_id = result.pop("native_id")
    if result["origin"] in {"artifact_project", "artifact_task"}:
        table = "artifact_projects" if result["origin"] == "artifact_project" else task_source
        return dict(
            result,
            description=result["kind"].replace("_", " "),
            sources=[],
            verified_at=None,
            provenance={"table": table, "record_id": native_id},
        )
    result.pop("project_id", None)
    if result["origin"] == "explicit":
        record = get(conn, "edge", native_id, api, history=False, counts_only=counts_only)
        for key in ("description", "sources", "verified_at", "created_at", "updated_at"):
            result[key] = record[key]
    elif result["origin"] == "project_relation":
        record = conn.execute("SELECT * FROM relations WHERE 1=1 AND id = ?", (native_id,)).fetchone()
        result.update(description=record["description"], sources=[{"reference": record["source"]}] if record["source"] else [],
                      verified_at=record["verified_at"])
    else:
        record = owner if owner is not None else api.entry_record(conn, native_id, counts_only=True)
        result.update(description="Record is linked to this project; this does not imply a specific impact.",
                      sources=compact.source_headers(record["sources"], limit=None),
                      verified_at=record["verified_at"])
        if compact.partial_sources(result):
            result["sources_ref"] = link["from_ref"]
    result["provenance"] = {"table": {"explicit": "graph_edges", "project_relation": "relations", "entry_project": "entry_projects"}[result["origin"]],
                            "record_id": native_id}
    return result


def in_project(conn, row, neighbor, project):
    if row["origin"] in {"artifact_project", "artifact_task"} and row["project_id"] != project:
        return False
    if (
        neighbor.startswith("entity:artifact:")
        and conn.execute(
            "SELECT 1 FROM entities WHERE id=? AND kind='artifact'", (neighbor[len("entity:") :],)
        ).fetchone()
    ):
        return bool(
            conn.execute(
                "SELECT 1 FROM artifact_projects WHERE entity_id=? AND project_id=?",
                (neighbor.removeprefix("entity:"), project),
            ).fetchone()
        )
    return True


@lru_cache(maxsize=32)
def artifact_projection_sql(memberships="1", tasks="1", *, active=True):
    """Use the same projection for the stored view and index-scoped graph reads."""
    template = Path(__file__).with_name("artifact_projection.sql").read_text(encoding="utf-8")
    # An already-running schema 6 dev map can load this file after the checkout
    # updates. Its renderer supplies just the two WHERE predicates.
    if active:
        template = template.replace("FROM artifact_tasks f", "FROM artifact_active_tasks f", 1)
    return template.format(memberships=memberships, tasks=tasks)


def links_at(conn, task_source, start, project, origin=None):
    """Return outgoing links of one origin, or all incident links in BFS order."""
    legacy_view = "artifact_legacy_links" if task_source else "graph_links"
    family, _, native = start.partition(":")
    params = {"start": start, "origin": origin, "native": native, "project": project}
    queries = []
    if origin in (None, "explicit", "entry_project", "project_relation"):
        predicate = "(from_ref=:start OR to_ref=:start)" if origin is None else "from_ref=:start AND origin=:origin"
        queries.append("SELECT *, NULL AS project_id FROM " + legacy_view + " WHERE " + predicate)

    if task_source:
        memberships = tasks = "0"
        if family == "entity" and origin in (None, "artifact_project"):
            memberships = "p.entity_id=:native"
        if family == "project" and origin is None:
            memberships = "p.project_id=:native"
        if family == "entry" and origin in (None, "artifact_task"):
            tasks = "f.task_id=:native"
        if family == "entity" and origin is None:
            tasks = "f.entity_id=:native"
        if memberships != "0" or tasks != "0":
            if project is not None:
                memberships += " AND p.project_id=:project"
                tasks += " AND f.project_id=:project"
            projection = artifact_projection_sql(memberships, tasks, active=task_source == "artifact_active_tasks")
            queries.append("SELECT id, id AS native_id, from_ref, to_ref, kind, knowledge_state, origin, project_id "
                           "FROM (" + projection + ")")
    if not queries:
        return ()
    return conn.execute(" UNION ALL ".join(queries) + " ORDER BY id", params)


def selected_links(conn, selected, states, project, task_source):
    """Keep the public origin / selection / edge-ID order for both graph views."""
    selected_set = set(selected)
    seen_ids = set()
    result = []
    origins = ["entry_project", "project_relation", "explicit"]
    if task_source:
        origins.extend(["artifact_project", "artifact_task"])
    for origin in origins:
        for start in selected:
            for row in links_at(conn, task_source, start, project, origin):
                if row["to_ref"] not in selected_set or row["knowledge_state"] not in states or row["id"] in seen_ids:
                    continue
                if len(result) == MAX_EDGES:
                    return result, True
                seen_ids.add(row["id"])
                result.append(row)
    return result, False


def traverse(conn, seed, states, depth, cap, project, task_source):
    if project and not in_project(conn, {"origin": "explicit"}, seed, project):
        raise ValueError("Graph node is outside the selected project")
    if node_state(conn, seed) not in states:
        return [], False
    selected, visited, queue = [seed], {seed}, deque([(seed, 0)])
    while queue:
        current, distance = queue.popleft()
        if depth is not None and distance >= depth:
            continue
        for row in links_at(conn, task_source, current, project):
            if row["knowledge_state"] not in states:
                continue
            neighbor = row["to_ref"] if row["from_ref"] == current else row["from_ref"]
            if project and not in_project(conn, row, neighbor, project):
                continue
            if neighbor not in visited:
                visited.add(neighbor)
                if node_state(conn, neighbor) not in states:
                    continue
                if len(selected) >= cap:
                    return selected, True
                selected.append(neighbor)
                queue.append((neighbor, distance + 1))
    return selected, False


def export(conn, args, api, *, checked_project=None):
    require_v2(conn, api)
    root_project = getattr(args, "project", None)
    artifact_project = checked_project or root_project
    if args.action == "neighbors":
        view = getattr(args, "view", "full")
        maximum = getattr(args, "max_chars", None)
        if view not in {"full", "compact"}:
            raise api.MemoryError("Graph view must be full or compact")
        if view == "full" and maximum is not None:
            raise api.MemoryError("Graph --max-chars requires --view compact")
        if view == "compact":
            from . import graph_view
            return graph_view.neighbors(conn, args, api, project=artifact_project)
    states = allowed_states(args)
    task_source = artifact_task_source(conn)
    is_neighbors = args.action == "neighbors"
    cap = args.limit if is_neighbors else MAX_NODES
    root = args.ref if is_neighbors else "project:" + root_project if root_project else None
    if root:
        require_node(conn, root, api)
        selected, truncated = traverse(conn, root, states, args.depth if is_neighbors else None, cap, artifact_project, task_source)
    else:
        placeholders = ",".join("?" for _ in states)
        # A checked checkout limits artifact visibility while preserving the workspace-wide
        # selection of ordinary nodes. Apply it before counting the extra truncation row.
        visibility = ""
        params = list(states)
        if artifact_project and task_source:
            visibility = """ AND (ent.kind IS NOT 'artifact' OR EXISTS (
                SELECT 1 FROM artifact_projects p WHERE p.entity_id=ent.id AND p.project_id=?))"""
            params.append(artifact_project)
        rows = conn.execute(f"""
            SELECT gn.ref
            FROM graph_nodes gn
                LEFT JOIN entries  e   ON e.id = gn.entry_id
                LEFT JOIN entities ent ON ent.id = gn.entity_id
            WHERE coalesce(e.knowledge_state, ent.knowledge_state, 'confirmed') IN ({placeholders}) {visibility}
            ORDER BY CASE WHEN gn.project_id IS NOT NULL THEN 0 WHEN gn.entry_id IS NOT NULL THEN 1 ELSE 2 END, gn.ref
            LIMIT ?
        """, params + [cap + 1]).fetchall()
        selected = [row[0] for row in rows[:cap]]
        truncated = len(rows) > cap
    nodes = {item: node(conn, item, api) for item in selected}
    links, edges_truncated = selected_links(conn, selected, states, artifact_project, task_source)
    result_edges = [edge(conn, link, api, task_source=task_source, owner=nodes[link["from_ref"]]) for link in links]
    return {"schema_version": MAP_SCHEMA_VERSION, "generated_at": api.now(), "nodes": list(nodes.values()),
            "edges": result_edges, "truncated": truncated or edges_truncated,
            "limits": {"max_nodes": cap, "max_edges": MAX_EDGES, "nodes_truncated": truncated, "edges_truncated": edges_truncated},
            "scope": {"root": root, "depth": args.depth if is_neighbors else None,
                      "selection": "neighbors" if is_neighbors else "connected_component" if root else "all", "knowledge_states": states}}


depth = compact.bounded(1, 3, "depth")


def add_commands(commands, limit):
    commands.add_parser("migrate", help="Back up an older store, then upgrade its schema in place")
    for name, summary, example in (
            ("entity", "Read or write graph entities (components, concepts, tools...)", "concept:connection-pool"),
            ("edge", "Read or write explicit, sourced links between records", "cache-uses-redis")):
        group = commands.add_parser(name, help=summary).add_subparsers(dest="action", required=True)
        group.add_parser("put", help="Create or replace " + name + " records from JSON").add_argument(
            "--json", required=True, metavar="FILE")
        read = group.add_parser("get", help="Read one whole " + name + " by ID")
        read.add_argument("id", help=name.capitalize() + " ID, for example " + example)
        read.add_argument("--history", action="store_true")
    graph = commands.add_parser("graph", help="Read a record's neighborhood or export the whole graph").add_subparsers(
        dest="action", required=True)
    full = graph.add_parser("export", help="Export the explicit knowledge graph as JSON")
    full.add_argument("--project", help="Only records connected to this project")
    neighbors = graph.add_parser("neighbors", help="Read records linked to one record, up to three hops")
    neighbors.add_argument("ref", help="Start record: project:<id>, entry:<id> or entity:<id>")
    neighbors.add_argument("--depth", type=depth, default=1, help="Link hops to follow, 1-3 (default: %(default)s)")
    neighbors.add_argument("--limit", type=limit, default=200,
                           help="Maximum nodes including the start record, 1-200 (default: %(default)s)")
    neighbors.add_argument("--view", choices=("full", "compact"), default="full",
                           help="full returns whole records; compact fits --max-chars (default: %(default)s)")
    neighbors.add_argument("--max-chars", type=compact.max_chars,
                           help="Rendered JSON budget, 2000-100000; requires --view compact (default: 16000)")
    for command in (full, neighbors):
        command.add_argument("--include-hypotheses", action="store_true")
        command.add_argument("--include-superseded", action="store_true")
