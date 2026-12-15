"""Board transitions for a canonical task. The caller holds the SQLite writer lock."""

import hmac
import uuid

from . import memory


STAGES = ("planned", "in_progress", "done")
ACTIONS = {
    "plan": (("task_id",), ()),
    "claim": (("task_id", "actor", "revision"), ()),
    "release": (("task_id", "actor", "revision", "claim_id"), ()),
    "finish": (("task_id", "actor", "revision", "claim_id", "result"), ()),
    "requeue": (("task_id", "actor", "revision"), ()),
}


def _enrolled(conn, task_id, project):
    return conn.execute("""SELECT e.work_state, e.title FROM tracker_items ti JOIN entries e ON e.id = ti.entry_id
                           WHERE ti.entry_id = ? AND ti.role = 'task' AND (? IS NULL OR ti.project_id = ?)
                           AND NOT (CASE WHEN json_valid(e.tags) THEN EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run') ELSE 0 END)
                           LIMIT 1""", (task_id, project, project)).fetchone()


def _public(task_id, row):
    return {"task_id": task_id, "board_stage": row["stage"] if row else None,
            "owner": row["owner"] if row else None, "revision": row["revision"] if row else None,
            "result": row["result"] if row else None}


def card(conn, task_id, project=None):
    """Return only public assignment fields, in an enrolled project or across the workspace."""
    task_id = memory.identifier(task_id, "task_id")
    if project is not None:
        project = memory.identifier(project, "project")
    if not _enrolled(conn, task_id, project):
        return None
    row = conn.execute("SELECT stage, owner, revision, result FROM tracker_board WHERE task_id = ?",
                       (task_id,)).fetchone()
    return _public(task_id, row) if row else None


def _conflict(error_type, reason, task_id, row):
    error = error_type(reason)
    error.details = _public(task_id, row)
    return error


def assignment(conn, task_id, project):
    """Return the private board row only for an enrolled task in this project."""
    member = _enrolled(conn, task_id, project)
    if not member:
        raise memory.NotFoundError("No such tracked task in this project: " + task_id)
    row = conn.execute("SELECT task_id, stage, revision, owner, claim_id FROM tracker_board WHERE task_id = ?",
                       (task_id,)).fetchone()
    if not row:
        raise memory.NotFoundError("Plan the task on the board first: " + task_id)
    return dict(row, title=member["title"])


def owns_claim(row, actor, claim_id):
    return (row["stage"] == "in_progress" and row["owner"] == actor and isinstance(claim_id, str)
            and hmac.compare_digest(row["claim_id"].encode(), claim_id.encode()))


def transition(conn, action, values, conflict):
    task_id = values["task_id"]
    member = _enrolled(conn, task_id, values["project"])
    if member is None:
        raise memory.NotFoundError("No such tracked task in this project: " + task_id)
    row = conn.execute("SELECT * FROM tracker_board WHERE task_id = ?", (task_id,)).fetchone()
    if action == "plan":
        if row and row["stage"] == "planned":
            return dict(_public(task_id, row), id=task_id, status="unchanged")
        if row or member["work_state"] not in (None, "planned"):
            raise _conflict(conflict, "Only a task in the backlog can be planned", task_id, row)
        conn.execute("INSERT INTO tracker_board(task_id, stage, revision) VALUES (?, 'planned', 1)", (task_id,))
        return dict(_public(task_id, None), id=task_id, status="planned", board_stage="planned", revision=1)

    actor = values["actor"]
    if action == "requeue" and actor != "human:local":
        raise _conflict(conflict, "Only the local user can return another owner's task to planning", task_id, row)
    if not row or row["revision"] != values["revision"]:
        raise _conflict(conflict, "The board revision has changed; read the current assignment", task_id, row)
    claim_id = None
    owner = None
    result = None
    if action == "claim":
        if row["stage"] != "planned":
            raise _conflict(conflict, "Only a planned task can be claimed", task_id, row)
        stage, status, owner = "in_progress", "claimed", actor
        claim_id = uuid.uuid4().hex
    else:
        if row["stage"] != "in_progress":
            raise _conflict(conflict, "The task has no active assignment", task_id, row)
        if action != "requeue" and not owns_claim(row, actor, values["claim_id"]):
            raise _conflict(conflict, "The active assignment belongs to a different claim", task_id, row)
        if action == "finish":
            stage, status, owner, result = "done", "finished", actor, values["result"]
        else:
            stage, status = "planned", "requeued" if action == "requeue" else "released"
    revision = row["revision"] + 1
    conn.execute("""UPDATE tracker_board SET stage=?, owner=?, revision=?, claim_id=?, result=?
                    WHERE task_id=?""", (stage, owner, revision, claim_id, result, task_id))
    answer = {"id": task_id, "task_id": task_id, "status": status, "board_stage": stage,
              "revision": revision, "owner": owner, "result": result}
    if claim_id is not None:
        answer["claim_id"] = claim_id
    return answer
