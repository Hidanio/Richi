"""Translate native events to Richi signals. This script also runs standalone under python -I."""

from contextlib import contextmanager
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time


MAX_INPUT = 1024 * 1024
MAX_REPLY = 16384
AGENTS = ("codex", "claude", "cursor", "antigravity")
CHAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}")
COMMANDS = {
    "go": {"test"}, "cargo": {"test", "bench"}, "make": {"check", "test", "bench", "benchmark"},
    "node": {"--test"}, "mvn": {"test", "verify"}, "gradle": {"test"}, "gradlew": {"test"},
    "dotnet": {"test"}, "pytest": set(), "py.test": set(), "jest": set(), "vitest": set(),
    "tox": set(), "ctest": set(), "rspec": set(),
}


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate key")
    return result


def _invalid_constant(value):
    raise ValueError("Invalid JSON number")


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_constant)


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _technical(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_:./-]{1,256}", value)


def _scope(agent, data):
    # The hook process can run in a profile directory. Never use its working
    # directory, a transcript path or an inherited ID to select the project.
    if agent == "antigravity":
        session = data.get("conversationId")
        roots = data.get("workspacePaths")
        if data.get("rootConversationId", session) != session or any(
                k in data for k in ("hook_event_name", "session_id", "conversation_id", "cursor_version")):
            return
    elif agent == "cursor":
        session = data.get("conversation_id")
        roots = data.get("workspace_roots")
        if data.get("session_id", session) != session:
            return
    else:
        session = data.get("session_id")
        roots = None
        if any(key in data for key in ("conversation_id", "cursor_version", "workspace_roots")):
            return
    if agent != "antigravity" and any(k in data for k in ("hookEventName", "conversationId", "rootConversationId")):
        return
    if not isinstance(session, str) or not CHAT.fullmatch(session):
        return
    if agent == "claude" and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", session):
        return
    if session.startswith(("claude:", "cursor:", "antigravity:")):
        return
    chat = session if agent == "codex" else agent + ":" + session
    if not CHAT.fullmatch(chat) or os.environ.get("RICHI_CHAT_ID", chat) != chat:
        return
    if any(os.environ.get(key) and agent != name for key, name in
           (("CLAUDECODE", "claude"), ("CURSOR_AGENT", "cursor"), ("ANTIGRAVITY_AGENT", "antigravity"))):
        return
    for key, name in (("CODEX_THREAD_ID", "codex"), ("ANTIGRAVITY_CONVERSATION_ID", "antigravity")):
        if key in os.environ and (agent != name or os.environ[key] != session):
            return
    cwd = data.get("cwd")
    if roots is not None:
        if not isinstance(roots, list) or len(roots) != 1 or not isinstance(roots[0], str):
            return
        root = os.path.normpath(roots[0])
        cwd = cwd or root
        if not os.path.isabs(root) or os.path.commonpath((root, os.path.normpath(cwd))) != root:
            return
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or len(cwd) > 4096 or not cwd.isprintable():
        return
    return chat, cwd


def _preview_only(exe, args):
    # Listing tests or compiling a test binary is not a test result.
    flags = {
        "pytest": {"--co", "--collectonly", "--fixtures", "--fixtures-per-test", "--setup-only",
                   "--setup-plan", "--markers", "-V"},
        "go": {"-c", "-list", "-n"},
        "make": {"-n", "--just-print", "--recon"},
        "ctest": {"-N", "--show-only"},
        "dotnet": {"--list-tests", "-t"},
        "tox": {"-l", "--listenvs", "--showconfig"},
    }
    options = flags.get("pytest" if exe == "py.test" else exe, set())
    if any(arg.split("=", 1)[0] in options for arg in args):
        return True
    if exe in ("npm", "yarn", "pnpm", "bun", "npx", "vitest", "jest"):
        command = [exe, *args]
        return ("--listTests" in args or "--showConfig" in args
                or ("vitest", "list") in zip(command, args))
    return False


