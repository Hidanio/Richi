"""Read-only consistency checks for external-content FTS5 and derived indexes.

Runs inside the caller's read snapshot (`mode=ro`, `query_only=ON`, `trusted_schema=OFF`)
without modifying the workspace database or opening its file a second time.
"""

from contextlib import closing, contextmanager
import itertools
import re
import sqlite3
import time

from . import artifact_catalog, artifact_shortlinks, errors, source_anchors
from .errors import ArtifactError


FTS_TRIGGERS = ("entries_fts_insert", "entries_fts_delete", "entries_fts_update")
FTS_SHADOW_TABLES = frozenset({"entries_fts_data", "entries_fts_idx", "entries_fts_docsize", "entries_fts_config"})
HEX64 = re.compile(r"[0-9a-f]{64}")
EXPECTED_FTS_TABLE_SQL = (
    "CREATE VIRTUAL TABLE entries_fts USING fts5( "
    "id, title, summary, jira_key, tags, aliases, content='entries', content_rowid='rowid' )"
)
EXPECTED_FTS_INSERT_SQL = (
    "CREATE TRIGGER entries_fts_insert AFTER INSERT ON entries BEGIN "
    "INSERT INTO entries_fts(rowid, id, title, summary, jira_key, tags, aliases) "
    "VALUES (new.rowid, new.id, new.title, new.summary, new.jira_key, new.tags, new.aliases); END"
)
EXPECTED_FTS_DELETE_SQL = (
    "CREATE TRIGGER entries_fts_delete AFTER DELETE ON entries BEGIN "
    "INSERT INTO entries_fts(entries_fts, rowid, id, title, summary, jira_key, tags, aliases) "
    "VALUES ('delete', old.rowid, old.id, old.title, old.summary, old.jira_key, old.tags, old.aliases); END"
)
LEGACY_FTS_UPDATE_SQL = (
    "CREATE TRIGGER entries_fts_update AFTER UPDATE ON entries BEGIN "
    "INSERT INTO entries_fts(entries_fts, rowid, id, title, summary, jira_key, tags, aliases) "
    "VALUES ('delete', old.rowid, old.id, old.title, old.summary, old.jira_key, old.tags, old.aliases); "
    "INSERT INTO entries_fts(rowid, id, title, summary, jira_key, tags, aliases) "
    "VALUES (new.rowid, new.id, new.title, new.summary, new.jira_key, new.tags, new.aliases); END"
)


def _norm_sql(sql):
    return " ".join((sql or "").strip().rstrip(";").split())


def is_interrupt(exc):
    return "interrupted" in str(exc).lower() or (getattr(exc, "sqlite_errorcode", 0) & 0xFF) == 9


_is_interrupt = is_interrupt


@contextmanager
def untrusted_schema(conn):
    prev = conn.execute("PRAGMA trusted_schema").fetchone()
    if prev and prev[0]:
        conn.execute("PRAGMA trusted_schema = OFF")
    try:
        yield conn
    finally:
        if prev and prev[0]:
            try:
                conn.execute("PRAGMA trusted_schema = ON")
            except sqlite3.ProgrammingError:
                pass


def _objects_by_type(conn):
    grouped = {"table": set(), "trigger": set(), "index": set(), "view": set()}
    for name, kind in conn.execute("SELECT name, type FROM sqlite_master"):
        if kind in grouped:
            grouped[kind].add(name)
    return grouped


def _all_names(by_type):
    return set().union(*by_type.values())


