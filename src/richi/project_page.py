"""Project overview and scoped knowledge projections for the local map."""

from contextlib import closing
import hashlib
import os
import re
import shlex
import sqlite3
from urllib.parse import parse_qs

from . import artifact_catalog, artifact_objects, artifact_shortlinks, artifact_workspace, graph, memory, recall, scenario_tasks, tool_catalog, tracker
from .errors import ArtifactError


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


def annotate_artifact_sources(conn, sources, project, schema):
    """Only an existing citation in this workspace can leave the selected project."""
    if not project or schema < 6:
        return
    citations = [source for source in sources if source["reference"].startswith(("richi://artifact/", "ra:"))]
    if not citations:
        return
    store = artifact_workspace.metadata(conn, "artifact_store_uuid")
    for source in citations:
        try:
            uri = artifact_shortlinks.expand(conn, source["reference"])
            entity, uid, path = artifact_objects.parse(uri, store)
        except ArtifactError:
            continue
        row = conn.execute("""
            SELECT EXISTS (SELECT 1 FROM artifact_projects p WHERE p.entity_id=v.entity_id AND p.project_id=:project)
            FROM artifact_versions v LEFT JOIN artifact_files f
              ON f.entity_id=v.entity_id AND f.version_uid=v.version_uid AND f.path=:path
            WHERE v.entity_id=:entity AND v.version_uid=:uid AND v.closed=1
              AND (:path IS NULL OR f.path IS NOT NULL) AND (:sha IS NULL OR f.sha256=:sha)
        """, dict(project=project, entity=entity, uid=uid, path=path, sha=source.get("sha256"))).fetchone()
        if row is not None:
            source["in_project"] = bool(row[0])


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
    annotate_artifact_sources(conn, meta["sources"], project, version)
    visible_tasks = {row["ref"][6:]: row for row in result["items"] if row["kind"] == "task"}
    if version >= 5 and visible_tasks:
        marks = ",".join("?" for _ in visible_tasks)
        for task_id, stage in conn.execute(
                "SELECT task_id, stage FROM tracker_board WHERE task_id IN (" + marks + ")", tuple(visible_tasks)):
            visible_tasks[task_id]["board_stage"] = stage
    if view == "overview":
        if version >= 6:
            filters = dict(project=project, task=None, role=None, id=None, kind=None, all=False)
            sql, params = artifact_catalog.count_sql(filters)
            result["artifact_count"] = conn.execute(sql, params).fetchone()[0]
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


