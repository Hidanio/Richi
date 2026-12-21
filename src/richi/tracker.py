"""Project to-dos and backlog commands on canonical entries and their graph."""

import hashlib
import json
from urllib.parse import urlsplit
import uuid

from . import graph, memory, task_rules, tracker_board


ACTIONS = {
    # The first tuple is required. The second holds optional arguments.
    "capture": (("text",), ("source",)),
    "add": (("text", "outcome"), ()),
    "promote": (("todo_id",), ("outcome", "task_id")),
    "defer": (("todo_id",), ()),
    "restore": (("todo_id",), ()),
    **tracker_board.ACTIONS,
}
TEXT_LIMITS = {"text": 2000, "outcome": 8000, "source": 2048, "result": 8000}
VIEWS = {"todos", "deferred", "promoted", "backlog", "tasks", "all", *tracker_board.STAGES}
TODO_VIEWS = {"todos": "open", "deferred": "deferred", "promoted": "promoted"}
PUBLIC_EVENT_FIELDS = {"action", "project", "id", "task_id", "todo_id", "status", "recorded_at",
                       "board_stage", "owner", "revision", "result", "actor", "experiment", "task_files"}


class TrackerConflict(memory.MemoryError):
    code = "conflict"


class AlreadyPromoted(TrackerConflict):
    def __init__(self, task_id):
        super().__init__("To-do already links to task " + task_id)
        self.details = {"task_id": task_id}


class MigrationRequired(memory.MemoryError):
    code = "migration_required"


def _require_schema(conn, board=False):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 4:
        if memory.graph.is_artifact_draft(conn):
            raise MigrationRequired("Run 'richi migrate' to add the project tracker to this artifact store")
        memory.require_tracker_v4(conn)
    minimum = 5 if board else 4
    if version < minimum:
        raise MigrationRequired("This tracker operation requires schema {}. Run 'richi migrate' to back up and upgrade this store.".format(minimum))
    if version not in memory.SUPPORTED_VERSIONS:
        raise memory.MemoryError("Unsupported storage schema: " + str(version))
    return version


def board_card(conn, task_id, project=None):
    _require_schema(conn, board=True)
    return tracker_board.card(conn, task_id, project)


def board_rules(conn, workspace, project, task_id, actor, action, *, claim_id=None, **options):
    _require_schema(conn, board=True)
    if project is None:
        raise memory.MemoryError("Select the task's project with --project or --project-path")
    project = memory.identifier(project, "project")
    board = tracker_board.assignment(conn, memory.identifier(task_id, "task_id"), project)
    owned = tracker_board.owns_claim(board, actor, claim_id)
    return task_rules.run(conn, memory, workspace, project, board, actor, owned, action, **options)


def _text(value, field, maximum):
    value = memory.string(value, field).strip()
    if len(value) > maximum:
        raise memory.MemoryError("{} must be at most {} characters".format(field, maximum))
    return value


def _params(action, params):
    if not isinstance(action, str) or action not in ACTIONS or not isinstance(params, dict):
        raise memory.MemoryError("Expected a tracker action and an object of arguments")
    required, optional = ACTIONS[action]
    fields = ("project", "request_id") + required
    memory.fields(params, fields + optional)
    values = {}
    for field in fields + tuple(key for key in optional if params.get(key) is not None):
        value = params.get(field)
        if field in TEXT_LIMITS:
            values[field] = _text(value, field, TEXT_LIMITS[field])
        elif field == "checkpoint_skip":
            from . import checkpoints
            values[field] = checkpoints.skip_reason(value)
        elif field == "revision":
            if type(value) is not int or not 1 <= value < 2**63:
                raise memory.MemoryError("revision must be a positive SQLite integer")
            values[field] = value
        elif field == "actor":
            if value != "human:local":
                if not isinstance(value, str) or not value.startswith("chat:"):
                    raise memory.MemoryError("Expected a chat actor or the local user")
                memory.identifier(value[5:], "chat ID")
            values[field] = value
        else:
            values[field] = memory.identifier(value, field)
    if action == "promote" and ("outcome" in values) == ("task_id" in values):
        raise memory.MemoryError("Promote requires exactly one of outcome and task_id")
    return values


def _graph_source(conn, source):
    """Validate an explicit origin without contacting an external service."""
    if source.startswith(("entry:", "entity:", "project:")):
        graph.require_node(conn, source, memory)
        return True
    try:
        url = urlsplit(source)
        hostname = url.hostname
        url.port  # Reject malformed ports before persisting the reference.
    except ValueError:
        hostname = None
    if not hostname or url.scheme not in {"http", "https"} or "\\" in source or any(
            ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in source):
        raise memory.MemoryError("Source must be an existing graph reference or an HTTP(S) URL")
    return False