def fts_schema_valid(conn, api, *, by_type=None):
    if by_type is None:
        by_type = _objects_by_type(conn)
    if "entries" not in by_type["table"]:
        return False, "entries table is missing"
    if "entries_fts" not in by_type["table"]:
        return False, "entries_fts table is missing while search_backend is fts5"
    fts_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='entries_fts'"
    ).fetchone()
    if fts_row is None or _norm_sql(fts_row[0]) != EXPECTED_FTS_TABLE_SQL:
        return False, "entries_fts definition differs from the canonical schema"
    if not FTS_SHADOW_TABLES.issubset(by_type["table"]):
        return False, "entries_fts shadow tables are incomplete"
    triggers = {
        row[0]: (row[1], _norm_sql(row[2]))
        for row in conn.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger' AND name IN (?, ?, ?)",
            FTS_TRIGGERS,
        )
    }
    if any(triggers.get(name, (None, None))[0] != "entries" for name in FTS_TRIGGERS):
        return False, "entries_fts triggers are missing or bound to the wrong table"
    allowed_updates = {_norm_sql(api.FTS_UPDATE_TRIGGER_SQL), LEGACY_FTS_UPDATE_SQL}
    if (
        triggers["entries_fts_insert"][1] != EXPECTED_FTS_INSERT_SQL
        or triggers["entries_fts_delete"][1] != EXPECTED_FTS_DELETE_SQL
        or triggers["entries_fts_update"][1] not in allowed_updates
    ):
        return False, "entries_fts trigger SQL differs from supported definitions"
    return True, None


def inspect_fts(conn, search_backend, api, *, by_type=None, deadline=None):
    """Classify FTS5 health into ('absent' | 'ok' | 'drift' | 'schema_error', errors)."""
    check_errors = []
    with untrusted_schema(conn):
        if by_type is None:
            by_type = _objects_by_type(conn)
        if search_backend != "fts5":
            if "entries_fts" in by_type["table"] or any(name in by_type["trigger"] for name in FTS_TRIGGERS):
                check_errors.append("entries_fts objects exist while search_backend is scan")
                return "schema_error", check_errors
            return "absent", check_errors
        valid, reason = fts_schema_valid(conn, api, by_type=by_type)
        if not valid:
            check_errors.append(reason)
            return "schema_error", check_errors
        entries_rows = conn.execute(
            "SELECT rowid, id, title, summary, jira_key, tags, aliases FROM entries"
        ).fetchall()
        created_live_vocab = False
        try:
            with closing(sqlite3.Connection(":memory:")) as mem:
                mem.execute("PRAGMA trusted_schema = OFF")
                mem.execute("PRAGMA temp_store = MEMORY")
                mem.execute(
                    "CREATE TABLE entries(id TEXT, title TEXT, summary TEXT, jira_key TEXT, tags TEXT, aliases TEXT)"
                )
                mem.execute(
                    "CREATE VIRTUAL TABLE expected_fts USING fts5("
                    "id, title, summary, jira_key, tags, aliases, content='entries', content_rowid='rowid')"
                )
                mem.executemany(
                    "INSERT INTO entries(rowid, id, title, summary, jira_key, tags, aliases) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    entries_rows,
                )
                mem.execute("INSERT INTO expected_fts(expected_fts) VALUES('rebuild')")
                live_docs = [tuple(row) for row in conn.execute("SELECT id, sz FROM entries_fts_docsize ORDER BY id")]
                expected_docs = mem.execute("SELECT id, sz FROM expected_fts_docsize ORDER BY id").fetchall()
                if live_docs != expected_docs:
                    check_errors.append("entries_fts_docsize is out of sync with entries")
                    return "drift", check_errors
                live_total = conn.execute("SELECT block FROM entries_fts_data WHERE id = 1").fetchone()
                expected_total = mem.execute("SELECT block FROM expected_fts_data WHERE id = 1").fetchone()
                norm_total = lambda row: b"" if row is None or not any(row[0]) else bytes(row[0])
                if norm_total(live_total) != norm_total(expected_total):
                    check_errors.append("entries_fts totals record is out of sync with entries")
                    return "drift", check_errors
                try:
                    mem.execute("CREATE VIRTUAL TABLE expected_inst USING fts5vocab(expected_fts, instance)")
                    prev_qo = conn.execute("PRAGMA query_only").fetchone()[0]
                    if prev_qo:
                        conn.execute("PRAGMA query_only = OFF")
                    try:
                        conn.execute(
                            "CREATE VIRTUAL TABLE temp._richi_fts_inst USING fts5vocab(main, entries_fts, instance)"
                        )
                        created_live_vocab = True
                    finally:
                        if prev_qo:
                            conn.execute("PRAGMA query_only = ON")
                except sqlite3.OperationalError as exc:
                    if is_interrupt(exc) or errors.store_busy(exc):
                        raise
                    if "no such module: fts5vocab" in str(exc).lower():
                        with closing(sqlite3.Connection(":memory:")) as copy_mem:
                            conn.backup(copy_mem)
                            copy_mem.execute("PRAGMA trusted_schema = OFF")
                            copy_mem.execute("PRAGMA temp_store = MEMORY")
                            copy_mem.execute("INSERT INTO entries_fts(entries_fts, rank) VALUES('integrity-check', 1)")
                        return "ok", check_errors
                    raise
                sentinel = object()
                with closing(conn.execute("SELECT term, doc, col, offset FROM temp._richi_fts_inst")) as c_live, closing(
                    mem.execute("SELECT term, doc, col, offset FROM expected_inst")
                ) as c_exp:
                    for live_row, exp_row in itertools.zip_longest(map(tuple, c_live), c_exp, fillvalue=sentinel):
                        if live_row != exp_row:
                            check_errors.append("entries_fts inverted postings are out of sync with entries")
                            return "drift", check_errors
        except sqlite3.DatabaseError as exc:
            if (
                is_interrupt(exc)
                or errors.store_busy(exc)
                or isinstance(exc, sqlite3.OperationalError)
                or getattr(exc, "sqlite_errorcode", None) == 11
            ):
                raise
            check_errors.append("entries_fts check failed: " + str(exc))
            return "drift", check_errors
        finally:
            if created_live_vocab:
                conn.set_progress_handler(None, 0)
                try:
                    prev_qo = conn.execute("PRAGMA query_only").fetchone()[0]
                    if prev_qo:
                        conn.execute("PRAGMA query_only = OFF")
                    try:
                        conn.execute("DROP TABLE IF EXISTS temp._richi_fts_inst")
                    finally:
                        if prev_qo:
                            conn.execute("PRAGMA query_only = ON")
                finally:
                    if deadline is not None:
                        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    return "ok", check_errors


