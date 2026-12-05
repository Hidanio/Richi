"""Read-only consistency checks for external-content FTS5 and derived indexes.

Runs inside the caller's read snapshot (`mode=ro`, `query_only=ON`) without
modifying the workspace database or opening its file a second time.
"""

from contextlib import closing
import re
import sqlite3

from . import artifact_shortlinks, search_index, semantic_index, source_anchors


FTS_TRIGGERS = ("entries_fts_insert", "entries_fts_delete", "entries_fts_update")
HEX64 = re.compile(r"[0-9a-f]{64}")


def _objects_by_type(conn):
    grouped = {"table": set(), "trigger": set(), "index": set(), "view": set()}
    for name, kind in conn.execute("SELECT name, type FROM sqlite_master"):
        if kind in grouped:
            grouped[kind].add(name)
    return grouped


def _all_names(by_type):
    return set().union(*by_type.values())


def _bm25_matches(conn, mem, expr):
    actual = conn.execute(
        "SELECT rowid, bm25(entries_fts, 1, 1, 1, 1, 1, 1) FROM entries_fts WHERE entries_fts MATCH ? ORDER BY rowid",
        (expr,),
    ).fetchall()
    expected = mem.execute(
        "SELECT rowid, bm25(expected_fts, 1, 1, 1, 1, 1, 1) FROM expected_fts WHERE expected_fts MATCH ? ORDER BY rowid",
        (expr,),
    ).fetchall()
    return len(actual) == len(expected) and all(
        ra == rb and abs(sa - sb) <= 1e-12 * max(1.0, abs(sb))
        for (ra, sa), (rb, sb) in zip(actual, expected)
    )


def _check_fts(conn, search_backend, by_type, errors):
    if search_backend != "fts5":
        if "entries_fts" in by_type["table"] or any(name in by_type["trigger"] for name in FTS_TRIGGERS):
            errors.append("entries_fts objects exist while search_backend is scan")
        return "absent"
    if "entries_fts" not in by_type["table"]:
        errors.append("entries_fts table is missing while search_backend is fts5")
        return "error"
    triggers = {
        row[0]: row[1]
        for row in conn.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND name IN (?, ?, ?)",
            FTS_TRIGGERS,
        )
    }
    if any(triggers.get(name) != "entries" for name in FTS_TRIGGERS):
        errors.append("entries_fts triggers are missing or bound to the wrong table")
        return "error"
    try:
        with closing(sqlite3.Connection(":memory:")) as mem:
            mem.execute("CREATE TABLE entries(id TEXT, title TEXT, summary TEXT, jira_key TEXT, tags TEXT, aliases TEXT)")
            mem.execute(
                "CREATE VIRTUAL TABLE expected_fts USING fts5("
                "id, title, summary, jira_key, tags, aliases, content='entries', content_rowid='rowid')"
            )
            mem.executemany(
                "INSERT INTO entries(rowid, id, title, summary, jira_key, tags, aliases) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                conn.execute("SELECT rowid, id, title, summary, jira_key, tags, aliases FROM entries"),
            )
            mem.execute("INSERT INTO expected_fts(expected_fts) VALUES('rebuild')")
            live_docs = [tuple(row) for row in conn.execute("SELECT id, sz FROM entries_fts_docsize ORDER BY id")]
            expected_docs = mem.execute("SELECT id, sz FROM expected_fts_docsize ORDER BY id").fetchall()
            if live_docs != expected_docs:
                errors.append("entries_fts_docsize is out of sync with entries")
                return "error"
            live_total = conn.execute("SELECT block FROM entries_fts_data WHERE id = 1").fetchone()
            expected_total = mem.execute("SELECT block FROM expected_fts_data WHERE id = 1").fetchone()
            norm_total = lambda row: b"" if row is None or not any(row[0]) else bytes(row[0])
            if norm_total(live_total) != norm_total(expected_total):
                errors.append("entries_fts totals record is out of sync with entries")
                return "error"
            try:
                mem.execute("CREATE VIRTUAL TABLE expected_inst USING fts5vocab(expected_fts, instance)")
            except sqlite3.OperationalError as exc:
                if "no such module: fts5vocab" in str(exc).lower():
                    return "ok"
                raise
            terms, firsts, bigrams = set(), set(), set()
            prev_dc, prev_term = None, None
            for doc, col, term, off in mem.execute(
                "SELECT doc, col, term, offset FROM expected_inst ORDER BY doc, col, offset"
            ):
                terms.add((col, term))
                dc = (doc, col)
                if off == 0:
                    firsts.add((col, term))
                if dc == prev_dc:
                    bigrams.add((col, prev_term, term))
                prev_dc, prev_term = dc, term
            for col, term in sorted(terms):
                escaped = '"' + term.replace('"', '""') + '"'
                if not _bm25_matches(conn, mem, col + " : " + escaped):
                    errors.append("entries_fts postings differ for {}:{}".format(col, term))
                    return "error"
            for col, term in sorted(firsts):
                expr = col + ' : ^ "' + term.replace('"', '""') + '"'
                actual_first = [
                    r[0] for r in conn.execute("SELECT rowid FROM entries_fts WHERE entries_fts MATCH ? ORDER BY rowid", (expr,))
                ]
                expected_first = [
                    r[0] for r in mem.execute("SELECT rowid FROM expected_fts WHERE expected_fts MATCH ? ORDER BY rowid", (expr,))
                ]
                if actual_first != expected_first:
                    errors.append("entries_fts postings differ for first token {}:{}".format(col, term))
                    return "error"
            for col, t1, t2 in sorted(bigrams):
                phrase_expr = col + ' : "' + t1.replace('"', '""') + " " + t2.replace('"', '""') + '"'
                if not _bm25_matches(conn, mem, phrase_expr):
                    errors.append("entries_fts postings differ for phrase {}:{} {}".format(col, t1, t2))
                    return "error"
    except sqlite3.DatabaseError as exc:
        errors.append("entries_fts check failed: " + str(exc))
        return "error"
    return "ok"


