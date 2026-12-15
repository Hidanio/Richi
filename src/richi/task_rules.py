"""One text-only instruction set per enrolled project and task.

The board is the sole authority on when the set applies. Storing only its
current text keeps deleted instructions out of rule logs and tracker receipts.
"""

import hashlib
import hmac
import json
import uuid

from . import rules
from .errors import MemoryError


MAX_RULES = 100


class Conflict(MemoryError):
    code = "conflict"


def _key(project, task_id):
    # Both IDs can contain separators, including colons.
    return "task-rules:" + json.dumps([project, task_id], separators=(",", ":"))


def _key_variants(key, encoding):
    # A BLOB key can shadow a TEXT key. Check both UTF-8 bytes and SQLite's native encoding.
    return key, key.encode(), key.encode(encoding)


def retained(conn, project, task_id):
    keys = _key_variants(_key(project, task_id), rules.database_encoding(conn))
    return conn.execute("SELECT 1 FROM metadata WHERE key IN (?, ?, ?)", keys).fetchone() is not None


def retained_elsewhere(conn, project, task_id):
    """The board is shared. Only disclose whether another enrolled project needs review."""
    others = conn.execute(
        "SELECT project_id FROM tracker_items WHERE entry_id = ? AND role = 'task' AND project_id <> ?",
        (task_id, project))
    return any(retained(conn, row[0], task_id) for row in others)


def _metadata_text(conn, key):
    # Read raw bytes so a damaged TEXT value fails inside the caller's validation boundary.
    encoding = rules.database_encoding(conn)
    rows = conn.execute(
        "SELECT typeof(key), typeof(value), CAST(value AS BLOB) FROM metadata WHERE key IN (?, ?, ?)",
        _key_variants(key, encoding)).fetchall()
    if not rows:
        return None
    [(key_type, value_type, raw)] = rows
    if key_type != "text" or value_type != "text":
        raise ValueError
    return raw.decode(encoding)


def _read(conn, key, api):
    try:
        value = _metadata_text(conn, key)
        if value is None:
            return {"format": 1, "version": 0, "rules": []}
        record = json.loads(value)
        if (not isinstance(record, dict) or set(record) != {"format", "version", "rules", "uid"}
                or type(record["format"]) is not int or record["format"] != 1
                or type(record["version"]) is not int or not isinstance(record["rules"], list)
                or not 1 <= record["version"] == len(record["rules"]) <= MAX_RULES
                or uuid.UUID(record["uid"]).hex != record["uid"]):
            raise ValueError
        total = 0
        for item in record["rules"]:
            if not isinstance(item, dict) or set(item) != {"text", "source", "created_at"}:
                raise ValueError
            total += len(rules.rule_text(item["text"], api))
            api.string(item["source"], "source").encode()
            created_at = api.string(item["created_at"], "created_at")
            created_at.encode()
            api.timestamp(created_at, "created_at")
        if total > rules.MAX_TOTAL:
            raise ValueError
        return record
    except (MemoryError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise MemoryError("Cannot read the complete task rule set. Stop work that depends on it.") from exc


def _store_identity(conn):
    identity = {}
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 6:
        from .artifact_format import valid_uuid

        try:
            for name in ("artifact_store_uuid", "artifact_generation"):
                identity[name] = _metadata_text(conn, name)
                if not valid_uuid(identity[name]):
                    raise ValueError
        except ValueError as exc:
            raise MemoryError("Cannot verify the store identity for task rules.") from exc
    # Bind copies to their path too. Schema 5 has no store UUID or generation.
    database = conn.execute("PRAGMA database_list").fetchone()[2]
    return database, identity


def _token(conn, api, workspace, view, uid):
    payload = ["delete-task-rules-v1", workspace, *_store_identity(conn), view, uid]
    return hashlib.sha256(api.dumps(payload).encode()).hexdigest()


def _finish_token(conn, api, project, board, record):
    """Bind the read to the assignment and rules without writing a receipt for rules show."""
    payload = ["finish-task-rules-v1", *_store_identity(conn), project, board["task_id"],
               board["owner"], board["revision"], board["claim_id"], record]
    return hashlib.sha256(api.dumps(payload).encode()).hexdigest()


def check_finish(conn, api, project, board, token):
    """Check under the board writer lock, after verifying the caller owns this claim."""
    record = _read(conn, _key(project, board["task_id"]), api)
    if not record["rules"] and token is None:
        return
    if (record["rules"] and token and token.isascii()
            and hmac.compare_digest(token, _finish_token(conn, api, project, board, record))):
        return
    error = MemoryError(
        "Run rules show --task with this project, --revision and --claim-id. "
        "Apply the current rules and recheck the result before finishing. "
        "Pass task_rules.finish_token as --task-rules-token if present.")
    error.code = "task_rules_changed"
    raise error


def run(conn, api, workspace, project, board, actor, owns_claim, action, *, revision=None,
        expected_version=None, text=None, review_token=None):
    """Check the live assignment, then read or change the set in the same transaction."""
    if not conn.in_transaction:
        raise MemoryError("Task rules require a transaction")
    stage = board["stage"]
    operator = actor == "human:local"
    if action not in {"show", "task-review", "task-add", "task-delete"}:
        raise MemoryError("Unknown task rules action")
    if action != "task-review" and (type(revision) is not int or revision != board["revision"]):
        raise Conflict("Board revision changed or missing. Check the current assignment.")
    if action == "show" or (action == "task-add" and not operator):
        if not owns_claim:
            raise Conflict("Task rules require this chat's active assignment and current claim ID.")
    elif not operator and (stage != "done" or board["owner"] != actor):
        raise Conflict("Only the finishing chat or local operator can review disabled task rules.")
    if action == "task-add" and stage == "done":
        raise Conflict("Task rules are disabled for a finished task.")
    if action == "task-delete" and stage != "done":
        raise Conflict("Finish the task before reviewing its rules for deletion.")

    task_id = board["task_id"]
    key = _key(project, task_id)
    record = _read(conn, key, api)
    items = record["rules"]
    if action in {"task-add", "task-delete"}:
        if type(expected_version) is not int or expected_version != record["version"]:
            raise Conflict("The task rule set changed. Review the current set first.")
    if action == "task-add":
        value = rules.rule_text(text, api)
        if len(items) >= MAX_RULES or len(value) + sum(len(item["text"]) for item in items) > rules.MAX_TOTAL:
            raise MemoryError("A task can have at most %d rules and %d characters." % (MAX_RULES, rules.MAX_TOTAL))
        items.append({"text": value, "source": actor, "created_at": api.now()})
        record.update(version=len(items), uid=uuid.uuid4().hex)
        conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, api.dumps(record)))

    view = {"project": project, "task_id": task_id, "task_title": board["title"],
            "board_stage": stage, "revision": board["revision"],
            "version": record["version"], "rules": items, "applies": action == "show"}
    if action == "show" and not operator and items:
        view["finish_token"] = _finish_token(conn, api, project, board, record)
    if stage == "done" and items:
        view["review_token"] = _token(conn, api, workspace, view, record["uid"])
    if action == "task-delete":
        if (not items or not isinstance(review_token, str) or not review_token.isascii()
                or not hmac.compare_digest(review_token, view["review_token"])):
            raise Conflict("Review this finished task's full rule set again before confirming deletion.")
        conn.execute("DELETE FROM metadata WHERE key=?", (key,))
        del view["review_token"]
        view.update(rules=[], version=0, deleted_version=expected_version)
    return view