def _check_fts(conn, search_backend, by_type, api, errors_out, *, deadline=None):
    kind, fts_errors = inspect_fts(conn, search_backend, api, by_type=by_type, deadline=deadline)
    errors_out.extend(fts_errors)
    if kind in {"drift", "schema_error"}:
        return "error"
    return kind


def _search_core_intact(by_type, search_index):
    core_tables = {search_index.KEYS, search_index.RECORDS, search_index.DIRTY}
    entry_triggers = set(search_index._trigger_names("entries"))
    entry_filter_indexes = {"richi_search_entries_state_kind", "richi_search_entries_state_work"}
    return (
        core_tables.issubset(by_type["table"])
        and (search_index.KEYS + "_record") in by_type["index"]
        and entry_filter_indexes.issubset(by_type["index"])
        and entry_triggers.issubset(by_type["trigger"])
    )


def _search_pre_entities_migration(conn, by_type, search_index):
    """Allow `incomplete` only for a valid Schema-1 index migrated before `search-index build`."""
    if "entities" not in by_type["table"] or not _search_core_intact(by_type, search_index):
        return False
    entity_triggers = set(search_index._trigger_names("entities"))
    if entity_triggers & by_type["trigger"] or "richi_search_entities_state_kind" in by_type["index"]:
        return False
    has_entity_rows = conn.execute(
        "SELECT 1 FROM " + search_index.RECORDS + " WHERE family = 2 LIMIT 1"
    ).fetchone() or conn.execute(
        "SELECT 1 FROM " + search_index.DIRTY + " WHERE family = 'entity' LIMIT 1"
    ).fetchone()
    return not has_entity_rows