def _command(command, chat):
    # Classify only a single direct invocation. Text printed by a command,
    # command substitutions and compound shell statements are not evidence.
    if isinstance(command, list):
        if not all(isinstance(s, str) for s in command):
            return
        if len(command) == 3 and os.path.basename(command[0]) in ("bash", "sh", "zsh") and command[1] in ("-c", "-lc"):
            command = command[2]
        else:
            command = shlex.join(command)
    if not isinstance(command, str) or len(command) > 16384 or any(c in command for c in "\r\n$`"):
        return
    shell = shlex.shlex(command, posix=True, punctuation_chars=True)
    shell.whitespace_split = True
    args = list(shell)
    if not args or any(re.fullmatch(r"[();<>|&]+", s) for s in args):
        return
    if any(s in ("--version", "--help", "-h", "--collect-only", "--no-run", "--dry-run", "--list") for s in args):
        return
    if args[0] == "env":
        args.pop(0)
    while args and re.match(r"[A-Za-z_]\w*=", args[0]):
        args.pop(0)
    if args[:2] in (["uv", "run"], ["poetry", "run"]):
        args = args[2:]
    if not args:
        return
    exe = os.path.basename(args.pop(0))
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", exe):
        while args and args[0] in ("-I", "-B", "-u"):
            args.pop(0)
        if args[:1] == ["-m"] and len(args) > 1:
            exe, args = args[1], args[2:]
            if exe == "unittest":
                return "check"
        elif args and re.search(r"(?:^|/)(?:experiments|benchmarks|tests)/[^/].*\.py$", args[0]):
            return "check"
    if _preview_only(exe, args):
        return
    if exe == "richi":
        while args:
            flag = args.pop(0)
            if flag == "--compact-json":
                continue
            if flag in ("--chat", "--project-path") and args:
                value = args.pop(0)
                if flag == "--chat" and value != chat:
                    return
            elif flag == "checkpoint" and args[:1] == ["put"] and len(args) > 1:
                return "ack"
            else:
                return
    if exe in ("npm", "yarn", "pnpm", "bun", "npx"):
        if args[:1] == ["run"]:
            args = args[1:]
        if args and re.fullmatch(r"(?:test|check|bench|benchmark|jest|vitest)(?::[\w.-]+)?", args[0]):
            return "check"
    if exe in COMMANDS and (not COMMANDS[exe] or (args and args[0] in COMMANDS[exe])):
        return "check"


def _exit_code(agent, data):
    if agent == "antigravity":
        if data.get("error"):
            return 1
        match = re.match(r"Command exited with code (-?\d+)\.(?:\s|$)", data.get("result", ""))
        return int(match[1]) if match else None
    if agent == "cursor":
        response = _json(data.get("tool_output", ""))
    else:
        response = data.get("tool_response")
    if not isinstance(response, dict) or response.get("interrupted") or response.get("backgroundTaskId"):
        return
    metadata = response.get("metadata")
    codes = [obj[key] for obj in (response, metadata) if isinstance(obj, dict)
             for key in ("exitCode", "exit_code") if key in obj]
    if codes:
        if all(type(code) is int and code == codes[0] for code in codes):
            return codes[0]
    elif agent == "claude" and isinstance(response.get("stdout"), str):
        # Claude emits PostToolUseFailure for failed Bash calls.
        return 0