def _search_core_intact(by_type):
    core_tables = {search_index.KEYS, search_index.RECORDS, search_index.DIRTY}
    entry_triggers = set(search_index._trigger_names("entries"))
    return (
        core_tables.issubset(by_type["table"])
        and (search_index.KEYS + "_record") in by_type["index"]
        and entry_triggers.issubset(by_type["trigger"])
    )


def _check_search_index(conn, by_type, errors):
    info = search_index.status(conn)
    state = info["status"]
    owned = search_index.owned_objects() & _all_names(by_type)
    if state == "absent":
        if owned:
            errors.append("search_index objects exist without version marker: " + ", ".join(sorted(owned)))
            return "error"
        return _check_annotation_index(conn, by_type, errors, base="absent")
    if state == "unsupported":
        return _check_annotation_index(conn, by_type, errors, base="unsupported")
    if state == "incomplete" and not _search_core_intact(by_type):
        errors.append("search_index schema or triggers are incomplete")
        return "error"
    orphan_keys = conn.execute(
        "SELECT 1 FROM " + search_index.KEYS + " k LEFT JOIN " + search_index.RECORDS
        + " r ON r.record = k.record WHERE r.record IS NULL LIMIT 1"
    ).fetchone()
    if orphan_keys:
        errors.append("search_index keys reference a missing record mapping")
        return "error"
    invalid_family = conn.execute(
        "SELECT 1 FROM " + search_index.DIRTY + " WHERE family NOT IN ('entry', 'entity') LIMIT 1"
    ).fetchone()
    if invalid_family:
        errors.append("search_index dirty queue has an unknown family")
        return "error"
    for table, family in search_index.TABLES.items():
        if table not in by_type["table"]:
            continue
        stale = conn.execute(
            "SELECT r.id FROM " + search_index.RECORDS + " r "
            "LEFT JOIN " + table + " t ON t.id = r.id "
            "LEFT JOIN " + search_index.DIRTY + " d ON d.family = ? AND d.id = r.id "
            "WHERE r.family = ? AND t.id IS NULL AND d.id IS NULL LIMIT 1",
            (family, search_index.FAMILIES[family]),
        ).fetchone()
        if stale:
            errors.append("search_index retains deleted {} without dirty marker: {}".format(family, stale[0]))
            return "error"
    base_state = "incomplete" if state == "incomplete" else "ok"
    return _check_annotation_index(conn, by_type, errors, base=base_state)


def _anchor_core_intact(by_type):
    core_tables = {source_anchors.ANCHORS, source_anchors.ANCHOR_DIRTY}
    entry_triggers = set(source_anchors._trigger_names("entries"))
    return (
        core_tables.issubset(by_type["table"])
        and source_anchors.ANCHORS_RECORD in by_type["index"]
        and entry_triggers.issubset(by_type["trigger"])
    )