def _check_search_index(conn, by_type, errors, search_index):
    info = search_index.status(conn)
    state = info["status"]
    owned = search_index.owned_objects() & _all_names(by_type)
    if state == "absent":
        if owned:
            errors.append("search_index objects exist without version marker: " + ", ".join(sorted(owned)))
            return "error"
        return _check_annotation_index(conn, by_type, errors, search_index, base="absent")
    if state == "unsupported":
        return _check_annotation_index(conn, by_type, errors, search_index, base="unsupported")
    if state == "incomplete" and not _search_pre_entities_migration(conn, by_type, search_index):
        errors.append("search_index schema or triggers are incomplete")
        return "error"
    for table, family in search_index.TABLES.items():
        for event, tname in zip(("INSERT", "UPDATE", "DELETE"), search_index._trigger_names(table)):
            if tname in by_type["trigger"]:
                refs = ["OLD", "NEW"] if event == "UPDATE" else ["OLD" if event == "DELETE" else "NEW"]
                stmts = " ".join(
                    "UPDATE " + search_index.DIRTY + " SET reason = 'write' WHERE family = '" + family
                    + "' AND id = " + ref + ".id; INSERT INTO " + search_index.DIRTY
                    + " (family, id, reason) SELECT '" + family + "', " + ref + ".id, 'write' "
                    "WHERE NOT EXISTS (SELECT 1 FROM " + search_index.DIRTY + " WHERE family = '" + family
                    + "' AND id = " + ref + ".id);"
                    for ref in refs
                )
                cond = (
                    " WHEN " + " OR ".join("OLD." + col + " IS NOT NEW." + col for col in search_index.INDEXED_COLUMNS[table])
                    if event == "UPDATE"
                    else ""
                )
                exp_sql = _norm_sql("CREATE TRIGGER " + tname + " AFTER " + event + " ON " + table + cond + " BEGIN " + stmts + " END")
                owner = conn.execute(
                    "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND name=?", (tname,)
                ).fetchone()
                if not owner or owner[0] != table or _norm_sql(owner[1]) != exp_sql:
                    errors.append("search_index trigger {} is invalid or bound to the wrong table".format(tname))
                    return "error"
    orphan_keys = conn.execute(
        "SELECT 1 FROM " + search_index.KEYS + " k LEFT JOIN " + search_index.RECORDS
        + " r ON r.record = k.record WHERE r.record IS NULL LIMIT 1"
    ).fetchone()
    if orphan_keys:
        errors.append("search_index keys reference a missing record mapping")
        return "error"
    empty_record = conn.execute(
        "SELECT r.id FROM " + search_index.RECORDS + " r LEFT JOIN " + search_index.KEYS
        + " k ON k.record = r.record WHERE k.record IS NULL LIMIT 1"
    ).fetchone()
    if empty_record:
        errors.append("search_index record mapping has no indexed keys: " + str(empty_record[0]))
        return "error"
    allowed_record_families = (1, 2) if "entities" in by_type["table"] and state != "incomplete" else (1,)
    bad_rec_family = conn.execute(
        "SELECT 1 FROM " + search_index.RECORDS + " WHERE family NOT IN ("
        + ",".join(str(f) for f in allowed_record_families) + ") LIMIT 1"
    ).fetchone()
    if bad_rec_family:
        errors.append("search_index records table has an invalid family")
        return "error"
    invalid_family = conn.execute(
        "SELECT 1 FROM " + search_index.DIRTY
        + " WHERE family NOT IN ('entry', 'entity') OR reason NOT IN ('write', 'oversized') LIMIT 1"
    ).fetchone()
    if invalid_family:
        errors.append("search_index dirty queue has an unknown family or reason")
        return "error"
    checked_tables = {"entries": "entry"} if state == "incomplete" else search_index.TABLES
    for idx_name, (idx_table, _) in search_index.FILTER_INDEXES.items():
        if idx_table in checked_tables and idx_table in by_type["table"]:
            owner = conn.execute(
                "SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?", (idx_name,)
            ).fetchone()
            if not owner or owner[0] != idx_table:
                errors.append("search_index filter index {} is missing or bound to the wrong table".format(idx_name))
                return "error"
    for table, family in checked_tables.items():
        if table not in by_type["table"]:
            continue
        fam_num = search_index.FAMILIES[family]
        stale = conn.execute(
            "SELECT r.id FROM " + search_index.RECORDS + " r "
            "LEFT JOIN " + table + " t ON t.id = r.id "
            "LEFT JOIN " + search_index.DIRTY + " d ON d.family = ? AND d.id = r.id "
            "WHERE r.family = ? AND t.id IS NULL AND d.id IS NULL LIMIT 1",
            (family, fam_num),
        ).fetchone()
        if stale:
            errors.append("search_index retains deleted {} without dirty marker: {}".format(family, stale[0]))
            return "error"
        unindexed = conn.execute(
            "SELECT t.id FROM " + table + " t "
            "LEFT JOIN " + search_index.RECORDS + " r ON r.family = ? AND r.id = t.id "
            "LEFT JOIN " + search_index.DIRTY + " d ON d.family = ? AND d.id = t.id "
            "WHERE r.record IS NULL AND d.id IS NULL LIMIT 1",
            (fam_num, family),
        ).fetchone()
        if unindexed:
            errors.append("search_index is missing live {} without dirty marker: {}".format(family, unindexed[0]))
            return "error"
    base_state = "incomplete" if state == "incomplete" else "ok"
    return _check_annotation_index(conn, by_type, errors, search_index, base=base_state)