def _tool(agent, data, chat, failed):
    if data.get("is_interrupt") or data.get("failure_type") == "permission_denied":
        return
    if agent == "antigravity":
        call = data.get("toolCall", {})
        name, args, identity = call.get("name"), call.get("args"), call.get("id")
    else:
        name, args, identity = data.get("tool_name"), data.get("tool_input"), data.get("tool_use_id")
    if agent == "claude" and name == "Agent" and not failed:
        response = data.get("tool_response")
        if isinstance(response, dict) and response.get("status") == "completed":
            return "result", response.get("agentId", identity)
        return
    expected = {"cursor": "Shell", "antigravity": "run_command"}.get(agent, "Bash")
    kind = None
    if name == expected and isinstance(args, dict):
        kind = _command(args.get("CommandLine" if agent == "antigravity" else "command"), chat)
    if not kind:
        # Cursor cannot inject model context on beforeSubmitPrompt or preCompact.
        # Its next tool callback can deliver an outstanding reminder.
        if agent == "cursor" and _technical(name):
            return "tick", None
        return
    if agent == "codex" and isinstance(data.get("tool_response"), str):
        # Codex sends raw output (even an empty string) after a check exits.
        # The event proves completion. Output alone cannot prove success or acknowledge a put.
        if (kind == "check" and _technical(identity) and _technical(data.get("turn_id"))
                and not data.get("interrupted") and not data.get("backgroundTaskId")):
            return "result", identity
        return
    code = 1 if failed else _exit_code(agent, data)
    if code is None or (kind == "ack" and code):
        return
    return ("ack" if kind == "ack" else "failure" if code else "result"), identity


def _stop(agent, data):
    if data.get("status") in ("error", "aborted", "canceled") or data.get("is_interrupt"):
        return "cancel", False
    if agent == "cursor":
        active = data.get("loop_count")
        safe = type(active) is int and active == 0 and data.get("status") == "completed"
    elif agent == "antigravity":
        if data.get("terminationReason") in ("USER_CANCELED", "ERROR"):
            return "cancel", False
        attempt = data.get("executionNum")
        safe = (data.get("terminationReason") == "NO_TOOL_CALL" and data.get("fullyIdle") is True
                and data.get("continuationActive") is False and type(attempt) is int and attempt == 0)
    else:
        safe = data.get("stop_hook_active") is False
    return "stop", not safe or any(data.get(k) for k in ("background_tasks", "session_crons", "error"))


def _codex_spawn(data):
    # Only the native spawn tool returns a parent-to-child receipt. A shell
    # printing the same JSON must not register an agent.
    raw = data.get("tool_response")
    if (not _technical(data.get("turn_id")) or not _technical(data.get("tool_use_id"))
            or data.get("is_interrupt") or data.get("interrupted") or data.get("backgroundTaskId")):
        return
    if isinstance(raw, str) and len(raw) <= 2048:
        raw = _json(raw)
    if isinstance(raw, dict) and set(raw) <= {"agent_id", "nickname"} and _technical(raw.get("agent_id")):
        return raw["agent_id"]


def _signal(agent, data, chat, name, mode):
    child = name in ("SubagentStop", "subagentStop")
    if (not child and (data.get("agent_id") or data.get("subagent_id") or data.get("agent_transcript_path"))
            or any(data.get(k) for k in ("parent_conversation_id", "is_parallel_worker", "is_background_agent",
                                         "is_subagent", "read_only", "readOnly"))
            or data.get("permission_mode") in ("plan", "read-only", "read_only")):
        return
    if agent == "cursor":
        if name not in ("sessionStart", "beforeSubmitPrompt", "postToolUse", "postToolUseFailure",
                        "stop", "subagentStop", "preCompact"):
            return
        turn = data.get("generation_id")
    elif agent == "antigravity":
        if name not in ("SessionStart", "PreInvocation", "PostToolUse", "Stop"):
            return
        turn = None
    else:
        if name not in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "Interrupt", "SubagentStop") and not (
                agent == "claude" and name == "PostToolUseFailure"):
            return
        turn = data.get("turn_id" if agent == "codex" else "prompt_id")
    identity = None
    silent = continuing = False
    if name in ("SessionStart", "sessionStart"):
        source = data.get("source")
        event = source if source in ("resume", "compact") else "start"
    elif name in ("UserPromptSubmit", "beforeSubmitPrompt"):
        event = "prompt"
        silent = agent == "cursor"
    elif name == "PreInvocation":
        count = data.get("invocationNum")
        if type(count) is not int or count < 0:
            return
        event = "prompt" if count == 0 else "tick"
    elif name == "preCompact":
        event, silent = "compact", True
    elif name == "Interrupt":
        event = "cancel"
    elif name in ("Stop", "stop"):
        event, continuing = _stop(agent, data)
    elif agent == "codex" and name == "PostToolUse" and data.get("tool_name") == "spawn_agent":
        identity = _codex_spawn(data)
        if not identity:
            return
        event, silent = "spawn", True
    elif child:
        # A child completion belongs to its parent. Never feed an instruction
        # back to the child, even if the runtime asks to extend the turn.
        identity = data.get("agent_id") or data.get("subagent_id")
        if agent == "cursor":
            count = data.get("loop_count")
            if data.get("status") not in ("completed", "error") or type(count) is not int or count != 0:
                return
        elif agent == "claude" and not data.get("agent_type"):
            # Claude's internal prompt suggestions can also emit SubagentStop.
            return
        elif not _technical(identity) or data.get("stop_hook_active") is not False:
            return
        event = "failure" if data.get("status") == "error" else "result"
        silent = True
    else:
        signal = _tool(agent, data, chat, "Failure" in name)
        if not signal:
            return
        event, identity = signal
        silent = agent == "antigravity" and event != "ack"
    result = {"event": event}
    if _technical(turn):
        result["turn"] = _digest("turn", turn)
        if event in ("prompt", "stop", "cancel", "compact"):
            identity = turn
    if _technical(identity):
        # A host may reuse the same child or tool ID in a later turn.
        result["id"] = _digest(event, result.get("turn"), identity)
    if agent == "codex" and (child or event == "spawn"):
        result["child"] = _digest("codex-child-v1", mode, identity)
        if child:
            # The child's turn is part of the replay ID, never the parent's turn.
            result.pop("turn", None)
    if silent:
        result["silent"] = True
    if continuing:
        result["continuing"] = True
    return result