def handle_tracker_http(database, store, workspace, settings, *, query=None, body=None, card=False,
                        board=False, project_page=False, edit_key=None, require_edit_key=None):
    """Execute a loopback `/api/tracker*` or `/api/project` request and return `(status, payload)` or `None`."""
    reading = query is not None
    board_stages = ("planned", "in_progress", "done")
    if reading:
        try:
            allowed = {"ref", "project", "thought"} if card else {"project", "view", "query", "limit", "offset", "task_id", "source_ref"}
            if project_page:
                allowed = {"project", "view", "query", "limit", "offset", "category", "kind", "hypothesis"}
            if board:
                allowed = {"project", "query", "limit", *(stage + "_offset" for stage in board_stages)}
            fields = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                              max_num_fields=len(allowed)) if query else {}
            if (card and "ref" not in fields) or (project_page and "project" not in fields) or fields.keys() - allowed or any(
                    len(values) != 1 for values in fields.values()):
                raise ValueError
            params = {key: values[0] for key, values in fields.items()}
            for key in params:
                if key in {"limit", "offset"} or key.endswith("_offset"):
                    params[key] = int(params[key])
        except ValueError:
            return 400, {"error": "Invalid tracker list parameters", "code": "invalid_request"}
        editing = edit_key()
        if editing is None:
            return None
    else:
        if not require_edit_key():
            return None
        if not isinstance(body, dict) or not isinstance(body.get("action"), str):
            return 400, {"error": "Expected a tracker command", "code": "invalid_request"}
        params = dict(body)
        action = params.pop("action")
        if "actor" in params:
            return 400, {"error": "The map supplies the current actor", "code": "invalid_request"}
        if action in {"claim", "release", "finish", "requeue"}:
            params["actor"] = "human:local"
    try:
        experiment = params.pop("experiment", None) if not reading and action == "finish" else None
        task_files = review_error = None
        if experiment is not None:
            from . import sanitizer_tasks
            if settings is None or not isinstance(experiment, str) or not re.fullmatch(r"[a-f0-9]{32}", experiment):
                return 400, {"error": "Invalid experiment ID", "code": "invalid_request"}
            _, task_files, review_error = sanitizer_tasks.finish_review(
                settings, experiment, params.get("project"), timeout=8)
        with closing(memory.connect_workspace(database, readonly=reading)) as conn, memory.transaction(conn, write=not reading):
            memory.backend(conn)
            if reading:
                if (project_page or card) and conn.execute("PRAGMA user_version").fetchone()[0] < 2:
                    raise tracker.MigrationRequired("Project and node pages require a store with graph support")
                if project_page:
                    payload = read(conn, **params)
                elif card:
                    ref = graph.ref(params["ref"], memory)
                    scope = params.get("project")
                    if scope is not None:
                        memory.require_project(conn, memory.identifier(scope, "project"))
                    if graph.node_state(conn, ref) is None:
                        raise memory.NotFoundError("Unknown graph node: " + ref)
                    record = graph.node(conn, ref, memory, counts_only=True)
                    if scope is not None and record["node_type"] == "entity":
                        record["project_ids"] = recall.entity_projects(conn, ref, record["kind"], ["confirmed"])
                    if scope is not None and scope not in record["project_ids"]:
                        raise memory.NotFoundError("No such node in this project: " + ref)
                    payload = {"card": record, "memberships": []}
                    schema = conn.execute("PRAGMA user_version").fetchone()[0]
                    annotate_artifact_sources(conn, record["sources"], scope, schema)
                    if record["node_type"] == "entry" and schema >= 4 and not graph.is_artifact_draft(conn):
                        membership = conn.execute(
                            "SELECT entry_id AS id, project_id, role, state, source_ref, task_id FROM tracker_items "
                            "WHERE entry_id = ? AND (? IS NULL OR project_id = ?) ORDER BY project_id",
                            (record["native_id"], scope, scope))
                        payload["memberships"] = [dict(row) for row in membership]
                        annotate(conn, payload["memberships"], scope)
                        payload["history"] = tracker.history(conn, record["native_id"], project=scope, limit=20)
                        if record["kind"] == "task" and schema >= 5:
                            payload["board"] = tracker.board_card(conn, record["native_id"])
                        if record["kind"] == "task":
                            payload["stickers"] = tracker.list_items(conn, scope, "all", source_ref=ref, limit=5)
                            if not scenario_tasks.is_scenario_run_tags(record.get("tags")):
                                runs_bundle = scenario_tasks.runs_for_task(conn, record["native_id"], project_id=scope)
                                payload["scenario_runs"] = runs_bundle["runs"]
                                payload["scenario_runs_total"] = runs_bundle["total"]
                            if params.get("thought"):
                                thought = memory.identifier(params["thought"], "thought")
                                row = conn.execute("""
                                    SELECT e.id, e.title, i.project_id AS project, i.task_id
                                    FROM tracker_items i JOIN entries e ON e.id=i.entry_id
                                    WHERE i.entry_id=? AND i.role='todo' AND i.source_ref=?
                                    AND (? IS NULL OR i.project_id=?)""", (thought, ref, scope, scope)).fetchone()
                                if row:
                                    payload["stickers"]["focused"] = dict(row)
                elif board:
                    columns = {}
                    for stage in board_stages:
                        columns[stage] = tracker.list_items(conn, project=params.get("project"), view=stage,
                            query=params.get("query"), limit=params.get("limit", 15), offset=params.get(stage + "_offset", 0))
                    scope = params.get("project")
                    queued = tracker.list_items(conn, scope, "backlog", query=params.get("query"),
                                                limit=2, unselected=True)
                    for page in (*columns.values(), queued):
                        annotate(conn, page["items"], scope)
                    scenario_tasks.annotate_tracker_tasks(
                        conn, [it for page in (*columns.values(), queued) for it in page["items"]], project=scope
                    )
                    payload = {"columns": columns, "queue": queued}
                else:
                    payload = tracker.list_items(conn, **params)
                    annotate(conn, payload["items"], params.get("project"))
                    scenario_tasks.annotate_tracker_tasks(conn, payload["items"], project=params.get("project"))
                payload.update(editing=editing, workspace=workspace,
                               board_available=conn.execute("PRAGMA user_version").fetchone()[0] >= 5,
                               store_id=hashlib.sha256(os.fsencode(database)).hexdigest()[:24],
                               projects=[dict(row) for row in conn.execute(
                                   "SELECT id,name FROM projects ORDER BY name COLLATE NOCASE,id")])
            else:
                if not require_edit_key():
                    return None
                payload = tracker.command(conn, action, params, experiment=experiment,
                                          task_files=task_files, review_error=review_error)
    except memory.MemoryError as exc:
        code = exc.code or "invalid_request"
        status = {"not_found": 404, "conflict": 409, "migration_required": 409}.get(code, 400)
        problem = {"error": str(exc), "code": code}
        if code == "conflict":
            details = getattr(exc, "details", {}) or {}
            for key in ("task_id", "board_stage", "owner", "revision"):
                if key in details:
                    problem[key] = details[key]
        if code == "migration_required":
            problem["migration_command"] = shlex.join(["richi", *store, "migrate"])
        return status, problem
    except (sqlite3.Error, OSError) as exc:
        busy = memory._store_busy(exc)
        return 503, {"error": "The store is busy" if busy else "The store is unavailable",
                     "code": "busy" if busy else "unavailable"}
    return 200, payload
