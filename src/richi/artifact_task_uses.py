"""Corrections to an exact task use and project-scoped, ordered audit pages."""

import base64
import re
import unicodedata

from . import artifact_workspace
from .artifact_format import digest, valid_uuid
from .errors import ArtifactError


USE = "entity_id=? AND version_uid=? AND project_id=? AND task_id=? AND role='used'"


def require_task(conn, task, project):
    if not conn.execute(
        """SELECT 1 FROM entry_projects p JOIN entries e ON e.id=p.entry_id
        WHERE e.id=? AND e.kind='task' AND p.project_id=?""",
        (task, project),
    ).fetchone():
        raise ArtifactError("project_mismatch", "Task does not belong to the selected project")


def latest(conn, key):
    return conn.execute(
        "SELECT * FROM artifact_task_events WHERE " + USE
        + " ORDER BY revision DESC LIMIT 1", key,
    ).fetchone()


def correct(catalog, args):
    conn, project = catalog.conn, catalog.project
    if project is None:
        raise ArtifactError("project_mismatch", "Select a project with --project or --project-path")
    if not artifact_workspace.has_task_generations(conn):
        raise ArtifactError("migration_required", "Run richi migrate to record task correction generations")
    if not valid_uuid(args.expected_generation):
        raise ArtifactError("invalid_reference", "Expected a workspace generation UUID from the task page")
    catalog.api.identifier(args.task, "task")
    reason = args.reason.strip()
    if not 1 <= len(reason) <= 300 or any(unicodedata.category(c) in {"Cc", "Cs"} for c in args.reason):
        raise ArtifactError("invalid_reference", "A reason must contain 1–300 characters without controls")
    version, _ = catalog.lookup(args.uri, version_only=True)
    require_task(conn, args.task, project)
    key = (version["entity_id"], version["version_uid"], project, args.task)
    if not conn.execute("SELECT 1 FROM artifact_tasks WHERE " + USE, key).fetchone():
        raise ArtifactError("not_found", "Task use not found")

    previous = latest(conn, key)
    revision = previous["revision"] if previous else 0
    state = "revoked" if args.action == "unlink" else "reinstated"
    receipt = dict(status="ok", version_uri=catalog.uri(version), project_id=project, task_id=args.task, role="used")
    if (previous and revision == args.expected_revision + 1
            and previous["request_generation"] == args.expected_generation
            and previous["state"] == state and previous["reason"] == reason):
        return dict(receipt, revision=revision, state=state, reason=reason, at=previous["at"])
    if revision != args.expected_revision or catalog.generation != args.expected_generation:
        raise ArtifactError("revision_conflict", "Task use revision or workspace generation has changed",
                            current_revision=revision)
    current_state = previous["state"] if previous else "active"
    if state == current_state or (current_state == "active" and state == "reinstated"):
        raise ArtifactError("invalid_state", "Task use is already " + ("revoked" if state == "revoked" else "active"),
                            current_revision=revision)
    at = catalog.api.now()
    conn.execute(
        """INSERT INTO artifact_task_events(entity_id,version_uid,project_id,task_id,role,revision,state,reason,at,
                                           request_generation)
           VALUES (?,?,?,?,'used',?,?,?,?,?)""", (*key, revision + 1, state, reason, at, args.expected_generation),
    )
    return dict(receipt, revision=revision + 1, state=state, reason=reason, at=at)


def history_key(task, revision):
    task_bytes = base64.urlsafe_b64encode(task.encode("utf-8")).decode("ascii").rstrip("=")
    return "{}-{}".format(revision, task_bytes)


def history_after(conn, scope_key, token, scope):
    key, _, checksum = token.rpartition(".")
    digits, _, encoded = key.partition("-")
    # A 200-character task identifier takes at most 1067 unpadded base64 characters.
    if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,1067}", encoded) or not re.fullmatch(r"0|[1-9][0-9]{0,18}", digits)
            or int(digits) > 2**63 - 1 or checksum != digest([scope_key, key])):
        raise ArtifactError("invalid_cursor", "Cursor does not match this task history")
    revision = int(digits)
    try:
        task = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True).decode("utf-8")
    except ValueError as exc:
        raise ArtifactError("invalid_cursor", "Invalid task history key") from exc
    if key != history_key(task, revision):
        raise ArtifactError("invalid_cursor", "Invalid task history key")
    if revision:
        sql, params = "SELECT 1 FROM artifact_task_events WHERE " + USE + " AND revision=?", (*scope, task, revision)
    else:
        sql, params = "SELECT 1 FROM artifact_tasks WHERE " + USE, (*scope, task)
    if not conn.execute(sql, params).fetchone():
        raise ArtifactError("invalid_cursor", "Cursor does not identify a task history row")
    return task, revision


def history_rows(conn, scope, after):
    def events(task, since):
        for event in conn.execute(
            "SELECT revision,state,reason,at FROM artifact_task_events WHERE " + USE
            + " AND revision>? ORDER BY revision", (*scope, task, since),
        ):
            yield history_key(task, event["revision"]), dict(project_id=scope[2], task_id=task, role="used", **event)

    # Seek directly into even a very long history before visiting subsequent tasks.
    last_task = ""
    if after is not None:
        last_task, revision = after
        yield from events(last_task, revision)
    for (task,) in conn.execute(
        """SELECT task_id FROM artifact_tasks WHERE entity_id=? AND version_uid=? AND project_id=?
           AND role='used' AND task_id>? ORDER BY task_id""", (*scope, last_task),
    ):
        yield history_key(task, 0), dict(project_id=scope[2], task_id=task, role="used", revision=0,
                                         state="active", reason=None, at=None)
        yield from events(task, 0)