def _native(agent, mode, name, signal, reply):
    if agent == "claude" and name == "SessionStart" and reply.get("in_project_rules") is True:
        # The existing managed Claude startup hook already injects project rules.
        return {}
    if signal.get("silent") or signal["event"] in ("ack", "cancel"):
        return {}
    action, message = reply.get("action"), reply.get("message")
    if not isinstance(message, str) or not message.strip() or len(message) > 4096 or "\0" in message:
        return {}
    if signal["event"] == "stop":
        if action != "continue" or mode != "once" or signal.get("continuing"):
            return {}
        if agent == "cursor":
            return {"followup_message": message}
        return {"decision": "continue" if agent == "antigravity" else "block", "reason": message}
    if action != "remind":
        return {}
    if agent == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}
    if agent == "cursor":
        return {"additional_context": message}
    return {"hookSpecificOutput": {"hookEventName": name, "additionalContext": message}}


@contextmanager
def _selected_launcher():
    # Profile commands keep the original Python path. After a runtime switch
    # or seed cleanup only the bootstrap remains there. Hold the selected
    # release through both binding checks, including timeout recovery.
    import richi_bootstrap
    try:
        ctx = richi_bootstrap.context()
    except richi_bootstrap.InstallationError:
        # Ordinary Python installations can run hooks without managed updates.
        yield
        return
    record, _, lease = richi_bootstrap.select(ctx)
    sys.path.insert(0, record["site"])
    try:
        yield
    finally:
        sys.path.pop(0)
        os.close(lease)


def _bound_workspace(chat):
    if not os.environ.get("HOME"):
        return None
    try:
        from richi_launcher.chats import pin_chat
        return pin_chat(chat, {})["workspace"]
    except (ImportError, KeyError, OSError, ValueError):
        return None


