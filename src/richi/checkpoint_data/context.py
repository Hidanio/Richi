"""Read the current chat's checkpoint scope without loading the conversation or evidence."""

import hashlib
import json
import re
import sqlite3

from .index import INDEX, scope_key


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _busy(conn, project, chat):
    # A scenario has its own checkpoint policy, including while it awaits a human.
    return conn.execute("""
        SELECT 1 FROM scenario_runs
        WHERE created_by_chat = ? AND status IN ('running','waiting')
          AND (project_id IS NULL OR project_id = ?)
        UNION ALL
        SELECT 1 FROM scenario_steps s JOIN scenario_runs r ON r.id = s.run_id
        WHERE s.claimed_by_chat = ? AND s.status = 'claimed'
          AND (s.lease_until IS NULL OR julianday(s.lease_until) > julianday('now'))
          AND r.status IN ('running','waiting') AND (r.project_id IS NULL OR r.project_id = ?)
        LIMIT 1
    """, (chat, project, chat, project)).fetchone() is not None


def _confirmed(conn, project, owner, task, revision, claim):
    # The board is shared. Only the matching claim receipt identifies the
    # project used to take this assignment. Promotions also have a todo_id.
    row = conn.execute("""
        SELECT project_id = ? AND json_extract(result_json, '$.action') = 'claim'
            AND json_extract(result_json, '$.owner') = ?
            AND json_extract(result_json, '$.revision') = ?
            AND json_extract(result_json, '$.claim_id') = ?
        FROM tracker_receipts WHERE task_id = ? AND changed = 1 AND todo_id IS NULL
        ORDER BY seq DESC LIMIT 1
    """, (project, owner, revision, claim, task)).fetchone()
    return bool(row and row[0])


def _inspect(conn, project, chat):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 5 or not conn.execute("SELECT 1 FROM projects WHERE id = ?", (project,)).fetchone():
        return None
    if version >= 8 and _busy(conn, project, chat):
        return None

    owner = "chat:" + chat
    records = conn.execute("""
        SELECT b.task_id, b.revision, b.claim_id
        FROM tracker_board b
        JOIN tracker_items i ON i.entry_id = b.task_id AND i.role = 'task'
        JOIN entries e ON e.id = b.task_id AND e.kind = 'task'
        JOIN entry_projects p ON p.entry_id = e.id AND p.project_id = i.project_id
        WHERE b.stage = 'in_progress' AND b.owner = ? AND i.project_id = ?
          AND NOT EXISTS (SELECT 1 FROM json_each(e.tags) WHERE value = 'scenario-run')
        LIMIT 2
    """, (owner, project)).fetchall()
    if len(records) > 1:
        return None

    task = claim = None
    latest = None
    if records:
        task, revision, claim = records[0]
        if not _confirmed(conn, project, owner, task, revision, claim):
            return None
        # The journal only appends. Its newest ID changes on put/confirm,
        # never on a replay. Do not fetch any checkpoint text or sources.
        prefix = INDEX + scope_key(project, task) + "history:"
        row = conn.execute("SELECT value FROM metadata WHERE key >= ? AND key < ? "
                           "ORDER BY key DESC LIMIT 1", (prefix, prefix[:-1] + ";")).fetchone()
        latest = row[0] if row else None
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    generation = conn.execute("SELECT value FROM metadata WHERE key = 'artifact_generation'").fetchone()
    assignment = _digest(database, generation[0] if generation else None, project, chat, task, claim)
    return dict(task_id=task, assignment=assignment, revision=_digest(assignment, latest), has_points=bool(latest))


def inspect(conn, project, chat):
    """Return one verified assignment or a taskless scope. Ambiguous contexts stay quiet."""
    if not (isinstance(project, str) and project.strip() and isinstance(chat, str) and chat.strip()):
        return None
    try:
        return _inspect(conn, project, chat)
    except (sqlite3.Error, ValueError, TypeError):
        # A reminder must not interrupt a session or make rules unavailable.
        return None


def hint(context, project):
    """Keep arbitrary task names, claim IDs and private evidence out of agent instructions."""
    if not context:
        return ""
    task = context["task_id"]
    if task is None:
        return ("If a decision, failed experiment or pause needs a checkpoint, confirm the project and existing "
                "task first. Do not guess or create a task. Use checkpoint put only when authorized. "
                "Without a task, leave a short handoff in your reply when useful. Skip routine edits.")
    # Only simple identifiers belong in a runnable example in agent context.
    command = "checkpoint list"
    if all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}", value) for value in (task, project)):
        command += " " + task + " --project " + project
    action = ("Read " + command + " and use checkpoint resume before retrying interrupted work."
              if context["has_points"] else "Check " + command + " before starting a new topic.")
    return ("For this chat's active assignment only, if it is still selected: " + action +
            " When authorized, use checkpoint put for decisions, failed attempts, changed assumptions or pauses. "
            "Include why, evidence and next step. Skip routine edits and already recorded outcomes.")