def _check_blob_dirty_table(conn, by_type, errors):
    blob_dirty = source_anchors.BLOB_DIRTY
    if blob_dirty not in by_type["table"]:
        return True
    if not artifact_catalog.has_artifacts(conn):
        errors.append("artifact blob dirty queue exists without an active artifact schema")
        return False
    cols = {r[1] for r in conn.execute("PRAGMA table_info(" + blob_dirty + ")")}
    if not {"sha256", "reason"}.issubset(cols):
        errors.append("artifact blob dirty queue is missing required columns")
        return False
    for (sha,) in conn.execute("SELECT sha256 FROM " + blob_dirty):
        if not isinstance(sha, str) or not HEX64.fullmatch(sha):
            errors.append("artifact blob dirty queue contains an invalid sha256")
            return False
    missing_blob = conn.execute(
        "SELECT 1 FROM " + blob_dirty + " d LEFT JOIN artifact_blobs b USING(sha256) "
        "WHERE b.sha256 IS NULL LIMIT 1"
    ).fetchone()
    if missing_blob:
        errors.append("artifact blob dirty queue references an absent catalog blob")
        return False
    return True


def _check_source_anchors(conn, by_type, errors):
    info = source_anchors.status(conn)
    state = info["status"]
    owned = source_anchors.owned_objects() & _all_names(by_type)
    if state == "absent":
        if owned:
            errors.append("source_anchors objects exist without version marker: " + ", ".join(sorted(owned)))
            return "error"
        return "absent"
    if not _check_blob_dirty_table(conn, by_type, errors):
        return "error"
    if state == "unsupported":
        return "unsupported"
    if state == "incomplete":
        errors.append("source_anchors schema or triggers are incomplete")
        return "error"
    expected_triggers = {}
    for table, family in source_anchors.TABLES.items():
        if table in by_type["table"]:
            for ev, tname in zip(("INSERT", "UPDATE", "DELETE"), source_anchors._trigger_names(table)):
                refs = ["OLD", "NEW"] if ev == "UPDATE" else ["OLD" if ev == "DELETE" else "NEW"]
                stmts = " ".join(source_anchors._dirty_upsert_sql(family, ref + ".id") for ref in refs)
                cond = " WHEN OLD.id IS NOT NEW.id OR OLD.sources IS NOT NEW.sources" if ev == "UPDATE" else ""
                expected_triggers[tname] = (
                    table,
                    _norm_sql("CREATE TRIGGER " + tname + " AFTER " + ev + " ON " + table + cond + " BEGIN " + stmts + " END"),
                )
    if artifact_catalog.has_artifacts(conn):
        expected_triggers[source_anchors.VERSION_CLOSE_TRIGGER] = (
            "artifact_versions",
            _norm_sql(
                "CREATE TRIGGER " + source_anchors.VERSION_CLOSE_TRIGGER
                + " AFTER UPDATE OF closed ON artifact_versions WHEN OLD.closed = 0 AND NEW.closed = 1 BEGIN "
                + source_anchors._dirty_upsert_sql("entity", "NEW.entity_id")
                + " END"
            ),
        )
        expected_triggers[source_anchors.BLOB_TRIGGER] = (
            "artifact_blobs",
            _norm_sql(
                "CREATE TRIGGER " + source_anchors.BLOB_TRIGGER + " AFTER INSERT ON artifact_blobs BEGIN "
                "INSERT INTO " + source_anchors.BLOB_DIRTY + " (sha256, reason) SELECT NEW.sha256, 'write' "
                "WHERE NOT EXISTS (SELECT 1 FROM " + source_anchors.BLOB_DIRTY + " WHERE sha256 = NEW.sha256); END"
            ),
        )
    for tname, (expected_table, expected_sql) in expected_triggers.items():
        owner = conn.execute(
            "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND name=?", (tname,)
        ).fetchone()
        if not owner or owner[0] != expected_table or _norm_sql(owner[1]) != expected_sql:
            errors.append("source_anchors trigger {} is invalid or bound to the wrong table".format(tname))
            return "error"
    allowed_families = (1, 2) if "entities" in by_type["table"] else (1,)
    bad_anchor_family = conn.execute(
        "SELECT 1 FROM " + source_anchors.ANCHORS + " WHERE family NOT IN ("
        + ",".join(str(f) for f in allowed_families) + ") LIMIT 1"
    ).fetchone()
    if bad_anchor_family:
        errors.append("source_anchors table has an invalid family")
        return "error"
    invalid_dirty = conn.execute(
        "SELECT 1 FROM " + source_anchors.ANCHOR_DIRTY
        + " WHERE family NOT IN ('entry', 'entity') OR reason NOT IN ('write', 'oversized') LIMIT 1"
    ).fetchone()
    if invalid_dirty:
        errors.append("source_anchors dirty queue has an unknown family or reason")
        return "error"
    for table, family in source_anchors.TABLES.items():
        if table not in by_type["table"]:
            continue
        fam_num = source_anchors.FAMILIES[family]
        stale = conn.execute(
            "SELECT a.id FROM " + source_anchors.ANCHORS + " a "
            "LEFT JOIN " + table + " t ON t.id = a.id "
            "LEFT JOIN " + source_anchors.ANCHOR_DIRTY + " d ON d.family = ? AND d.id = a.id "
            "WHERE a.family = ? AND t.id IS NULL AND d.id IS NULL LIMIT 1",
            (family, fam_num),
        ).fetchone()
        if stale:
            errors.append("source_anchors retains deleted {} without dirty marker: {}".format(family, stale[0]))
            return "error"
        actual_by_id = {}
        for rec_id, key in conn.execute(
            "SELECT a.id, a.key FROM " + source_anchors.ANCHORS + " a "
            "LEFT JOIN " + source_anchors.ANCHOR_DIRTY + " d ON d.family = ? AND d.id = a.id "
            "WHERE a.family = ? AND d.id IS NULL",
            (family, fam_num),
        ):
            actual_by_id.setdefault(rec_id, set()).add(key)
        for rec_id, raw_sources in conn.execute(
            "SELECT t.id, t.sources FROM " + table + " t "
            "LEFT JOIN " + source_anchors.ANCHOR_DIRTY + " d ON d.family = ? AND d.id = t.id "
            "WHERE d.id IS NULL",
            (family,),
        ):
            expected = source_anchors.extract_record_anchors(conn, family, rec_id, raw_sources)
            if len(expected) > source_anchors.MAX_ANCHORS_PER_RECORD:
                errors.append("source_anchors oversized {} missing dirty fallback marker: {}".format(family, rec_id))
                return "error"
            if actual_by_id.get(rec_id, set()) != expected:
                errors.append("source_anchors keys out of sync for {}:{}".format(family, rec_id))
                return "error"
    return "ok"