def _check_blob_dirty_table(conn, by_type, errors):
    blob_dirty = source_anchors.BLOB_DIRTY
    if blob_dirty not in by_type["table"]:
        return True
    for (sha,) in conn.execute("SELECT sha256 FROM " + blob_dirty):
        if not isinstance(sha, str) or not HEX64.fullmatch(sha):
            errors.append("artifact blob dirty queue contains an invalid sha256")
            return False
    if "artifact_blobs" in by_type["table"]:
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
    if state == "incomplete" and not _anchor_core_intact(by_type):
        errors.append("source_anchors schema or triggers are incomplete")
        return "error"
    invalid_dirty = conn.execute(
        "SELECT 1 FROM " + source_anchors.ANCHOR_DIRTY + " WHERE family NOT IN ('entry', 'entity') LIMIT 1"
    ).fetchone()
    if invalid_dirty:
        errors.append("source_anchors dirty queue has an unknown family")
        return "error"
    for table, family in source_anchors.TABLES.items():
        if table not in by_type["table"]:
            continue
        stale = conn.execute(
            "SELECT a.id FROM " + source_anchors.ANCHORS + " a "
            "LEFT JOIN " + table + " t ON t.id = a.id "
            "LEFT JOIN " + source_anchors.ANCHOR_DIRTY + " d ON d.family = ? AND d.id = a.id "
            "WHERE a.family = ? AND t.id IS NULL AND d.id IS NULL LIMIT 1",
            (family, source_anchors.FAMILIES[family]),
        ).fetchone()
        if stale:
            errors.append("source_anchors retains deleted {} without dirty marker: {}".format(family, stale[0]))
            return "error"
    return "incomplete" if state == "incomplete" else "ok"


def _check_annotation_index(conn, by_type, errors, *, base):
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
    orphan = conn.execute(
        "SELECT 1 FROM " + search_index.ANNOTATIONS + " a LEFT JOIN metadata m ON m.key = a.sidecar "
        "WHERE m.key IS NULL LIMIT 1"
    ).fetchone()
    if orphan:
        errors.append("brief prefix index retains a deleted metadata sidecar")
        return "error"
    return base


def _check_semantic_index(conn, by_type, errors):
    recorded = semantic_index._recorded(conn)
    has_table = semantic_index.TABLE in by_type["table"]
    has_legacy = semantic_index.LEGACY_TABLE in by_type["table"]
    if not has_table and not has_legacy and not any(recorded.values()):
        return "absent"
    if semantic_index.outdated(conn):
        return "unsupported"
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
    span_sql = "start < 0 OR end_char < start" if "end_char" in cols else "start < 0"
    bad_frag = conn.execute(
        "SELECT ref FROM " + semantic_index.TABLE
        + " WHERE position < 0 OR " + span_sql + " OR typeof(vector) != 'blob' OR length(vector) != ? LIMIT 1",
        (expected_bytes,),
    ).fetchone()
    if bad_frag:
        errors.append("semantic_index has a malformed fragment row for " + str(bad_frag[0]))
        return "error"
    if semantic_index.QUESTIONS in by_type["table"]:
        bad_q = conn.execute(
            "SELECT ref FROM " + semantic_index.QUESTIONS
            + " WHERE position < 0 OR (vector IS NOT NULL AND (typeof(vector) != 'blob' OR length(vector) != ?)) LIMIT 1",
            (expected_bytes,),
        ).fetchone()
        if bad_q:
            errors.append("semantic_index has a malformed question vector for " + str(bad_q[0]))
            return "error"
    return "ok"


def _check_artifacts(conn, by_type, api, errors):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 6 and not api.graph.is_artifact_draft(conn):
        return "absent"
    if "artifact_files" not in by_type["table"] or "artifact_blobs" not in by_type["table"]:
        errors.append("artifact catalog tables are missing")
        return "error"
    missing_blob = conn.execute(
        "SELECT 1 FROM artifact_files f LEFT JOIN artifact_blobs b USING(sha256) WHERE b.sha256 IS NULL LIMIT 1"
    ).fetchone()
    if missing_blob:
        errors.append("artifact_files references a digest missing from artifact_blobs")
        return "error"
    if version >= 7:
        store = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()
        if not store or not store[0]:
            errors.append("artifact_store_uuid metadata is missing")
            return "error"
        try:
            artifact_shortlinks.validate_links(conn, store[0])
        except Exception as exc:
            errors.append("artifact short links invalid: " + str(exc))
            return "error"
    return "ok"


def verify(conn, search_backend, api):
    by_type = _objects_by_type(conn)
    errors = []
    report = {
        "entries_fts": _check_fts(conn, search_backend, by_type, errors),
        "search_index": _check_search_index(conn, by_type, errors),
        "source_anchors": _check_source_anchors(conn, by_type, errors),
        "semantic_index": _check_semantic_index(conn, by_type, errors),
        "artifact_catalog": _check_artifacts(conn, by_type, api, errors),
    }
    return report, errors
