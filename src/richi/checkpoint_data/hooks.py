"""Opt-in reminders for ordinary chats. The knowledge store stays read-only."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

from .. import agents
from . import context as checkpoint_context
from ..errors import MemoryError


EVENTS = ("start", "resume", "prompt", "compact", "tick", "result", "failure", "stop", "cancel", "ack")
MAX_AGE = 86400
COOLDOWN = 600
LIMIT = 512
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def read_event(args):
    """Read only a small, normalized event. Never accept native payloads here."""
    if args.skip is not None or args.covered is not None:
        return {"event": "ack", "explicit": True}
    if args.event:
        return {"event": args.event}
    try:
        if sys.stdin.isatty():
            return None
        raw = sys.stdin.read(2049)
        if len(raw) > 2048:
            return None
        event = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or event.get("event") not in EVENTS:
        return None
    if set(event) - {"event", "id", "turn", "continuing", "silent"}:
        return None
    for key in ("id", "turn"):
        if key in event and (not isinstance(event[key], str) or not _DIGEST.fullmatch(event[key])):
            return None
    if any(type(event.get(key, False)) is not bool for key in ("silent", "continuing")):
        return None
    return event


def _cache():
    # Keep temporary delivery state out of workspace backups and project files.
    base = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    path = base / "richi-checkpoint-hooks"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OSError("Private checkpoint cache required")
    database = path / "events.sqlite3"
    if database.is_symlink():
        raise OSError("Unexpected checkpoint cache link")
    return sqlite3.connect(str(database), isolation_level=None, timeout=0.15)


def _identity(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _respond(state, event, context, mode, now):
    """Decide once per outcome, even when a host replays a Stop or invents a fresh turn ID."""
    kind = event["event"]
    assignment = context["assignment"]
    turn = event.get("turn")
    if (kind not in ("start", "resume", "prompt") and turn and state.get("turn")
            and turn != state["turn"]):
        # A late callback from another generation must not close this one.
        return "none"
    key = event.get("id")
    duplicate = key and key in state.get("seen", ())
    if duplicate and (kind == "prompt" or assignment != state.get("assignment")):
        return "none"
    if kind == "ack" and assignment != state.get("assignment"):
        return "none"
    if state.get("assignment") != assignment:
        # Assignment changes discard evidence, not chat-level replay and loop guards.
        guard = {k: state[k] for k in ("continued", "turn", "seen", "closed") if k in state}
        state.clear()
        state.update(assignment=assignment, **guard)
        state.setdefault("seen", [])
    if state.get("revision") != context["revision"]:
        state.update(revision=context["revision"], pending=False, notified=False, restore=False, deferred=False)

    if key and not duplicate:
        state["seen"] = state["seen"][-31:] + [key]
    if kind == "ack":
        # A command that looked like a put could be a replay or for another
        # task. Only the journal revision above proves a change to this task.
        if event.get("explicit"):
            state.update(pending=False, notified=False, restore=False, deferred=False)
        return "none"
    if kind == "cancel":
        if not duplicate and not state.get("closed"):
            state.update(closed=True, restore=state["pending"] or state["restore"],
                         pending=False, notified=False)
        return "none"
    if kind == "stop":
        if duplicate or state.get("closed"):
            return "none"
        state["closed"] = True
        pending = state["pending"]
        deferred = pending and not state["notified"]
        state.update(pending=False, notified=False)
        if (mode == "once" and pending and not event.get("continuing") and not event.get("silent")
                and (state.get("continued") is None or now - state["continued"] >= COOLDOWN)):
            state["continued"] = now
            state["restore"] = False
            return "continue"
        # A silent child event must reach the parent even in reminder-only mode.
        if deferred:
            state["deferred"] = True
        return "none"

    if kind in ("start", "resume", "prompt") and not duplicate:
        if kind == "prompt" and turn and turn == state.get("turn"):
            return "none"
        state.update(closed=False, turn=turn)
        # Reopening an interrupted session can restore context, never extend the next turn.
        if state["pending"]:
            state.update(pending=False, notified=False, restore=True)
    if kind in ("start", "resume", "compact", "prompt") and not duplicate:
        if (context["task_id"] and (kind in ("resume", "compact") or
                                    state.get("recalled") != context["revision"])):
            state["restore"] = True
    if kind in ("result", "failure") and not duplicate and not state.get("closed"):
        state["pending"] = True
        if turn:
            state["turn"] = turn
    if event.get("silent"):
        return "none"
    if state.pop("deferred", False) or (state["pending"] and not state["notified"]):
        state.update(notified=state["pending"], restore=False, recalled=context["revision"])
        return "remind"
    if state["restore"]:
        state.update(restore=False, recalled=context["revision"])
        return "restore"
    return "none"


def _advance(key, event, context, mode):
    now = int(time.time())
    with closing(_cache()) as db:
        # Commit before the host receives a continuation, including on concurrent Stop calls.
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS chats (key TEXT PRIMARY KEY, touched INTEGER, state TEXT)")
        db.execute("DELETE FROM chats WHERE touched < ?", (now - MAX_AGE,))
        row = db.execute("SELECT state FROM chats WHERE key=?", (key,)).fetchone()
        if not row and event["event"] in ("stop", "cancel", "tick", "ack"):
            db.commit()
            return "none"
        state = json.loads(row[0]) if row else {}
        action = _respond(state, event, context, mode, now)
        encoded = json.dumps(state, separators=(",", ":"))
        if not row or encoded != row[0]:
            db.execute("INSERT OR REPLACE INTO chats VALUES(?,?,?)", (key, now, encoded))
            db.execute("DELETE FROM chats WHERE key IN "
                       "(SELECT key FROM chats ORDER BY touched DESC, rowid DESC LIMIT -1 OFFSET ?)", (LIMIT,))
        db.commit()
        return action


def _check_reference(conn, project, context, args, open_journal, skip_reason):
    if args.skip is not None:
        skip_reason(args.skip)
    if args.covered is not None:
        if not context["task_id"]:
            raise MemoryError("A current checkpoint requires a single active assignment")
        journal = open_journal(conn, context["task_id"], project)
        point = journal.find(args.covered)
        if (not point or journal.head(point["topic"]) != args.covered or
                journal.view(args.covered)["needs_recheck"]):
            raise MemoryError("Choose a current checkpoint that still applies to this assignment")


def run(conn, project, args, event, workspace, *, open_journal, skip_reason):
    chat = os.environ.get("RICHI_CHAT_ID")
    quiet = {"action": "none"}
    explicit = event and event.get("explicit")
    if explicit and (not chat or not project):
        raise MemoryError("Use a bound chat and global --project-path PATH to dismiss a review")
    if not event or not chat or not project or os.environ.get("RICHI_CHECKPOINT_HOOKS") == "off":
        return quiet
    settings = agents.read_settings()
    known = agents.registry(entries=settings.entries)
    name = args.agent or agents.detect(entries=settings.entries)
    prefix, sep, _ = chat.partition(":")
    ids = {a.id for a in known}
    if name not in ids or (sep and prefix in ids and name != prefix):
        if explicit:
            raise MemoryError("Specify the registered --agent for this chat")
        return quiet
    context = checkpoint_context.inspect(conn, project, chat)
    if explicit:
        if not context:
            raise MemoryError("Cannot confirm the active checkpoint context")
        _check_reference(conn, project, context, args, open_journal, skip_reason)
    try:
        key = _identity(workspace, name, chat)
        if not context:
            # Crossing a scenario or ambiguous assignment cancels a stale review.
            _advance(key, {"event": "cancel", "turn": event.get("turn")},
                     dict(assignment="paused", revision="paused"), args.mode)
            return quiet
        action = _advance(key, event, context, args.mode)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        # A full disk, locked cache or unsupported client cannot block the host.
        if explicit:
            raise MemoryError("The checkpoint reminder cache is unavailable")
        return quiet
    if action == "none":
        return quiet
    hint = checkpoint_context.hint(context, project)
    if action == "restore":
        return {"action": "remind", "message": hint, "in_project_rules": bool(context["task_id"])}
    dismiss = "richi --project-path PATH checkpoint hook --agent " + name
    message = ("Check whether this result changes a decision or rules out an approach. "
               "Do not repeat the experiment. Respect read-only requests. " + hint +
               " If nothing changed, use " + dismiss + " --skip REASON.")
    if context["task_id"]:
        message += " For a current point use " + dismiss + " --covered ID."
    if action == "continue":
        message = ("One checkpoint review before finishing. " + message +
                   " Save only with permission, cite an existing decision or explain the skip briefly. "
                   "Do not start more work.")
    return {"action": action, "message": message}