def _check_annotation_index(conn, by_type, errors, search_index, *, base):
    if "metadata" not in by_type["table"]:
        return base
    version_row = conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (search_index.ANNOTATION_VERSION,)
    ).fetchone()
    present = ({search_index.ANNOTATIONS} & by_type["table"]) | (set(search_index.ANNOTATION_TRIGGERS) & by_type["trigger"])
    if version_row is None:
        if present:
            errors.append("brief prefix index objects exist without version marker")
            return "error"
        return base
    if version_row[0] != "1":
        return base
    if search_index.ANNOTATIONS not in by_type["table"] or any(
        name not in by_type["trigger"] for name in search_index.ANNOTATION_TRIGGERS
    ):
        errors.append("brief prefix index schema or triggers are incomplete")
        return "error"
    family_sets = (search_index.ANNOTATION_FAMILIES, search_index.LEGACY_ANNOTATION_FAMILIES)
    events = (("INSERT", ("NEW.key",)), ("UPDATE OF key, value", ("OLD.key", "NEW.key")), ("DELETE", ("OLD.key",)))
    matched_family_set = False
    for families in family_sets:
        ok = True
        for tname, (event, references) in zip(search_index.ANNOTATION_TRIGGERS, events):
            cond = " OR ".join("{} GLOB '{}'".format(ref, pattern) for ref in references for pattern in families)
            exp_sql = _norm_sql(
                "CREATE TRIGGER {} AFTER {} ON metadata WHEN {} BEGIN DELETE FROM {} WHERE sidecar IN ({}); END".format(
                    tname, event, cond, search_index.ANNOTATIONS, ", ".join(references)
                )
            )
            owner = conn.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type='trigger' AND name=?", (tname,)
            ).fetchone()
            if not owner or owner[0] != "metadata" or _norm_sql(owner[1]) != exp_sql:
                ok = False
                break
        if ok:
            matched_family_set = True
            break
    if not matched_family_set:
        errors.append("brief prefix index trigger is invalid or bound to the wrong table")
        return "error"
    orphan = conn.execute(
        "SELECT 1 FROM " + search_index.ANNOTATIONS + " a LEFT JOIN metadata m ON m.key = a.sidecar "
        "WHERE m.key IS NULL LIMIT 1"
    ).fetchone()
    if orphan:
        errors.append("brief prefix index retains a deleted metadata sidecar")
        return "error"
    actual_prefixes = {}
    for sidecar, prefix in conn.execute("SELECT sidecar, prefix FROM " + search_index.ANNOTATIONS):
        actual_prefixes.setdefault(sidecar, set()).add(prefix)
    for sidecar, raw in conn.execute(
        "SELECT a.sidecar, m.value FROM " + search_index.ANNOTATIONS + " a "
        "JOIN metadata m ON m.key = a.sidecar WHERE a.prefix = ?",
        (search_index.ANNOTATION_COMPLETE,),
    ):
        try:
            expected_prefixes = set(search_index._annotation_prefixes(sidecar, raw))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            expected_prefixes = set()
        if not expected_prefixes or actual_prefixes.get(sidecar, set()) != expected_prefixes:
            errors.append("brief prefix index keys out of sync for " + str(sidecar))
            return "error"
    return base


