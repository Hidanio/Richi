"""Project overview and scoped knowledge projections for the local map."""

from . import graph, memory, tool_catalog, tracker


CATEGORIES = ("materials", "concepts", "tools")
KINDS = memory.KINDS | {"concept", "tool"}
# Both lists and counts use the same membership rules. A tool can belong to a
# project through documented use in a confirmed entry as well as direct use.
_CATALOG = """
    SELECT 'materials' AS category, 'entry:' || e.id AS ref, e.title, e.summary,
           e.kind, e.knowledge_state, e.updated_at, e.work_state
    FROM entry_projects p JOIN entries e ON e.id = p.entry_id
    WHERE p.project_id = :project
      AND NOT (e.kind = 'task' AND (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run') ELSE 0 END))
    UNION ALL
    SELECT CASE e.kind WHEN 'concept' THEN 'concepts' ELSE 'tools' END,
           'entity:' || e.id, e.title, e.summary, e.kind, e.knowledge_state, e.updated_at, NULL
    FROM entities e WHERE
        (e.kind = 'concept' AND EXISTS (
            SELECT 1 FROM graph_edges g WHERE g.from_ref = 'entity:' || e.id
            AND g.to_ref = 'project:' || :project AND g.kind = 'used_in'
            AND g.knowledge_state = 'confirmed' AND json_array_length(g.sources) > 0))
        OR (e.kind = 'tool' AND :project IN (""" + tool_catalog.project_scope_sql("'entity:' || e.id") + """))
"""


def read(conn, project, view="overview", category="all", kind="", hypothesis="0",
         query="", limit=25, offset=0):
    project = memory.identifier(project, "project")
    if graph.node_state(conn, "project:" + project) is None:
        raise memory.NotFoundError("Unknown project: " + project)
    meta = graph.node(conn, "project:" + project, memory)
    tracker._check_page(limit, offset)
    if (view not in {"overview", "knowledge"} or category not in ("all", *CATEGORIES)
            or kind and kind not in KINDS or hypothesis not in ("0", "1") or len(query) > 500):
        raise memory.MemoryError("Invalid project catalog filter")
    params = {"project": project, "limit": limit + 1, "offset": offset}
    filters = ["knowledge_state <> 'superseded'"]
    if hypothesis == "1":
        filters.append("knowledge_state = 'hypothesis'")
    for key, value in (("category", category if category != "all" else ""), ("kind", kind)):
        if value:
            filters.append(key + " = :" + key)
            params[key] = value
    if query:
        conn.create_function("project_fold", 1, str.casefold)
        filters.append("instr(project_fold(title || ' ' || summary || ' ' || ref), :needle) > 0")
        params["needle"] = query.casefold()
    source = " FROM (" + _CATALOG + ") WHERE " + " AND ".join(filters)
    counts = dict.fromkeys(CATEGORIES, 0)
    counts.update(dict(conn.execute("SELECT category, count(*)" + source + " GROUP BY category", params)))
    rows = conn.execute("SELECT ref, title, kind, knowledge_state, work_state, substr(summary, 1, 240) AS summary"
                        + source + " ORDER BY updated_at DESC, ref LIMIT :limit OFFSET :offset", params)
    result = dict(tracker._page([dict(row) for row in rows], limit, offset), project_card=meta, counts=counts)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    visible_tasks = {row["ref"][6:]: row for row in result["items"] if row["kind"] == "task"}
    if version >= 5 and visible_tasks:
        marks = ",".join("?" for _ in visible_tasks)
        for task_id, stage in conn.execute(
                "SELECT task_id, stage FROM tracker_board WHERE task_id IN (" + marks + ")", tuple(visible_tasks)):
            visible_tasks[task_id]["board_stage"] = stage
    if view == "overview":
        if version >= 4 and not graph.is_artifact_draft(conn):
            tracker._require_schema(conn, board=version >= 5)
            board_join = "LEFT JOIN tracker_board b ON b.task_id = i.entry_id" if version >= 5 else ""
            waiting = "(b.task_id IS NULL AND (e.work_state IS NULL OR e.work_state='planned')) OR b.stage='planned'" if version >= 5 else "e.work_state IS NULL OR e.work_state='planned'"
            board_count = "count(b.task_id)" if version >= 5 else "NULL"
            row = conn.execute("""
                SELECT count(CASE WHEN i.role='todo' AND i.state='open' THEN 1 END) AS todos,
                       count(CASE WHEN i.role='task' AND (""" + waiting + """) THEN 1 END) AS backlog,
                       """ + board_count + """ AS board
                FROM tracker_items i JOIN entries e ON e.id=i.entry_id """ + board_join + """
                WHERE i.project_id=?
                  AND NOT (e.kind='task' AND (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value='scenario-run') ELSE 0 END))""", (project,)).fetchone()
            result["work"] = dict(row)
    return result


def annotate(conn, items, project=None):
    """Decorate one bounded web page of tracker rows without exposing claim receipts."""
    if not items:
        return
    refs = ["entry:" + item["id"] for item in items if item["role"] == "task"]
    if refs:
        marks = ",".join("?" for _ in refs)
        sql = "SELECT source_ref, count(*) FROM tracker_items WHERE role='todo' AND source_ref IN (" + marks + ")"
        if project is not None:
            sql += " AND project_id=?"
            refs.append(project)
        counts = dict(conn.execute(sql + " GROUP BY source_ref", refs))
        for item in items:
            item["thought_count"] = counts.get("entry:" + item["id"], 0)
    sources = {r["source_ref"][6:] for r in items if (r.get("source_ref") or "").startswith("entry:")}
    if sources:
        marks = ",".join("?" for _ in sources)
        board = conn.execute("PRAGMA user_version").fetchone()[0] >= 5
        fields = "b.stage, b.owner" if board else "NULL AS stage, NULL AS owner"
        join = "LEFT JOIN tracker_board b ON b.task_id=e.id" if board else ""
        rows = conn.execute(
            "SELECT e.id, e.title, e.kind, e.work_state, " + fields +
            ", EXISTS (SELECT 1 FROM entry_projects ep WHERE ep.entry_id=e.id AND ep.project_id=?) AS in_project "
            "FROM entries e " + join + " WHERE e.id IN (" + marks + ")", (project, *sources))
        lookup = {row["id"]: row for row in rows}
        for item in items:
            ref = item.get("source_ref") or ""
            source = lookup.get(ref[6:]) if ref.startswith("entry:") else None
            if source:
                item.update(source_title=source["title"], source_kind=source["kind"],
                            source_stage=source["stage"] or source["work_state"],
                            source_owner=source["owner"], source_in_project=bool(source["in_project"]))