def _create(conn, project, role, text, summary, source=None):
    entry_id = role + ":" + uuid.uuid4().hex
    memory.entry_put(conn, {"id": entry_id, "kind": "note" if role == "todo" else "task",
                            "title": text, "summary": summary, "project_ids": [project],
                            "knowledge_state": "hypothesis", "expected_updated_at": None,
                            "sources": [{"reference": source}] if source else []})
    conn.execute("INSERT INTO tracker_items(project_id, entry_id, role, state, source_ref) VALUES (?, ?, ?, ?, ?)",
                 (project, entry_id, role, "open" if role == "todo" else "backlog", source))
    return entry_id


def _edge(conn, kind, entry_id, to_ref, evidence_ref):
    edge_id = "tracker-link:" + uuid.uuid4().hex
    graph.put(conn, {"id": edge_id, "kind": kind,
                     "from_ref": "entry:" + entry_id, "to_ref": to_ref,
                     "sources": [{"reference": evidence_ref}], "knowledge_state": "confirmed",
                     "expected_updated_at": None}, "edge", memory)
    conn.execute("INSERT INTO tracker_links(edge_id) VALUES (?)", (edge_id,))


def _promote(conn, todo, params):
    todo_id, project = todo["entry_id"], todo["project_id"]
    target = params.get("task_id")
    if todo["state"] == "promoted":
        if target and target != todo["task_id"]:
            raise AlreadyPromoted(todo["task_id"])
        return {"id": todo["task_id"], "todo_id": todo_id, "task_id": todo["task_id"], "status": "already_promoted"}

    if target:
        task = conn.execute("""SELECT e.kind FROM entries e JOIN entry_projects ep ON ep.entry_id = e.id
                               WHERE e.id = ? AND ep.project_id = ?
                               AND NOT (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run') ELSE 0 END)""",
                            (target, project)).fetchone()
        if not task or task["kind"] != "task":
            raise memory.NotFoundError("No such task in this project: " + target)
        # Register this specific membership. Its existing entry and history stay intact.
        conn.execute("""INSERT INTO tracker_items(project_id, entry_id, role, state)
                        VALUES (?, ?, 'task', 'backlog') ON CONFLICT(project_id, entry_id) DO NOTHING""",
                     (project, target))
        _edge(conn, "linked_to_task", todo_id, "entry:" + target, "entry:" + todo_id)
    else:
        target = _create(conn, project, "task", todo["title"], params["outcome"], "entry:" + todo_id)
        _edge(conn, "originated_from", target, "entry:" + todo_id, "entry:" + todo_id)
    conn.execute("""UPDATE tracker_items SET state = 'promoted', task_id = ?
                    WHERE project_id = ? AND entry_id = ?""", (target, project, todo_id))
    return {"id": target, "task_id": target, "todo_id": todo_id, "status": "promoted"}


def command(conn, action, params, *, experiment=None, task_files=None, review_error=None):
    result, _ = command_receipt(conn, action, params, experiment=experiment,
                                task_files=task_files, review_error=review_error)
    return result