def _check_semantic_questions_table(conn, expected_bytes, errors, semantic_index):
    q_cols = {row[1] for row in conn.execute("PRAGMA table_info(" + semantic_index.QUESTIONS + ")")}
    if not {"ref", "position", "text", "content_hash", "vector"}.issubset(q_cols):
        errors.append("semantic_index questions table is missing required columns")
        return False
    if expected_bytes is None:
        bad_q = conn.execute(
            "SELECT ref FROM " + semantic_index.QUESTIONS
            + " WHERE typeof(position) != 'integer' OR position < 0 OR typeof(text) != 'text' "
            "OR vector IS NOT NULL LIMIT 1"
        ).fetchone()
    else:
        bad_q = conn.execute(
            "SELECT ref FROM " + semantic_index.QUESTIONS
            + " WHERE typeof(position) != 'integer' OR position < 0 OR typeof(text) != 'text' "
            "OR (vector IS NOT NULL AND (typeof(vector) != 'blob' OR length(vector) != ?)) LIMIT 1",
            (expected_bytes,),
        ).fetchone()
    if bad_q:
        errors.append("semantic_index has a malformed question vector for " + str(bad_q[0]))
        return False
    return True


def _check_semantic_index(conn, by_type, errors, semantic_index):
    recorded = semantic_index._recorded(conn)
    has_table = semantic_index.TABLE in by_type["table"]
    has_legacy = semantic_index.LEGACY_TABLE in by_type["table"]
    if semantic_index.outdated(conn):
        return "unsupported"
    if not has_table and not has_legacy and not any(recorded.values()):
        if semantic_index.QUESTIONS in by_type["table"]:
            if not _check_semantic_questions_table(conn, None, errors, semantic_index):
                return "error"
        return "absent"
    if not has_table or not all(recorded.values()):
        errors.append("semantic_index metadata or fragment table is incomplete")
        return "error"
    try:
        dims = int(recorded["dims"])
    except (TypeError, ValueError):
        dims = 0
    if dims <= 0:
        errors.append("semantic_index dims must be a positive integer")
        return "error"
    expected_bytes = dims * 4
    cols = {row[1] for row in conn.execute("PRAGMA table_info(" + semantic_index.TABLE + ")")}
    span_sql = (
        "typeof(start) != 'integer' OR start < 0 "
        "OR (end_char IS NOT NULL AND (typeof(end_char) != 'integer' OR end_char < start))"
        if "end_char" in cols
        else "typeof(start) != 'integer' OR start < 0"
    )
    bad_frag = conn.execute(
        "SELECT ref FROM " + semantic_index.TABLE
        + " WHERE typeof(position) != 'integer' OR position < 0 OR " + span_sql
        + " OR typeof(vector) != 'blob' OR length(vector) != ? LIMIT 1",
        (expected_bytes,),
    ).fetchone()
    if bad_frag:
        errors.append("semantic_index has a malformed fragment row for " + str(bad_frag[0]))
        return "error"
    if semantic_index.QUESTIONS in by_type["table"]:
        if not _check_semantic_questions_table(conn, expected_bytes, errors, semantic_index):
            return "error"
    return "ok"