def _remember_timeout(agent, chat, cwd, mode, signal, attempt, started, workspace):
    """Leave a bounded signal only in an already verified chat cache.

    The bridge is copied into the agent profile and can run with an older
    launcher. Never open a knowledge store or choose a default workspace here.
    """
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    import stat

    if not workspace or workspace != _bound_workspace(chat):
        return
    base = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    directory = base / "richi-checkpoint-hooks"
    database = directory / "events.sqlite3"
    if not database.is_file():
        return
    for path, check in ((directory, stat.S_ISDIR), (database, stat.S_ISREG)):
        info = path.lstat()
        if not check(info.st_mode) or info.st_uid != os.getuid():
            return
    if directory.stat().st_mode & 0o077:
        return
    key = _digest(workspace, agent, chat)
    route = _digest("checkpoint-path-v1", str(Path(cwd)), mode)
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.15)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM chats WHERE key=? AND touched>=?",
                             (key, int(time.time()) - 86400)).fetchone()
            if not row:
                return
            state = _json(row[0])
            if state.get("route") != route:
                return
            delivery = state.get("delivering")
            if delivery and delivery[0] == attempt:
                # The CLI committed but the reply missed the host deadline.
                # Never repeat a paid continuation.
                # A context refresh must not shorten a live outcome's lifetime.
                if delivery[1] != "restore" or not state.get("pending"):
                    state["restore" if delivery[1] == "restore" else "deferred"] = True
                    state.setdefault("recover_by", int(time.time()) + 600)
                state.pop("delivering")
            elif state.get("boundary_ns", 0) <= started and signal["event"] not in ("ack", "tick"):
                # A new turn, changed scope or explicit dismissal wins over a late writer.
                batch = state.get("delayed", [])
                if batch and batch[-1][1] == signal:
                    return
                batch.append([int(time.time()), signal])
                state["delayed"] = batch[-8:]
            else:
                return
            db.execute("UPDATE chats SET state=? WHERE key=?",
                       (json.dumps(state, separators=(",", ":")), key))
            db.commit()
    except (sqlite3.Error, IndexError):
        return


def _invoke(agent, mode, data, name):
    scope = _scope(agent, data)
    if not scope:
        return {}
    chat, cwd = scope
    signal = _signal(agent, data, chat, name, mode)
    if not signal:
        return {}
    # Leave time for the interpreter, cache handoff and native response inside
    # the host's five seconds (three for Interrupt).
    with _selected_launcher():
        return _deliver(agent, mode, name, chat, cwd, signal)


def _deliver(agent, mode, name, chat, cwd, signal):
    started = time.time_ns()
    workspace = _bound_workspace(chat)
    if not workspace:
        return {}
    attempt = os.urandom(32).hex()
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-m", "richi", "--chat", chat, "--project-path", cwd, "--compact-json",
             "checkpoint", "hook", "--agent", agent, "--mode", mode],
            input=json.dumps(signal).encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            # The launcher rejects a workspace that differs from the binding.
            env=dict(os.environ, RICHI_CHECKPOINT_ATTEMPT=attempt, RICHI_WORKSPACE=workspace),
            timeout=2 if signal["event"] == "cancel" else 3.5)
    except subprocess.TimeoutExpired:
        _remember_timeout(agent, chat, cwd, mode, signal, attempt, started, workspace)
        return {}
    if result.returncode or len(result.stdout) > MAX_REPLY:
        return {}
    output = _native(agent, mode, name, signal, _json(result.stdout))
    return output if not output or workspace == _bound_workspace(chat) else {}


def run(argv, stream):
    fallback = {}
    try:
        if len(argv) != 4 or argv[0] != "--agent" or argv[2] != "--mode":
            return fallback
        agent, mode = argv[1], argv[3]
        if agent not in AGENTS or mode not in ("once", "remind"):
            return fallback
        # Even unreadable or oversized prompt payloads must not block submission.
        if agent == "cursor":
            fallback = {"continue": True}
        raw = stream.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            return fallback
        data = _json(raw.decode("utf-8"))
        name = data.get("hookEventName" if agent == "antigravity" else "hook_event_name")
        # Cursor may also import Claude's UserPromptSubmit registration.
        fallback = {"continue": True} if name == "beforeSubmitPrompt" else {}
        if os.environ.get("RICHI_CHECKPOINT_HOOKS") != "off":
            output = _invoke(agent, mode, data, name)
            return output or fallback
    except (AttributeError, ImportError, KeyError, OSError, ValueError, TypeError,
            RecursionError, subprocess.SubprocessError):
        pass
    return fallback


if __name__ == "__main__":
    print(json.dumps(run(sys.argv[1:], sys.stdin.buffer)))