def command_receipt(conn, action, params, *, experiment=None, task_files=None, review_error=None, run_id=None):
    """Apply the command inside the caller's transaction and flag replay of a saved receipt."""
    board = isinstance(action, str) and action in tracker_board.ACTIONS
    _require_schema(conn, board=board)
    if not conn.in_transaction:
        raise memory.MemoryError("Tracker commands require a write transaction")
    values = _params(action, params)
    request_id, project = values["request_id"], values["project"]
    # CLI finish validates the experiment before this transaction. Retain its identity
    # in the small tracker receipt; the potentially large live inventory can change on retry.
    if experiment is not None:
        values["experiment"] = experiment
    elif "checkpoint_skip" in values:
        raise memory.MemoryError("--checkpoint-skip requires --experiment")
    if run_id is not None:
        values["run_id"] = run_id
    digest = hashlib.sha256(memory.dumps([action, values]).encode("utf-8")).hexdigest()
    saved = conn.execute("SELECT payload_hash, result_json FROM tracker_receipts WHERE request_id = ?",
                         (request_id,)).fetchone()
    if saved:
        if digest != saved["payload_hash"]:
            error = TrackerConflict("Tracker request_id already used for different arguments: " + request_id)
            if board:
                # Describe the requested task only in its enrolled project.
                # The stored response may belong to an entirely different run.
                error.details = tracker_board.card(conn, values["task_id"], project)
            raise error
        return json.loads(saved["result_json"]), True
    if review_error is not None:
        raise review_error

    memory.require_project(conn, project)
    if board:
        result = tracker_board.transition(conn, action, values, TrackerConflict)
        if "actor" in values:
            result["actor"] = values["actor"]
        if action in {"finish", "release", "requeue"} and task_rules.retained(conn, project, values["task_id"]):
            result["task_rules_disabled"] = True
        if action == "finish":
            from . import checkpoints
            if task_rules.retained_elsewhere(conn, project, values["task_id"]):
                result["other_task_rules_disabled"] = True
            cp_ready = checkpoints.readiness(conn, values["task_id"], project)
            if cp_ready is not None:
                result["checkpoint_readiness"] = cp_ready
            # The board is global to this task. Do not query another project's decisions.
            if conn.execute("SELECT 1 FROM entry_projects WHERE entry_id=? AND project_id<>? LIMIT 1",
                            (values["task_id"], project)).fetchone():
                result["checkpoint_scope_warning"] = "other_projects_not_checked"
    elif action == "capture":
        source = values.get("source")
        local_source = _graph_source(conn, source) if source else False
        entry_id = _create(conn, project, "todo", values["text"], values["text"], source)
        if local_source:
            _edge(conn, "originated_from", entry_id, source, source)
        result = {"id": entry_id, "todo_id": entry_id, "status": "captured"}
    elif action == "add":
        entry_id = _create(conn, project, "task", values["text"], values["outcome"])
        result = {"id": entry_id, "task_id": entry_id, "status": "added"}
    else:
        todo_id = values["todo_id"]
        todo = conn.execute("""SELECT ti.*, e.title FROM tracker_items ti JOIN entries e ON ti.entry_id = e.id
                               WHERE ti.project_id = ? AND ti.entry_id = ? AND ti.role = 'todo'""",
                            (project, todo_id)).fetchone()
        if not todo:
            raise memory.NotFoundError("No such to-do in this project: " + todo_id)
        if action == "promote":
            result = _promote(conn, todo, values)
        else:
            if todo["state"] == "promoted":
                raise AlreadyPromoted(todo["task_id"])
            state = "deferred" if action == "defer" else "open"
            conn.execute("UPDATE tracker_items SET state = ? WHERE project_id = ? AND entry_id = ?",
                         (state, project, todo_id))
            result = {"id": todo_id, "todo_id": todo_id,
                      "status": "unchanged" if todo["state"] == state else state}
    if experiment is not None:
        result["experiment"] = experiment
        if task_files is not None:
            result["task_files"] = task_files
    result.update(action=action, project=project, recorded_at=memory.now())
    changed = result["status"] not in {"unchanged", "already_promoted"}
    conn.execute("""INSERT INTO tracker_receipts
                    (request_id, project_id, todo_id, task_id, recorded_at, changed, payload_hash, result_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                 (request_id, project, result.get("todo_id"), result.get("task_id"),
                  result["recorded_at"], changed, digest, memory.dumps(result)))
    return result, False


def _check_page(limit, offset):
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or not 0 <= offset < 2**63:
        raise memory.MemoryError("Expected a limit of 1–200 and a nonnegative SQLite integer offset")


def _page(items, limit, offset):
    has_more = len(items) > limit
    return {"items": items[:limit], "has_more": has_more, "next_offset": offset + limit if has_more else None}


def history(conn, entry_id, project=None, limit=50, offset=0):
    """Read changes to this card and, for a task, the thoughts incorporated into it."""
    version = _require_schema(conn)
    _check_page(limit, offset)
    entry_id = memory.identifier(entry_id, "entry_id")
    if project is None:
        member = conn.execute("SELECT 1 FROM entries WHERE id = ?", (entry_id,)).fetchone()
    else:
        project = memory.identifier(project, "project")
        member = conn.execute("SELECT 1 FROM entry_projects WHERE entry_id = ? AND project_id = ?",
                              (entry_id, project)).fetchone()
    if not member:
        raise memory.NotFoundError("No such entry in the requested scope: " + entry_id)

    # Read capture/defer/restore receipts through the later promotion as well.
    # Receipt sequence orders commits even when the host clock repeats.
    sql = """SELECT r.seq, r.result_json FROM tracker_receipts r
             WHERE r.changed = 1 AND (r.todo_id = :id OR r.task_id = :id OR r.todo_id IN (
                 SELECT entry_id FROM tracker_items WHERE task_id = :id
                 AND (:project IS NULL OR project_id = :project)))"""
    params = {"id": entry_id, "project": project, "limit": limit + 1, "offset": offset}
    if project is not None:
        if version >= 5:
            # The canonical board is shared by its enrolled projects. The
            # originating to-dos and other project activity retain their scope.
            conn.create_function("tracker_board_event", 1, lambda payload: json.loads(payload)["action"] in tracker_board.ACTIONS)
            sql += """ AND (r.project_id = :project OR (r.task_id = :id AND r.todo_id IS NULL
                      AND EXISTS (SELECT 1 FROM tracker_items ti WHERE ti.entry_id = :id
                          AND ti.project_id = :project AND ti.role = 'task')
                      AND tracker_board_event(r.result_json)))"""
        else:
            sql += " AND r.project_id = :project"
    sql += " ORDER BY r.seq DESC LIMIT :limit OFFSET :offset"
    events = []
    for row in conn.execute(sql, params):
        event = json.loads(row["result_json"])
        public = {key: value for key, value in event.items() if key in PUBLIC_EVENT_FIELDS}
        if event.get("experiment"):
            public["task_file_receipt"] = row["seq"]
        events.append(public)
    return _page(events, limit, offset)


def list_items(conn, project=None, view="todos", query=None, limit=50, offset=0, task_id=None, source_ref=None, unselected=False):
    """Read one page of canonical cards, deduplicated across project memberships."""
    if not isinstance(view, str) or view not in VIEWS:
        raise memory.MemoryError("Unknown tracker view")
    version = _require_schema(conn, board=unselected or view in tracker_board.STAGES)
    _check_page(limit, offset)
    clauses, values = [], []
    if source_ref is not None:
        clauses.append("ti.role = 'todo' AND ti.source_ref = ?")
        values.append(_text(source_ref, "source", TEXT_LIMITS["source"]))
    if unselected:
        clauses.append("b.task_id IS NULL")
    if task_id is not None:
        if view != "promoted":
            raise memory.MemoryError("An exact task_id filter requires the promoted view")
        clauses.append("ti.task_id = ?")
        values.append(memory.identifier(task_id, "task_id"))
    if project is not None:
        memory.require_project(conn, memory.identifier(project, "project"))
        clauses.append("ep.project_id = ?")
        values.append(project)
    if view in TODO_VIEWS:
        clauses.append("ti.role = 'todo' AND ti.state = ?")
        values.append(TODO_VIEWS[view])
    elif view == "backlog":
        if version >= 5:
            clauses.append("""ti.role = 'task' AND (b.stage = 'planned' OR
                              (b.task_id IS NULL AND (e.work_state IS NULL OR e.work_state = 'planned')))""")
        else:
            clauses.append("ti.role = 'task' AND (e.work_state IS NULL OR e.work_state = 'planned')")
    elif view in tracker_board.STAGES:
        clauses.append("ti.role = 'task' AND b.stage = ?")
        values.append(view)
    elif view == "tasks":
        clauses.append("e.kind = 'task'")
    else:
        clauses.append("(ti.role = 'todo' OR e.kind = 'task')")
    if view not in TODO_VIEWS:
        clauses.append("NOT (e.kind = 'task' AND (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run') ELSE 0 END))")
    if query is not None and query != "":
        from . import checkpoints
        needle = _text(query, "query", 500).casefold()
        conn.create_function("tracker_casefold", 1, str.casefold)
        hits = checkpoints.matching_tasks(conn, project, needle) if view not in TODO_VIEWS else set()
        conn.create_function("tracker_cp_match", 2, lambda pid, tid: (pid, tid) in hits)
        clauses.append("""(instr(tracker_casefold('entry:' || e.id || ' ' || e.title || ' ' || e.summary ||
                          ' ' || coalesce(ti.task_id, '')), ?) > 0
                          OR tracker_cp_match(ep.project_id, e.id))""")
        values.append(needle)
    board_fields = "NULL AS board_stage, NULL AS owner, NULL AS revision, NULL AS result"
    board_join = ""
    if version >= 5:
        board_fields = "max(b.stage) AS board_stage, max(b.owner) AS owner, max(b.revision) AS revision, max(b.result) AS result"
        # Assignment follows the canonical task. Board columns and actions also
        # require a tracker membership in the selected project.
        board_join = "LEFT JOIN tracker_board b ON b.task_id = e.id AND e.kind = 'task'"
    sql = """SELECT e.id, e.title, e.summary, e.work_state, e.knowledge_state, e.created_at, e.updated_at,
                    coalesce(min(ti.project_id), min(ep.project_id)) AS project,
                    coalesce(max(ti.role), 'task') AS role, max(ti.state) AS state,
                    max(ti.task_id) AS task_id, max(ti.source_ref) AS source_ref, {board_fields}
             FROM entry_projects ep JOIN entries e ON e.id = ep.entry_id
             LEFT JOIN tracker_items ti ON ti.project_id = ep.project_id AND ti.entry_id = ep.entry_id
             {board_join} WHERE {clauses}
             GROUP BY e.id ORDER BY e.updated_at DESC, e.id LIMIT ? OFFSET ?""".format(
                 board_fields=board_fields, board_join=board_join, clauses=" AND ".join(clauses))
    rows = conn.execute(sql, (*values, limit + 1, offset)).fetchall()
    return _page([dict(row) for row in rows], limit, offset)