def _check_artifacts(conn, by_type, api, errors):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 6 and not artifact_catalog.is_artifact_draft(conn):
        return "absent"
    if not artifact_catalog.has_artifact_layout(conn, version):
        errors.append("artifact catalog schema or identities are incomplete")
        return "error"
    missing_blob = conn.execute(
        "SELECT 1 FROM artifact_files f LEFT JOIN artifact_blobs b USING(sha256) WHERE b.sha256 IS NULL LIMIT 1"
    ).fetchone()
    if missing_blob:
        errors.append("artifact_files references a digest missing from artifact_blobs")
        return "error"
    store = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()
    if not store or not store[0]:
        errors.append("artifact_store_uuid metadata is missing")
        return "error"
    try:
        artifact_shortlinks.validate_links(conn, store[0])
    except ArtifactError as exc:
        errors.append("artifact short links invalid: " + str(exc))
        return "error"
    return "ok"


def verify(conn, search_backend, api, *, deadline=None, search_index=None, semantic_index=None):
    with untrusted_schema(conn):
        by_type = _objects_by_type(conn)
        check_errors = []
        report = {
            "entries_fts": _check_fts(conn, search_backend, by_type, api, check_errors, deadline=deadline),
            "search_index": _check_search_index(conn, by_type, check_errors, search_index),
            "source_anchors": _check_source_anchors(conn, by_type, check_errors),
            "semantic_index": _check_semantic_index(conn, by_type, check_errors, semantic_index),
            "artifact_catalog": _check_artifacts(conn, by_type, api, check_errors),
        }
        return report, check_errors
