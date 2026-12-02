#!/usr/bin/env python3
"""Loopback viewer for project memory. Python standard library only.

A page opened by `richi map` (map_access) can update the project tracker,
build derived indexes, and change standing rules, scenario definitions,
scenario finding triage feedback, agent settings and the workspace writing skill.
Any same-origin map page can mark workspace notifications as read with a separate token.

Like the knowledge itself, the rules, the agents with their skill folders (as
the user wrote them, under the home directory as ~/...) and the names and
descriptions of this user's installed skills are readable by any client of the
loopback port. Where the agent settings are kept, and why they could not be
read, is told only to a page that may edit. The edit key ends with the map
process (map_access.forget_secret), unless it hands itself over to new code.
"""

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import selectors
import shlex
import signal
import socket
from socketserver import TCPServer
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from richi_launcher.config import resolve_settings, ConfigError
from richi_launcher.runtime import (LAUNCHER_ROOT, bootstrap_command, current_runtime,
                                    resolve_runtime, runtime_command, lease_fds)
from .sanitizer import ScanProgress
from .map_preflight import check_database, preflight
from .memory import Parser, MemoryError, SUPPORTED_VERSIONS
from . import agent_commands, map_access, memory, rules, scenario_commands, scenario_format, scenario_review, scenarios, skill_catalog


BASE = Path(__file__).resolve().parent
MAP_ASSETS = {
    "map.css": "text/css; charset=utf-8",
    "core.js": "application/javascript; charset=utf-8",
    "rules.js": "application/javascript; charset=utf-8",
    "scenarios.js": "application/javascript; charset=utf-8",
    "boot.js": "application/javascript; charset=utf-8",
}
API_VERSION = 4
# The richi_launcher.maps protocol this runtime speaks (maps.API_VERSION).
MAPS_API = 3
# Set by the installation's bootstrap for every process it starts.
LEASE_ENV = "RICHI_INSTALLATION_LEASE_FD"
ROOT_ENV = "RICHI_INSTALLATION_ROOT"
GENERATION_ENV = "RICHI_INSTALLATION_GENERATION"
# Between two map processes when one hands itself off (richi_launcher.maps).
# Answering the check the old map runs first (richi --version), the runtime
# that will serve names what it takes over; given LISTEN_FD, the old map keeps
# its listening socket open across exec and names it in LISTEN_FD_ENV.
PROBE_ANSWER = "richi-map-handoff:"
LISTEN_FD = "listen_fd"
LISTEN_FD_ENV = "RICHI_MAP_LISTEN_FD"
# Set by a map for the process that replaces it (a reload or a hand-off): that one keeps the edit
# key, and any other map process that starts for the store ends it.
RESTARTED_ENV = "RICHI_MAP_RESTARTED"
HANDOFF_FEATURES = (LISTEN_FD,)


def answer_probe():
    print(PROBE_ANSWER, *HANDOFF_FEATURES, file=sys.stderr, flush=True)


def _launcher_maps():
    """The installed launcher's map module if it speaks this runtime's protocol, else None.

    A development runtime may be paired with an older or a newer installed
    launcher. Without the same protocol a map neither follows the installation
    nor stops or replaces other maps; it is only started and reused, as before.
    """
    try:
        from richi_launcher import maps as module
    except ImportError:
        return None
    return module if getattr(module, "API_VERSION", None) == MAPS_API else None


maps = _launcher_maps()


def handoff_supported():
    """This map can follow its installation: the launcher speaks the protocol and the signal exists."""
    return maps is not None and hasattr(signal, maps.HANDOFF_SIGNAL)


# A map advertises the handoff only when it installs the signal handler: the
# default action of that signal would terminate it.
CAPABILITIES = (["git_source_viewer", "legacy_git_source_viewer", "standalone_runtime",
                 "runtime_selection", "runtime_reload", "workspace_selection", "tool_catalog", "rules_editor",
                 "agents_editor", "scenarios_editor", "search_index_status", "search_index_build",
                 "project_tracker", "tracker_board", "project_page", "punisher_report", "sanitizer", "writing_skill", "notifications"]
                + ([maps.HANDOFF_CAPABILITY] if handoff_supported() else []))


def url(port):
    return "http://127.0.0.1:%d/" % port


def read_health(port, timeout=0.5):
    """A loopback map's health answer, or None. Never goes through a proxy.

    richi_launcher.maps has its own reader: this one also works when the
    installed launcher has no map protocol or a different one.
    """
    from http.client import HTTPException
    from urllib.error import HTTPError
    from urllib.request import ProxyHandler, build_opener
    try:
        with build_opener(ProxyHandler({})).open(url(port) + "api/health", timeout=timeout) as response:
            return json.loads(response.read(65537))
    except HTTPError as exc:
        # Another service answered with an error page. Close its response
        # explicitly; the exception's finalizer warns about it on Python 3.14.
        if exc.fp is not None:
            exc.close()
        return None
    except (OSError, HTTPException, ValueError, AttributeError, TypeError):
        return None


def foreign_answer(port, health):
    """Why this map answer on the port may not be taken for this user's map serving it, or None.

    Another local user can copy a map's health answer, PID included, and serve
    it from a port of their own, so a matching answer is reused or opened only
    when its process belongs to this user, runs Richi's map server and listens
    on that port itself. Where that cannot be checked, for example in a
    sandbox, the copy cannot be told apart and the answer is refused as well
    (not_permitted); a map that began to re-execute is CHANGED. Without the
    installed launcher's map control nothing can be checked or stopped, and
    the answer is taken as it is.
    """
    if maps is None:
        return None
    _verified, reason = maps.verify(port, health)
    return reason


NOTIFICATION_ASSETS = {
    "/notification-panel.js": "text/javascript; charset=utf-8",
    "/notification-panel.css": "text/css; charset=utf-8",
    **{"/notification-" + name + ".webp": "image/webp"
       for name in ("db", "build", "error", "punisher", "sanitizer")},
}
NOTIFICATION_TOKEN_HEADER = "X-Richi-Notifications-Token"

GIT_QUERY_LIMIT = 8192
GIT_OPERATION_TIMEOUT = 25
GIT_WORKER_TIMEOUT = 30
GIT_WORKER_OUTPUT_LIMIT = 450000
GRAPH_WORKER_TIMEOUT = 20
PUNISHER_INTERVAL = 7 * 24 * 3600
PUNISHER_MAX_INTERVAL = 365 * 24 * 3600
PUNISHER_RETRY_INTERVAL = 300
GRAPH_WORKER_OUTPUT_LIMIT = 32 * 1024 * 1024
RULES_BODY_LIMIT = 64 * 1024
SCENARIOS_BODY_LIMIT = scenarios.MAX_CHANGE + 16 * 1024
RULES_WORKER_TIMEOUT = 20
RULES_WORKER_OUTPUT_LIMIT = 1024 * 1024
SCENARIOS_LIST_OUTPUT_LIMIT = 8 * 1024 * 1024
# Reading the whole workspace can legitimately be much larger than applying one change.
RULES_LIST_OUTPUT_LIMIT = GRAPH_WORKER_OUTPUT_LIMIT
# Error codes of a refused change and the HTTP status the map answers with; any other code is 400.
CHANGE_ERROR_STATUS = {
    "not_found": 404, "conflict": 409, "exists": 409, "settings": 409, "busy": 503,
    "invalid_state": 409, "migration_required": 409, "schema_upgrade_required": 409, "forbidden": 403,
}
# How long a request waits for its turn: reading for another reading, a change for another change.
TURN_TIMEOUT = RULES_WORKER_TIMEOUT + 5
RULES_SOURCE = "richi map"
CHANGES_ONLY = "The map changes only notification read state, tracker items, standing rules, scenarios, finding triage feedback, agent settings, the writing skill, sanitizer settings and search indexes"
# What a page that may not edit is told about agent settings that cannot be used: the full text names the file.
SETTINGS_PROBLEM = "The agent settings cannot be used now"
# No change the page sends nests deeper; a deeper body is refused before anything else reads it.
BODY_DEPTH = 16
SCENARIOS_BODY_DEPTH = scenario_format.MAX_DEPTH + 4
# parse_change's answer for a body it refused, apart from any JSON value (null included).
INVALID = object()


def _shallow(value, limit):
    """Whether no list or object in the value nests deeper than limit."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            if depth >= limit:
                return False
            stack.extend((child, depth + 1) for child in (item.values() if isinstance(item, dict) else item))
    return True


class LoopbackHTTPServer(ThreadingHTTPServer):
    """Bind the local viewer without a reverse DNS lookup during startup.

    With ``listener`` it serves a socket that is already bound and listening:
    the one the previous process of this map left open for it.
    """

    # Connections that arrive while a map re-executes wait here.
    request_queue_size = 64

    def __init__(self, address, handler, listener=None):
        self.listener = listener
        self.closing = threading.Event()
        super().__init__(address, handler)

    def server_close(self):
        # Release long-running index workers before waiting for their request threads.
        self.closing.set()
        super().server_close()

    def handle_error(self, request, client_address):
        # A client that gave up, for example while the map re-executed and its
        # connection waited in the backlog, is not an error of the map.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)

    def server_bind(self):
        if self.listener is not None:
            self.socket.close()
            self.socket = self.listener
            self.server_address = self.socket.getsockname()
        else:
            # HTTPServer.server_bind calls getfqdn(), which can block for tens of
            # seconds on macOS. The viewer uses a numeric loopback address only.
            TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def inherited_listener(port):
    """The listening socket the previous process of this map left open, or None.

    Only a loopback TCP socket listening on this port is taken over; anything
    else under that descriptor is left alone and the port is bound as usual.
    """
    value = os.environ.pop(LISTEN_FD_ENV, None)
    if value is None or not value.isdigit():
        return None
    try:
        listener = socket.socket(fileno=int(value))
    except OSError:
        return None  # Nothing was inherited, for example a launcher closed it.
    try:
        if (listener.family == socket.AF_INET and listener.type == socket.SOCK_STREAM
                and listener.getsockname() == ("127.0.0.1", port) and _accepting(listener)):
            listener.set_inheritable(False)
            return listener
    except OSError:
        pass
    listener.detach()
    return None


def _accepting(sock):
    """The socket listens for connections (or, where that is unknown, is not connected)."""
    try:
        return bool(sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
    except (AttributeError, OSError):
        pass  # macOS does not report SO_ACCEPTCONN.
    try:
        sock.getpeername()
    except OSError:
        return True
    return False


class GitRequestError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def _git_options(query):
    """Accept only attached source navigation, never caller-supplied filesystem paths."""
    if len(query) > GIT_QUERY_LIMIT:
        raise GitRequestError(414, "query_too_long", "Git query exceeds the size limit")
    try:
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                          encoding="utf-8", errors="strict", max_num_fields=12)
    except (ValueError, UnicodeError):
        raise GitRequestError(400, "invalid_query", "Invalid Git query")
    required = {"action", "ref", "source", "expected_updated_at"}
    supported = required | {"target", "worktree", "limit", "max_chars", "path"}
    if (not required <= set(params) or set(params) - supported
            or any(len(values) != 1 or not values[0] for values in params.values())):
        raise GitRequestError(400, "invalid_query", "Use one value per supported Git navigation parameter")
    options = {key: values[0] for key, values in params.items()}
    action = options["action"]
    if action not in {"show", "history", "diff", "check", "commit"}:
        raise GitRequestError(400, "invalid_action", "Unsupported Git navigation action")
    if (not re.fullmatch(r"(?:entry|entity|edge):[^\x00-\x1f\x7f]{1,200}", options["ref"])
            or len(options["expected_updated_at"]) > 128):
        raise GitRequestError(400, "invalid_query", "Invalid record reference or version")
    if "target" in options and (len(options["target"]) > 1024
            or options["target"].startswith("-")
            or any(ord(char) < 32 or ord(char) == 127 for char in options["target"])):
        raise GitRequestError(400, "invalid_target", "Invalid local Git revision")
    if "path" in options:
        from . import git_evidence
        try:
            git_evidence._path(options["path"])
        except ValueError as exc:
            raise GitRequestError(400, "invalid_path", str(exc)) from exc
    if ((action in {"show", "commit"} and set(options) & {"target", "worktree", "limit"})
            or (action == "commit" and "path" in options)
            or (action != "history" and "limit" in options)
            or (action == "history" and "worktree" in options)
            or ("worktree" in options and options["worktree"] != "1")
            or {"target", "worktree"} <= set(options)):
        raise GitRequestError(400, "invalid_query", "Parameters do not match the selected Git action")
    for key, default, minimum, maximum in (("source", None, 1, 100000),
            ("limit", "20", 1, 100), ("max_chars", "32000", 2000, 100000)):
        value = options.get(key, default)
        if not re.fullmatch(r"[0-9]{1,6}", value) or not minimum <= int(value) <= maximum:
            raise GitRequestError(400, "invalid_query", "Invalid " + key)
        options[key] = int(value)
    options["worktree"] = options.get("worktree") == "1"
    return options


def _git_response(database, options):
    """Hold one read snapshot so source indices cannot shift during a request."""
    from . import git_evidence
    from . import git_legacy
    from . import git_sources
    from . import memory

    conn = memory.connect_workspace(Path(database).resolve(), readonly=True)
    try:
        with memory.transaction(conn, write=False):
            try:
                _, record = git_sources._record(conn, options["ref"], memory)
            except memory.MemoryError as exc:
                raise GitRequestError(404, "record_unavailable", str(exc)) from exc
            try:
                memory.timestamp(options["expected_updated_at"], "expected_updated_at")
            except memory.MemoryError as exc:
                raise GitRequestError(400, "invalid_query", str(exc)) from exc
            if record["updated_at"] != options["expected_updated_at"]:
                raise GitRequestError(409, "stale_record", "The record changed; refresh the map and select the source again")
            index = options["source"]
            if index > len(record["sources"]):
                raise GitRequestError(400, "invalid_source", "Select a Git source by its 1-based index in the full sources array")
            try:
                return git_sources.navigate(conn, SimpleNamespace(**options), memory, database)
            except git_legacy.LegacyGitError as exc:
                raise GitRequestError(exc.status, exc.code, str(exc)) from exc
            except memory.MemoryError as exc:
                raise GitRequestError(400, "invalid_source", str(exc)) from exc
    finally:
        conn.close()


def _git_worker():
    """Private subprocess entry point, with a deadline covering every Git read and diff."""
    def expired(_signum, _frame):
        raise TimeoutError("Git navigation exceeded the time limit")

    try:
        if hasattr(signal, "SIGALRM"):
            signal.signal(signal.SIGALRM, expired)
            signal.setitimer(signal.ITIMER_REAL, GIT_OPERATION_TIMEOUT)
        request = json.loads(sys.stdin.buffer.read(GIT_QUERY_LIMIT * 2 + 1))
        response = _git_response(request["database"], request["options"])
        status, payload = 200, response
    except GitRequestError as exc:
        status, payload = exc.status, {"error": str(exc), "code": exc.code}
    except TimeoutError:
        status, payload = 503, {"error": "Git navigation timed out", "code": "timeout"}
    except (ValueError, OSError, sqlite3.Error) as exc:
        status, payload = 503, {"error": str(exc)[:1000], "code": "git_unavailable"}
    except Exception:
        status, payload = 503, {"error": "Git navigation is unavailable", "code": "git_unavailable"}
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.setitimer(signal.ITIMER_REAL, 0)
    sys.stdout.write(json.dumps({"status": status, "payload": payload}, ensure_ascii=False))


class WorkerOutputLimit(ValueError):
    """The child produced more output than the caller can buffer."""


def _read_worker_output(process, *, label, timeout, maximum, request=None, cancel=None):
    """Feed the request and drain both pipes within one budget, and always reap the owned worker."""
    selector = selectors.DefaultSelector()
    output, size = {"stdout": [], "stderr": []}, 0
    deadline = time.monotonic() + timeout
    pending = memoryview(request) if request else None
    try:
        if pending is not None:
            # Written as the worker reads it. A request larger than the pipe must neither block this
            # thread outside the budget nor, when the worker stops reading, hide the worker's answer.
            os.set_blocking(process.stdin.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
        elif request is not None:
            process.stdin.close()
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        # A child may close its pipes before exiting. Keep cancellation effective then too.
        while selector.get_map() or (cancel is not None and process.poll() is None):
            if cancel is not None and cancel.is_set():
                raise InterruptedError(label + " cancelled while closing the map")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(label + " timed out")
            for key, _ in selector.select(min(remaining, 0.2)):
                if key.data == "stdin":
                    try:
                        pending = pending[os.write(key.fileobj.fileno(), pending[:65536]):]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(key.fileobj)
                        try:
                            process.stdin.close()
                        except OSError:
                            pass
                    continue
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                size += len(chunk)
                if size > maximum:
                    raise WorkerOutputLimit(label + " output exceeded the size limit")
                output[key.data].append(chunk)
        process.wait(timeout=max(0.01, deadline - time.monotonic()))
        return process.returncode, b"".join(output["stdout"]), b"".join(output["stderr"])
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        selector.close()
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        process.stdout.close()
        process.stderr.close()


def _run_git_request(database, options, runtime=None, config_file=None, workspace=None, config_required=False):
    """Bound worker time and pipes; HTTP threads never retain unbounded Git output."""
    request = json.dumps({"database": str(database), "options": options}).encode("utf-8")
    process = subprocess.Popen(runtime_command(runtime or current_runtime(), [], action="git_worker"),
        cwd=str(BASE), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, pass_fds=lease_fds(), env=worker_environment(config_file, workspace, config_required))
    try:
        status, output, _error = _read_worker_output(process, label="Git navigation",
            timeout=GIT_WORKER_TIMEOUT, maximum=GIT_WORKER_OUTPUT_LIMIT, request=request)
        if status:
            raise ValueError("Git navigation worker failed")
        result = json.loads(output)
        return result["status"], result["payload"]
    except (OSError, ValueError, KeyError, TimeoutError, subprocess.TimeoutExpired) as exc:
        return 503, {"error": str(exc)[:1000], "code": "timeout" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else "git_unavailable"}


def _run_graph_request(database, flags, runtime, config_file=None, workspace=None, config_required=False,
                       catalog=False, tool_id=None):
    """Node limits do not bound full card payloads; cap bytes before buffering them."""
    try:
        operation = (["tools", "get", *flags, "--", tool_id] if tool_id is not None else
                     ["tools", "list", "--limit", "200", *flags] if catalog else
                     ["graph", "export", *flags])
        process = subprocess.Popen(
            runtime_command(runtime, [*config_arguments(config_file, config_required),
                                      "--db", str(database), *operation]),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=lease_fds(), env=worker_environment(config_file, workspace, config_required))
        status, output, error = _read_worker_output(process, label="Graph export",
            timeout=GRAPH_WORKER_TIMEOUT, maximum=GRAPH_WORKER_OUTPUT_LIMIT)
        if status:
            try:
                payload = json.loads(error.decode("utf-8"))
            except (ValueError, UnicodeError):
                return 503, {"error": "Graph export failed; run richi check"}
            # A missing tool is a stable answer, not a worker failure to retry.
            if tool_id is not None and isinstance(payload, dict) and payload.get("code") == "not_found":
                return 404, payload
            return 503, payload
        return 200, output
    except (TimeoutError, subprocess.TimeoutExpired):
        return 503, {"error": "Graph export timed out"}
    except (OSError, ValueError) as exc:
        return 503, {"error": str(exc)[:1000]}


def rules_change(body):
    """The change object the rules command applies for one map change.

    `rules apply` validates it, exactly as it validates the command's own
    options, so the map adds nothing here but where the rule came from. The
    object travels on stdin: no value of it is ever a command argument.
    """
    if isinstance(body, dict):
        # The page never chooses the source: a rule added here says so, and an edit keeps what it had.
        body = {key: value for key, value in body.items() if key != "source"}
        if body.get("action") == "add":
            body["source"] = RULES_SOURCE
    # ASCII escapes: a lone surrogate in the text cannot be encoded as UTF-8.
    return json.dumps(body).encode("ascii")


def agent_change(body):
    """Apply one map change to the user's agent settings; its answer and HTTP status.

    The same function as `richi skill-sources` validates and writes, so the map
    accepts exactly what the command does.
    """
    if not isinstance(body, dict):
        return 400, {"error": "Send an object with action add, update or remove", "code": "invalid_request"}
    options = {key: value for key, value in body.items() if key not in {"action", "id"}}
    try:
        # full: the page shows every agent and the skill lists, read once after the change.
        return 200, public_agents(agent_commands.change(body.get("action"), body.get("id"), options, full=True),
                                  editing=True)
    except agent_commands.AgentError as exc:
        payload = {"error": str(exc), "code": exc.code}
        if exc.subject is not None:
            payload["subject"] = exc.subject
        return CHANGE_ERROR_STATUS.get(exc.code, 400), payload
    except OSError as exc:
        return 503, {"error": "Agent settings could not be saved: " + str(exc), "code": "unavailable"}


def public_agents(payload, editing):
    """An agents answer as the map gives it: without folder internals, and for a page that
    only reads without the place of the settings file."""
    listing = payload.get("listing", payload)
    if "catalog" in listing:
        listing["catalog"] = {key: value for key, value in listing["catalog"].items() if key != "roots"}
    if not editing:
        listing.pop("settings_file", None)
        if listing.get("problem"):
            # The full text names the file, and the user with it.
            listing["problem"] = SETTINGS_PROBLEM
    return payload


def _rules_list_worker(database, workspace):
    """Private map read on the selected runtime and pinned database. It shares validation with the CLI."""
    from . import memory

    try:
        with closing(memory.connect_workspace(Path(database), readonly=True)) as conn, memory.transaction(conn, write=False):
            memory.backend(conn)
            payload = rules.listing(conn, memory, workspace, fields=rules.KNOWN)
    except (OSError, sqlite3.Error, memory.MemoryError) as exc:
        print(json.dumps({"code": "busy" if memory._store_busy(exc) else "unavailable"}), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return 0


def _report_worker(operation, database):
    """Read one snapshot of the selected store in a bounded child process."""
    from . import memory, punisher, search_index, semantic_index

    with closing(memory.connect_workspace(Path(database), readonly=True)) as conn, memory.transaction(conn, write=False):
        if operation == "_punisher_report":
            report = punisher.workspace_map_report(conn, memory)
        else:
            memory.backend(conn)
            report = {"search": search_index.status(conn), "semantic": semantic_index.status(conn)}
    print(json.dumps(report))
    return 0


def _run_report(operation, database, runtime, config_file, workspace, config_required):
    label = "Punisher" if operation == "_punisher_report" else "Search index status"
    try:
        process = subprocess.Popen(
            runtime_command(runtime, [operation, str(database)], action="serve"),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=lease_fds(),
            env=worker_environment(config_file, workspace, config_required))
        status, output, _ = _read_worker_output(process, label=label, timeout=GRAPH_WORKER_TIMEOUT, maximum=131072)
        if not status:
            return 200, json.loads(output)
    except (TimeoutError, subprocess.TimeoutExpired):
        return 503, {"error": label + " timed out", "code": "timeout"}
    except (OSError, ValueError):
        pass
    return 503, {"error": label + " unavailable", "code": "unavailable"}


def _index_operation(body):
    """Translate the form into one fixed CLI operation for the server-selected database."""
    from . import memory, semantic_index

    if body == {"index": "search"}:
        return ["search-index", "build"]
    if (not isinstance(body, dict) or body.get("index") != "semantic"
            or set(body) - {"index", "endpoint", "model", "template", "rebuild"}):
        raise ValueError("Неизвестные параметры индекса.")
    operation = ["semantic-index", "build"]
    for field, limit in (("endpoint", 2048), ("model", 512), ("template", 32)):
        if field not in body:
            continue
        value = body[field]
        if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
            raise ValueError("Проверьте поле " + field + ".")
        value = value.strip()
        if field == "endpoint":
            try:
                address = urlsplit(value)
                if (address.username is not None or address.query or address.fragment or address.port == 0
                        or "\\" in value or any(c.isspace() for c in value)):
                    raise ValueError()
                semantic_index.check_endpoint(value, memory)
            except (ValueError, MemoryError):
                raise ValueError("Укажите локальный HTTP(S)-адрес сервера эмбеддингов, например http://127.0.0.1:1234/v1.")
        if field == "template" and value not in semantic_index.TEMPLATES:
            raise ValueError("Неизвестный формат модели.")
        operation.append("--" + field + "=" + value)
    if not isinstance(body.get("rebuild", False), bool):
        raise ValueError("Некорректный режим пересборки.")
    if body.get("rebuild"):
        operation.append("--rebuild")
    return operation


def _build_index(database, operation, runtime, config_file, workspace, config_required, closing):
    """Use the same transactional build and pinned runtime as the CLI."""
    if closing.is_set():
        raise InterruptedError("Index build cancelled while closing the map")
    arguments = ["--compact-json", *config_arguments(config_file, config_required), "--db", str(database), *operation]
    process = subprocess.Popen(runtime_command(runtime, arguments), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=lease_fds(),
                               env=worker_environment(config_file, workspace, config_required))
    code, output, error = _read_worker_output(process, label="Index build", timeout=3600, maximum=65536,
                                              cancel=closing)
    if code:
        try:
            message = json.loads(error).get("error")
        except (ValueError, AttributeError):
            message = None
        message = str(message or "Не удалось построить индекс.")
        if message.startswith("Embedding endpoint failed"):
            message = "Проверьте адрес сервера и убедитесь, что модель загружена. " + message
        elif message == "There are no cards to embed yet":
            message = "В workspace ещё нет карточек для смыслового индекса."
        raise ValueError(message[:1000])
    if json.loads(output).get("status") != "ready":
        raise ValueError("Сборка завершилась без готового индекса. Проверьте его состояние.")


def _run_rules_request(database, operation, runtime, config_file=None, workspace=None, config_required=False,
                       stdin=None):
    """Run a rules command for the map; its answer, or its error with a matching HTTP status."""
    environment = worker_environment(config_file, workspace, config_required)
    if stdin is not None:
        # The change log names the map as the one who made the change.
        environment["RICHI_RULES_ACTOR"] = RULES_SOURCE
    listing = operation == ["rules", "list"]
    if listing:
        # The stable launcher already dispatches the selected runtime's serve entry point.
        # The map's internal operation never needs a new public CLI flag or a newer launcher.
        arguments = ["_rules_list", str(database), workspace or ""]
    else:
        arguments = ["--compact-json", *config_arguments(config_file, config_required), "--db", str(database), *operation]
    try:
        process = subprocess.Popen(
            runtime_command(runtime, arguments, action="serve" if listing else "cli"),
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=lease_fds(), env=environment)
        status, output, error = _read_worker_output(process, label="Rules command",
            timeout=RULES_WORKER_TIMEOUT, maximum=RULES_LIST_OUTPUT_LIMIT if listing else RULES_WORKER_OUTPUT_LIMIT,
            request=stdin)
    except (TimeoutError, subprocess.TimeoutExpired):
        return 503, {"error": "The rules command timed out", "code": "timeout"}
    except WorkerOutputLimit as exc:
        if listing:
            return 503, {"error": "The rule list is too large for the map; use richi rules list --global or "
                                  "richi rules list --project ID", "code": "output_limit"}
        return 503, {"error": str(exc), "code": "unavailable"}
    except (OSError, ValueError) as exc:
        if listing:
            return 503, {"error": "The map could not run the rule reader", "code": "unavailable"}
        return 503, {"error": str(exc)[:1000], "code": "unavailable"}
    try:
        payload = json.loads((error if status else output).decode("utf-8"))
    except (ValueError, UnicodeError):
        payload = None
    if not isinstance(payload, dict):
        return 503, {"error": "The rules command failed; run richi check", "code": "unavailable"}
    if status:
        # A failed runner can include installation and configuration paths. Only its public status is needed.
        if listing:
            if payload.get("code") == "busy":
                return 503, {"error": "The store is busy", "code": "busy"}
            return 503, {"error": "The rules could not be read; run richi check", "code": "unavailable"}
        if "error" not in payload:
            return 503, {"error": "The rules command failed; run richi check", "code": "unavailable"}
        return CHANGE_ERROR_STATUS.get(payload.get("code"), 400), payload
    if isinstance(payload.get("rule"), dict):
        payload["rule"] = {field: payload["rule"].get(field) for field in rules.KNOWN}
    return 200, payload


def scenarios_change(body):
    """The change object `scenario apply` receives from the map UI (stripped source, UTF-8 JSON)."""
    if isinstance(body, dict):
        body = {key: value for key, value in body.items() if key != "source"}
        if body.get("action") == "add":
            body["source"] = RULES_SOURCE
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _run_scenarios_request(database, mode, runtime, config_file=None, workspace=None, config_required=False,
                           *, run_id=None, project_id=None, stdin=None):
    """Run a scenario list/run-detail/review/feedback/apply worker for the map."""
    environment = worker_environment(config_file, workspace, config_required)
    if stdin is not None:
        environment["RICHI_RULES_ACTOR"] = RULES_SOURCE
    if mode == "list":
        arguments = ["_scenarios_list", str(database), workspace or ""]
        action = "serve"
        maximum = SCENARIOS_LIST_OUTPUT_LIMIT
    elif mode == "run":
        arguments = ["_scenario_run", str(database), run_id]
        action = "serve"
        maximum = SCENARIOS_LIST_OUTPUT_LIMIT
    elif mode == "review":
        arguments = ["_scenario_review", str(database), project_id or ""]
        action = "serve"
        maximum = SCENARIOS_LIST_OUTPUT_LIMIT
    elif mode == "feedback":
        arguments = ["_scenario_feedback", str(database)]
        action = "serve"
        maximum = RULES_WORKER_OUTPUT_LIMIT
    else:
        arguments = ["--compact-json", *config_arguments(config_file, config_required), "--db", str(database),
                     "scenario", "apply", "--json", "-"]
        action = "cli"
        maximum = RULES_WORKER_OUTPUT_LIMIT
    try:
        process = subprocess.Popen(
            runtime_command(runtime, arguments, action=action),
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=lease_fds(), env=environment)
        status, output, error = _read_worker_output(
            process, label="Scenarios command", timeout=RULES_WORKER_TIMEOUT, maximum=maximum, request=stdin)
    except (TimeoutError, subprocess.TimeoutExpired):
        return 503, {"error": "The scenarios command timed out", "code": "timeout"}
    except WorkerOutputLimit as exc:
        return 503, {"error": str(exc), "code": "output_limit"}
    except (OSError, ValueError) as exc:
        return 503, {"error": str(exc)[:1000], "code": "unavailable"}
    try:
        payload = json.loads((error if status else output).decode("utf-8"))
    except (ValueError, UnicodeError):
        payload = None
    if not isinstance(payload, dict):
        return 503, {"error": "The scenarios command failed; run richi check", "code": "unavailable"}
    if status:
        if payload.get("code") == "busy":
            return 503, {"error": "The store is busy", "code": "busy"}
        if payload.get("code") == "unavailable" or mode == "list":
            return 503, {"error": "Scenarios could not be read; run richi check", "code": "unavailable"}
        if "error" not in payload:
            return 503, {"error": "The scenarios command failed; run richi check", "code": "unavailable"}
        return CHANGE_ERROR_STATUS.get(payload.get("code"), 400), payload
    return 200, payload


def compatible_health(health, database, runtime=None, config_file=None):
    return (isinstance(health, dict) and health.get("application") == "project-memory-map"
            and health.get("database") == str(database) and health.get("api_version") == API_VERSION
            and isinstance(health.get("capabilities"), list)
            and all(capability in health["capabilities"]
                    for capability in CAPABILITIES)
            and health.get("runtime") == (runtime or current_runtime()).as_dict()
            # A map on another installation generation or environment holds that
            # lease and launcher even when a development runtime is identical.
            and health.get("installation_generation") == os.environ.get(GENERATION_ENV)
            and health.get("launcher") == str(LAUNCHER_ROOT)
            and health.get("config_file") == (str(config_file) if config_file is not None else None))


def handler_for(database, config_file=None, runtime=None, config_required=False, workspace=None,
                capabilities=None, store=None, *, settings=None):
    database = Path(database).expanduser().resolve()
    if settings is not None and (settings.database.resolve() != database or settings.workspace != workspace):
        raise ValueError("Notification settings must select the map's workspace and database")
    database_identity = database.stat() if settings is not None else None
    read_token = secrets.token_urlsafe(32)
    # Without a resolved answer, the file itself is the one selector that cannot name another store.
    store = list(store) if store is not None else store_arguments(database, config_file, None, config_required)
    runtime = runtime or current_runtime()
    # A running map may withdraw a capability it can no longer provide.
    capabilities = list(CAPABILITIES) if capabilities is None else capabilities
    export_lock = threading.Lock()
    sanitizer_lock = threading.Lock()
    scan_progress = ScanProgress()
    punisher_lock = threading.Lock()
    store_identity = json.dumps([workspace, str(database)], ensure_ascii=True, separators=(",", ":"))
    punisher_store_key = hashlib.sha256(store_identity.encode("ascii")).hexdigest()
    last_punisher_report = None
    punisher_error = None
    punisher_finished = None
    punisher_notification_error = None
    punisher_attempts = 0
    tools_lock = threading.Lock()
    index_lock = threading.Lock()
    build_lock = threading.Lock()
    build = {"state": "idle"}
    git_lock = threading.Lock()
    # Readings take turns among themselves and changes among themselves. Any client of the port
    # may read, so a change, which only the user's page makes, never waits behind readings.
    rules_read_lock, rules_lock = threading.Lock(), threading.Lock()
    scenarios_read_lock, scenarios_lock = threading.Lock(), threading.Lock()
    agents_read_lock, agents_lock = threading.Lock(), threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "ProjectMemoryMap/4"
        answered = False

        def setup(self):
            # Bound draining of idle requests before a runtime transition.
            self.request.settimeout(35)
            super().setup()

        def log_message(self, *_args):
            # Do not log knowledge content or search terms.
            pass

        def answer(self, method):
            """Run one request. A failure nobody foresaw is answered too, not left as a closed connection."""
            self.answered = False
            try:
                return method()
            except (ConnectionError, socket.timeout):
                # The client is gone or silent: there is nobody to answer.
                raise
            except Exception as exc:
                if not self.answered:
                    try:
                        self.send_data(500, {"error": "The map could not answer: " + type(exc).__name__,
                                             "code": "internal"})
                    except (ConnectionError, socket.timeout):
                        # The client left meanwhile; the failure to log is still the one above.
                        pass
                # Still raised: the server's log keeps the traceback.
                raise

        def edit_key(self):
            """Whether the request carries this map's edit key; None after answering that the key cannot be read now."""
            try:
                return map_access.authorized(database, self.headers.get(map_access.HEADER))
            except OSError as exc:
                # Not "no key": the page would drop a key that still works.
                self.send_data(503, {"error": "The edit key could not be read: " + (exc.strerror or str(exc)),
                                     "code": "unavailable"})
                return None

        def require_edit_key(self):
            editing = self.edit_key()
            if editing is False:
                self.send_data(403, {"error": "Open the map with richi map to edit here",
                                     "code": "not_editing"})
            return editing is True

        def send_data(self, status, data, content_type="application/json; charset=utf-8", *, allow_inline_script=False):
            if not isinstance(data, bytes):
                # backslashreplace: half of a surrogate pair, which a request may carry and a message
                # may quote, is not UTF-8; as \udXXX it is still the same JSON string.
                data = json.dumps(data, ensure_ascii=False).encode("utf-8", "backslashreplace")
            script_src = "script-src 'self' 'unsafe-inline'" if allow_inline_script else "script-src 'self'"
            self.answered = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", f"default-src 'self'; {script_src}; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def allowed_origin(self):
            port = self.server.server_address[1]
            hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
            if self.headers.get("Host") not in hosts:
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in {"http://" + host for host in hosts}:
                return False
            return self.headers.get("Sec-Fetch-Site") != "cross-site"

        def sanitizer_request(self, action, body=None, receipt=None):
            from . import artifact_workspace, memory, sanitizer, sanitizer_tasks

            if (settings is None or settings.database != database or settings.workspace != workspace
                    or action == "progress" and not self.notification_database_matches()):
                return self.send_data(409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"})
            expected = self.headers.get("X-Richi-Sanitizer-Store")
            if expected != punisher_store_key and (expected is not None or action != "status"):
                return self.send_data(409, {"error": "The map now serves a different store", "code": "store_changed"})
            if action == "progress":
                return self.send_data(200, scan_progress.snapshot())
            if isinstance(body, dict) and "task_files" in body:
                target = body.pop("task_files")
                if not isinstance(target, str) or not re.fullmatch(r"[1-9][0-9]{0,17}", target):
                    return self.send_data(400, {"error": "Invalid task file receipt", "code": "invalid_request"})
                receipt = int(target)
            if action == "configure":
                keys = {"enabled", "min_free_bytes", "leftover_bytes"}
                if (not isinstance(body, dict) or set(body) not in (keys, keys | {"growth_bytes"}) or type(body["enabled"]) is not bool
                        or any(type(body[key]) is not int or body[key] < 0 for key in body if key != "enabled")):
                    return self.send_data(400, {"error": "Supply enabled and nonnegative integer byte thresholds",
                                                "code": "invalid_request"})
            elif action in ("prepare-delete", "delete", "trash"):
                keys = {"path", "checked_at"} | ({"fingerprint"} if action == "delete" else set())
                if (not isinstance(body, dict) or set(body) != keys or
                        not all(isinstance(value, str) and value and "\0" not in value for value in body.values())
                        or action == "delete" and not re.fullmatch(r"[a-f0-9]{64}", body["fingerprint"])):
                    return self.send_data(400, {"error": "Invalid removal selection", "code": "invalid_request"})
            elif action == "check" and body not in ({}, {"scope": "agents"}, {"scope": "local"}):
                return self.send_data(400, {"error": "Invalid check scope", "code": "invalid_request"})
            changing = action != "status"
            editing = True if changing else self.edit_key()
            if editing is None:
                return
            if changing and not sanitizer_lock.acquire(blocking=False):
                return self.send_data(503, {"error": "A sanitizer request is in progress", "code": "busy"})
            partial = None
            if action == "check":
                scan_progress.start(body.get("scope", "local"))
            try:
                with artifact_workspace.operation_lock(settings):
                    artifact_workspace.check_pending(settings)
                    if not self.notification_database_matches():
                        return self.send_data(409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"})
                    if action == "status":
                        payload = sanitizer.status(settings)
                    elif action == "configure":
                        payload = sanitizer.configure(settings, **body)
                    elif action in ("prepare-delete", "delete", "trash"):
                        if not self.require_edit_key():
                            return
                        try:
                            payload = sanitizer.removal(settings, trash=action == "trash", **body)
                        except (OSError, ValueError, RuntimeError) as exc:
                            raise MemoryError("Не удалось подтвердить путь. " + str(exc)) from exc
                        if action == "prepare-delete":
                            return self.send_data(200, payload)
                    else:
                        from . import notifications
                        options = {"agent_only": True} if body.get("scope") == "agents" else {}
                        payload = sanitizer.check(settings, discover=True, record=notifications.record_sanitizer,
                                                  progress=scan_progress.update, **options)
                    with closing(memory.connect_workspace(database, readonly=True)) as conn:
                        payload["task_files"] = sanitizer_tasks.recent(conn, receipt)
                partial = bool((payload.get("disk_scan") or {}).get("partial"))
            except MemoryError as exc:
                return self.send_data(CHANGE_ERROR_STATUS.get(exc.code, 409),
                                      {"error": str(exc), "code": exc.code or "sanitizer"})
            except OSError as exc:
                return self.send_data(503, {"error": str(exc), "code": "unavailable"})
            finally:
                if action == "check":
                    scan_progress.finish(partial)
                if changing:
                    sanitizer_lock.release()
            return self.send_data(200, dict(payload, editing=editing))

        def notification_database_matches(self):
            try:
                return database_identity is not None and os.path.samestat(database_identity, database.stat())
            except FileNotFoundError:
                return False

        def notification_snapshot(self, raw=None):
            from . import memory, notifications

            if settings is None:
                return self.send_data(503, {"error": "Настройки уведомлений недоступны", "code": "unavailable"})
            if raw is not None:
                supplied = self.headers.get(NOTIFICATION_TOKEN_HEADER, "")
                if (self.headers.get("Origin") != "http://" + self.headers["Host"]
                        or not supplied.isascii() or not secrets.compare_digest(read_token, supplied)):
                    return self.send_data(403, {"error": "Обновите страницу для работы с уведомлениями",
                                                "code": "notification_token_invalid"})
                body = self.parse_change(raw)
                if body is INVALID:
                    return
                if (not isinstance(body, dict) or set(body) != {"store_key", "ids"}
                        or not isinstance(body["store_key"], str) or not re.fullmatch(r"[a-f0-9]{64}", body["store_key"])
                        or not isinstance(body["ids"], list) or not 1 <= len(body["ids"]) <= 100
                        or not all(isinstance(item, str) and re.fullmatch(r"[a-f0-9]{32}", item) for item in body["ids"])
                        or len(set(body["ids"])) != len(body["ids"])):
                    return self.send_data(400, {"error": "Нужны ключ рабочего пространства и список уведомлений",
                                                "code": "invalid_request"})
            try:
                if not self.notification_database_matches():
                    return self.send_data(409, {"error": "База рабочего пространства изменилась. Откройте карту снова",
                                                "code": "store_changed"})
                if raw is None:
                    snapshot = notifications.list_notifications(settings, api=memory, punisher_report=last_punisher_report)
                else:
                    snapshot = notifications.mark_read(settings, notification_ids=body["ids"],
                                                       expected_store_key=body["store_key"], api=memory,
                                                       punisher_report=last_punisher_report)
            except MemoryError as exc:
                status = {
                    "store_changed": 409, "workspace_mismatch": 409, "not_found": 404,
                    "invalid_request": 400,
                }.get(exc.code, 503)
                return self.send_data(status, {"error": str(exc), "code": exc.code})
            except (OSError, sqlite3.Error):
                return self.send_data(503, {"error": "Уведомления временно недоступны", "code": "unavailable"})
            for card in snapshot["active"]:
                if card["action"] == "migration":
                    port = str(self.server.server_address[1])
                    # Explicit database selection must preserve the artifact directory as well.
                    command = ["richi", *store]
                    if "--db" in store:
                        command = ["env", "RICHI_DATA_DIR=" + str(settings.data_dir), *command]
                    card["details"]["commands"] = [
                        shlex.join([*command, *args])
                        for args in (["map", "stop", "--port", port], ["migrate"], ["map", "--port", port, "--no-open"])
                    ]
                elif card["action"] == "update" and settings.dev and settings.development_source:
                    card["details"]["development_source"] = str(settings.development_source)
            return self.send_data(200, dict(snapshot, read_token=read_token))

        def record_notification_report(self, report):
            from . import memory, notifications

            if settings is None:
                return None
            try:
                if not self.notification_database_matches():
                    return "База рабочего пространства изменилась"
                snapshot = notifications.record_punisher(settings, report, api=memory)
                if snapshot["source_status"]["punisher"] != "unknown" and "punisher" not in snapshot["source_errors"]:
                    return None
            except (MemoryError, OSError, sqlite3.Error):
                pass
            # The report remains usable. A later panel refresh retries with the cached report.
            return "Не удалось сохранить уведомление о проверке"

        def punisher_report(self, query):
            nonlocal last_punisher_report, punisher_error, punisher_finished, punisher_attempts
            nonlocal punisher_notification_error
            expected_store = self.headers.get("X-Richi-Punisher-Store")
            if expected_store is not None and expected_store != punisher_store_key:
                return self.send_data(409, {"error": "The map now serves a different store", "code": "store_changed"})
            if query not in ("", "refresh=1", "cached=1"):
                return self.send_data(400, {"error": "Unknown Punisher option"})
            interval = PUNISHER_INTERVAL
            raw_interval = self.headers.get("X-Richi-Punisher-Interval")
            if raw_interval is not None:
                interval = int(raw_interval) if re.fullmatch(r"[0-9]{1,8}", raw_interval) else 0
                if not 60 <= interval <= PUNISHER_MAX_INTERVAL:
                    return self.send_data(400, {"error": f"Punisher interval must be between 60 and {PUNISHER_MAX_INTERVAL} seconds"})
            # Calendar intervals include time spent asleep. Requests already waiting
            # when a scan finishes share its result, even if the system clock changes.
            previous_attempts = punisher_attempts
            requested = time.time()
            if not punisher_lock.acquire(timeout=GRAPH_WORKER_TIMEOUT + 1):
                return self.send_data(503, {"error": "Punisher is busy", "code": "busy"})
            try:
                cooldown = PUNISHER_RETRY_INTERVAL if punisher_error else interval
                due = punisher_finished is None or requested >= punisher_finished + cooldown
                if query != "cached=1" and previous_attempts == punisher_attempts and (due or query == "refresh=1"):
                    status, payload = _run_report("_punisher_report", database, runtime, config_file,
                                                  workspace, config_required)
                    if status == 200:
                        last_punisher_report = payload
                        punisher_error = None
                        punisher_notification_error = self.record_notification_report(payload)
                    else:
                        punisher_error = payload["error"]
                    punisher_finished = time.time()
                    punisher_attempts += 1
                elif punisher_notification_error and last_punisher_report is not None:
                    # Reconfirm the cached report after a transient sidecar failure.
                    # The notification panel may already have saved it on its own poll.
                    punisher_notification_error = self.record_notification_report(last_punisher_report)
                remaining = 0
                if punisher_finished is not None:
                    cooldown = PUNISHER_RETRY_INTERVAL if punisher_error else interval
                    remaining = max(0, math.ceil(punisher_finished + cooldown - time.time()))
                answer = {"report": last_punisher_report, "error": punisher_error,
                          "database": str(database), "workspace": workspace,
                          "check_after_seconds": remaining}
                if punisher_notification_error:
                    answer["notification_error"] = punisher_notification_error
            finally:
                punisher_lock.release()
            return self.send_data(200, answer)

        def do_GET(self):
            return self.answer(self.get)

        def get(self):
            if not self.allowed_origin():
                return self.send_data(403, {"error": "Only same-origin loopback access is allowed"})
            url = urlsplit(self.path)
            if url.path in NOTIFICATION_ASSETS and not url.query:
                try:
                    return self.send_data(200, (BASE / url.path[1:]).read_bytes(), NOTIFICATION_ASSETS[url.path])
                except OSError:
                    return self.send_data(503, {"error": "Ресурс панели уведомлений недоступен"})
            if url.path == "/api/notifications":
                if url.query:
                    return self.send_data(400, {"error": "Неизвестный параметр уведомлений", "code": "invalid_request"})
                return self.notification_snapshot()
            if url.path in {"/", "/map.html"}:
                query = map_access.view_query(url.query)
                if query is None:
                    return self.send_data(404, {"error": "Not found"})
                if query != url.query:
                    self.send_response(303)
                    self.send_header("Location", url.path + "?" + query)
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                try:
                    return self.send_data(200, (BASE / "map.html").read_bytes(), "text/html; charset=utf-8")
                except OSError:
                    return self.send_data(503, {"error": "map.html is unavailable"})
            if url.path in {"/tracker", "/board", "/project"}:
                try:
                    page = (BASE / "tracker.html").read_bytes()
                except OSError:
                    return self.send_data(503, {"error": "Tracker page is unavailable"})
                return self.send_data(200, page, "text/html; charset=utf-8", allow_inline_script=True)
            if url.path.startswith("/assets/") and not url.query:
                asset = url.path[len("/assets/"):]
                ctype = MAP_ASSETS.get(asset)
                if ctype is None:
                    return self.send_data(404, {"error": "Unknown map asset"})
                try:
                    return self.send_data(200, (BASE / "map_assets" / asset).read_bytes(), ctype)
                except OSError:
                    return self.send_data(503, {"error": "map asset is unavailable"})
            if url.path == "/api/project":
                return self.tracker_request(query=url.query, project_page=True)
            if url.path == "/api/tracker":
                return self.tracker_request(query=url.query)
            if url.path == "/api/tracker/card":
                return self.tracker_request(query=url.query, card=True)
            if url.path == "/api/tracker/board":
                return self.tracker_request(query=url.query, board=True)
            if url.path == "/api/sanitizer/experiments":
                from . import cleanup
                query = parse_qs(url.query)
                if settings is None or set(query) != {"project"} or len(query["project"]) != 1:
                    return self.send_data(400, {"error": "Select a project"})
                if not self.notification_database_matches():
                    return self.send_data(409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"})
                try:
                    return self.send_data(200, {"experiments": cleanup.experiment_choices(settings, query["project"][0])})
                except (MemoryError, OSError) as exc:
                    return self.send_data(503, {"error": str(exc)})
            if url.path == "/api/sanitizer/progress" and not url.query:
                return self.sanitizer_request("progress")
            if url.path == "/api/sanitizer" and (not url.query or re.fullmatch(r"task_files=[1-9][0-9]{0,17}", url.query)):
                receipt = int(url.query.split("=")[1]) if url.query else None
                return self.sanitizer_request("status", receipt=receipt)
            if url.path == "/api/punisher":
                return self.punisher_report(url.query)
            if url.path == "/favicon.ico":
                return self.send_data(204, b"", "image/x-icon")
            if url.path == "/guides/search-indexes" and not url.query:
                from html import escape
                try:
                    guide = (BASE / "search-guide.html").read_text(encoding="utf-8")
                except OSError:
                    return self.send_data(503, {"error": "Search guide is unavailable"})
                command = escape(shlex.join(["richi", *store]))
                return self.send_data(200, guide.replace("{{richi}}", command).encode("utf-8"),
                                      "text/html; charset=utf-8")
            if url.path == "/api/search-indexes" and not url.query:
                editing = self.edit_key()
                if editing is None:
                    return
                if not index_lock.acquire(blocking=False):
                    return self.send_data(503, {"error": "Index status is being read", "code": "busy"})
                try:
                    status, payload = _run_report("_index_status", database, runtime, config_file, workspace,
                                                  config_required)
                    if status == 200:
                        with build_lock:
                            payload.update(editing=editing, build=build.copy() if editing else None)
                    return self.send_data(status, payload)
                finally:
                    index_lock.release()
            if url.path == "/api/search-indexes/build" and not url.query:
                if self.require_edit_key():
                    with build_lock:
                        current = build.copy()
                    self.send_data(200, current)
                return
            if url.path == "/api/health" and not url.query:
                return self.send_data(200, {"application": "project-memory-map", "database": str(database),
                                            "punisher_store_key": punisher_store_key, "maintenance_store_key": punisher_store_key,
                                            "api_version": API_VERSION, "capabilities": list(capabilities),
                                            "runtime": runtime.as_dict(), "workspace": workspace, "pid": os.getpid(),
                                            "launcher": str(LAUNCHER_ROOT),
                                            "installation_generation": os.environ.get(GENERATION_ENV),
                                            "config_file": str(config_file) if config_file is not None else None,
                                            "store_arguments": store})
            if url.path == "/api/git":
                try:
                    options = _git_options(url.query)
                except GitRequestError as exc:
                    return self.send_data(exc.status, {"error": str(exc), "code": exc.code})
                if not git_lock.acquire(blocking=False):
                    return self.send_data(503, {"error": "Git navigation in progress; try again", "code": "busy"})
                try:
                    status, payload = _run_git_request(database, options, runtime, config_file, workspace, config_required)
                    return self.send_data(status, payload)
                except OSError:
                    return self.send_data(503, {"error": "Git navigation is unavailable", "code": "git_unavailable"})
                finally:
                    git_lock.release()
            if url.path == "/api/writing-skill" and not url.query:
                return self.writing_preference()
            if url.path == "/api/rules" and not url.query:
                editing = self.edit_key()
                if editing is None:
                    return None
                # One reading worker at a time: a burst of requests waits instead of forking.
                if not rules_read_lock.acquire(timeout=TURN_TIMEOUT):
                    return self.send_data(503, {"error": "The rules are being read; try again", "code": "busy"})
                try:
                    status, payload = _run_rules_request(database, ["rules", "list"], runtime, config_file, workspace,
                                                         config_required)
                finally:
                    rules_read_lock.release()
                if status == 200:
                    payload["editing"] = editing
                    payload["limit_text"] = rules.MAX_TEXT
                    if not editing and isinstance(payload.get("agent_settings_problem"), dict):
                        payload["agent_settings_problem"]["error"] = SETTINGS_PROBLEM
                return self.send_data(status, payload)
            if url.path == "/api/scenarios" and not url.query:
                editing = self.edit_key()
                if editing is None:
                    return None
                if not scenarios_read_lock.acquire(timeout=TURN_TIMEOUT):
                    return self.send_data(503, {"error": "Scenarios are being read; try again", "code": "busy"})
                try:
                    status, payload = _run_scenarios_request(database, "list", runtime, config_file, workspace,
                                                             config_required)
                finally:
                    scenarios_read_lock.release()
                if status == 200:
                    payload["editing"] = editing
                return self.send_data(status, payload)
            if url.path in {"/api/scenarios/run", "/api/scenario-run"}:
                try:
                    if len(url.query) > 256:
                        return self.send_data(414, {"error": "Query exceeds the size limit"})
                    params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=1) if url.query else {}
                except ValueError:
                    return self.send_data(400, {"error": "Invalid query"})
                run_id = params.get("id", [None])[0]
                if (set(params) != {"id"} or len(params["id"]) != 1 or not run_id
                        or len(run_id) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in run_id)):
                    return self.send_data(400, {"error": "Pass a valid run id"})
                if not scenarios_read_lock.acquire(timeout=TURN_TIMEOUT):
                    return self.send_data(503, {"error": "Scenarios are being read; try again", "code": "busy"})
                try:
                    status, payload = _run_scenarios_request(database, "run", runtime, config_file, workspace,
                                                             config_required, run_id=run_id)
                finally:
                    scenarios_read_lock.release()
                return self.send_data(status, payload)
            if url.path in {"/api/scenarios/review", "/api/scenario-review"}:
                editing = self.edit_key()
                if editing is None:
                    return None
                project_filter = None
                if url.query:
                    try:
                        if len(url.query) > 256:
                            return self.send_data(414, {"error": "Query exceeds the size limit"})
                        params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
                    except ValueError:
                        return self.send_data(400, {"error": "Invalid query"})
                    if set(params) != {"project"} or len(params["project"]) != 1:
                        return self.send_data(400, {"error": "Pass at most one project filter"})
                    project_filter = params["project"][0] or None
                    if project_filter and (len(project_filter) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in project_filter)):
                        return self.send_data(400, {"error": "Invalid project filter"})
                if not scenarios_read_lock.acquire(timeout=TURN_TIMEOUT):
                    return self.send_data(503, {"error": "Scenarios are being read; try again", "code": "busy"})
                try:
                    status, payload = _run_scenarios_request(database, "review", runtime, config_file, workspace,
                                                             config_required, project_id=project_filter)
                finally:
                    scenarios_read_lock.release()
                if status == 200:
                    payload["editing"] = editing
                return self.send_data(status, payload)
            if url.path in {"/api/agents", "/api/skills", "/api/tracker/agents"} and not url.query:
                editing = self.edit_key() if url.path == "/api/agents" else False
                if editing is None:
                    return None
                # Both scan this user's skill folders: one such reading at a time.
                if not agents_read_lock.acquire(timeout=TURN_TIMEOUT):
                    return self.send_data(503, {"error": "Skills are being read; try again", "code": "busy"})
                try:
                    if url.path == "/api/tracker/agents":
                        directory = agent_commands.listing()
                        return self.send_data(200, {
                            "agents": [{key: agent[key] for key in ("id", "name", "detected", "connection")}
                                       for agent in directory["agents"] if agent["detected"] or not agent["builtin"]
                                       or agent["connection"] == "configured"],
                            "incomplete": bool(directory["connections_problem"] or directory["problem"])})
                    if url.path == "/api/skills":
                        catalog = skill_catalog.catalog()
                        return self.send_data(200, {key: value for key, value in catalog.items() if key != "roots"})
                    payload = public_agents(agent_commands.listing(catalog=True), editing)
                    payload["editing"] = editing
                    return self.send_data(200, payload)
                except OSError:
                    return self.send_data(503, {"error": "Agents and skills are unavailable"})
                finally:
                    agents_read_lock.release()
            if url.path not in {"/api/graph", "/api/tools"}:
                return self.send_data(404, {"error": "Not found"})
            try:
                if len(url.query) > GIT_QUERY_LIMIT:
                    return self.send_data(414, {"error": "Query exceeds the size limit"})
                params = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3) if url.query else {}
            except ValueError:
                return self.send_data(400, {"error": "Invalid query"})
            supported = {"include_hypotheses", "include_superseded"}
            if url.path == "/api/tools":
                supported.add("tool")
            tool_id = params.get("tool", [None])[0]
            if (set(params) - supported
                    or any(v not in (["0"], ["1"]) for key, v in params.items() if key != "tool")
                    or ("tool" in params and (len(params["tool"]) != 1 or not tool_id
                        or len(tool_id) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in tool_id)))):
                return self.send_data(400, {"error": "Flags must be 0 or 1"})
            flags = ["--" + key.replace("_", "-") for key, value in params.items() if key != "tool" and value == ["1"]]
            request_lock = tools_lock if url.path == "/api/tools" else export_lock
            if not request_lock.acquire(blocking=False):
                return self.send_data(503, {"error": "Export in progress; try Refresh again", "code": "busy"})
            try:
                if url.path == "/api/tools":
                    status, payload = _run_graph_request(database, flags, runtime, config_file, workspace,
                                                        config_required, catalog=True, tool_id=tool_id)
                else:
                    status, payload = _run_graph_request(database, flags, runtime, config_file, workspace, config_required)
                return self.send_data(status, payload)
            finally:
                request_lock.release()

        def do_HEAD(self):
            return self.answer(self.get)

        def read_change(self, max_bytes=RULES_BODY_LIMIT):
            """The body of a same-origin change request as bytes, or None after answering it."""
            port = self.server.server_address[1]
            if (not self.allowed_origin()
                    or self.headers.get("Origin") not in {"http://127.0.0.1:%d" % port, "http://localhost:%d" % port}
                    or self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")):
                self.send_data(403, {"error": "Only same-origin pages of this map may make changes"})
                return None
            if self.headers.get_content_type() != "application/json":
                self.send_data(415, {"error": "Send application/json"})
                return None
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if not 0 <= length <= max_bytes:
                self.send_data(413, {"error": "The request body must have a length of at most %d bytes" % max_bytes})
                return None
            return self.rfile.read(length)

        def parse_change(self, raw, max_depth=BODY_DEPTH):
            """The JSON value of a request body, or INVALID after answering 400; reached only by an entitled request."""
            try:
                value = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeError, RecursionError):
                # RecursionError: brackets nested deeper than the parser goes.
                value = INVALID
            # Some Pythons parse brackets far deeper than they can write back; no change nests that deep.
            if value is INVALID or not _shallow(value, max_depth):
                self.send_data(400, {"error": "Invalid JSON", "code": "invalid_request"})
                return INVALID
            return value

        def do_POST(self):
            return self.answer(self.post)

        def post(self):
            path = urlsplit(self.path)
            if path.path not in {"/api/session", "/api/notifications/read", "/api/rules", "/api/agents",
                                 "/api/scenarios", "/api/scenarios/feedback", "/api/scenario-feedback",
                                 "/api/search-indexes/build", "/api/tracker", "/api/writing-skill",
                                 "/api/sanitizer/configure", "/api/sanitizer/check",
                                 "/api/sanitizer/prepare-delete", "/api/sanitizer/delete", "/api/sanitizer/trash"} or path.query:
                return self.send_data(405, {"error": CHANGES_ONLY})
            scenario_request = path.path == "/api/scenarios"
            feedback_request = path.path in {"/api/scenarios/feedback", "/api/scenario-feedback"}
            body_limit = (
                SCENARIOS_BODY_LIMIT if scenario_request
                else (scenario_review.MAX_FEEDBACK_BYTES + 16 * 1024 if feedback_request else RULES_BODY_LIMIT)
            )
            raw = self.read_change(max_bytes=body_limit)
            if raw is None:
                return None
            if path.path == "/api/notifications/read":
                return self.notification_snapshot(raw)
            if path.path == "/api/session":
                # A ticket is 64 hexadecimal characters: nothing longer is parsed without the secret.
                body = self.parse_change(raw) if len(raw) <= 256 else {}
                if body is INVALID:
                    return None
                try:
                    value = map_access.redeem(database, body.get("ticket") if isinstance(body, dict) else None)
                except OSError as exc:
                    # Not the ticket's fault: the files beside the store cannot be written.
                    return self.send_data(503, {"error": "The edit key could not be issued: " + (exc.strerror or str(exc)),
                                                "code": "unavailable"})
                if value is None:
                    return self.send_data(403, {"error": "This edit ticket is invalid, expired or already used; open the map again with richi map",
                                                "code": "ticket_invalid"})
                return self.send_data(200, {"secret": value})
            if not self.require_edit_key():
                return None
            body = self.parse_change(raw, max_depth=SCENARIOS_BODY_DEPTH if scenario_request else BODY_DEPTH)
            if body is INVALID:
                return None
            if path.path in {"/api/sanitizer/configure", "/api/sanitizer/check", "/api/sanitizer/prepare-delete", "/api/sanitizer/delete", "/api/sanitizer/trash"}:
                return self.sanitizer_request(path.path.rsplit("/", 1)[1], body)

            if path.path == "/api/writing-skill":
                return self.writing_preference(body)
            if path.path == "/api/tracker":
                return self.tracker_request(body=body)
            if path.path == "/api/search-indexes/build":
                return self.build_index(body)
            agent_request = path.path == "/api/agents"
            if feedback_request:
                try:
                    change = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
                except (TypeError, ValueError, UnicodeEncodeError):
                    return self.send_data(400, {"error": "Invalid feedback payload", "code": "invalid_request"})
                if len(change) > scenario_review.MAX_FEEDBACK_BYTES:
                    return self.send_data(413, {"error": "The feedback change is too large", "code": "limit"})
            elif scenario_request:
                try:
                    change = scenarios_change(body)
                except UnicodeEncodeError:
                    return self.send_data(400, {"error": "The scenario change contains invalid UTF-8 characters", "code": "invalid_request"})
                if len(change) > scenarios.MAX_CHANGE:
                    return self.send_data(413, {"error": "The scenario change is too large", "code": "limit"})
            elif not agent_request:
                change = rules_change(body)
                if len(change) > rules.MAX_CHANGE:
                    # Escaping non-ASCII text can exceed what the rules command reads.
                    return self.send_data(413, {"error": "The rule change is too large", "code": "limit"})
            lock = agents_lock if agent_request else (scenarios_lock if (scenario_request or feedback_request) else rules_lock)
            if not lock.acquire(timeout=TURN_TIMEOUT):
                subject = "change of the agents" if agent_request else ("scenario change" if (scenario_request or feedback_request) else "rule change")
                return self.send_data(503, {"error": "Another " + subject + " is in progress; try again", "code": "busy"})
            try:
                # The page may have lost its editing session while waiting behind another save.
                if not self.require_edit_key():
                    return None
                if agent_request:
                    status, payload = agent_change(body)
                elif feedback_request:
                    status, payload = _run_scenarios_request(database, "feedback", runtime,
                                                             config_file, workspace, config_required, stdin=change)
                elif scenario_request:
                    status, payload = _run_scenarios_request(database, "apply", runtime,
                                                             config_file, workspace, config_required, stdin=change)
                else:
                    status, payload = _run_rules_request(database, ["rules", "apply", "--json", "-"], runtime,
                                                         config_file, workspace, config_required, stdin=change)
            finally:
                lock.release()
            return self.send_data(status, payload)

        def writing_preference(self, body=None):
            from . import memory

            writing = self.command == "POST"
            editing = self.edit_key()
            if editing is None:
                return
            try:
                with closing(memory.connect_workspace(database, readonly=not writing)) as conn, memory.transaction(conn, write=writing):
                    memory.backend(conn)
                    if writing and not self.require_edit_key():
                        return
                    selected = rules.change_writing_skill(conn, body) if writing else rules.writing_selection(conn)
            except rules.WritingSelectionChanged as exc:
                return self.send_data(409, {"error": str(exc), "code": "conflict"})
            except ValueError as exc:
                return self.send_data(400, {"error": str(exc), "code": "invalid_request"})
            except (MemoryError, sqlite3.Error, OSError):
                return self.send_data(503, {"error": "Writing settings are unavailable", "code": "unavailable"})
            return self.send_data(200, {"selected": selected, "editing": editing})

        def tracker_request(self, *, query=None, body=None, card=False, board=False, project_page=False):
            from . import graph, memory, project_page as pages, recall, tracker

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
                    return self.send_data(400, {"error": "Invalid tracker list parameters", "code": "invalid_request"})
                editing = self.edit_key()
                if editing is None:
                    return
            else:
                if not isinstance(body, dict) or not isinstance(body.get("action"), str):
                    return self.send_data(400, {"error": "Expected a tracker command", "code": "invalid_request"})
                params = dict(body)
                action = params.pop("action")
                if "actor" in params:
                    return self.send_data(400, {"error": "The map supplies the current actor", "code": "invalid_request"})
                if action in {"claim", "release", "finish", "requeue"}:
                    params["actor"] = "human:local"
            try:
                experiment = params.pop("experiment", None) if not reading and action == "finish" else None
                task_files = review_error = None
                if experiment is not None:
                    from . import sanitizer_tasks
                    if settings is None or not isinstance(experiment, str) or not re.fullmatch(r"[a-f0-9]{32}", experiment):
                        return self.send_data(400, {"error": "Invalid experiment ID", "code": "invalid_request"})
                    _, task_files, review_error = sanitizer_tasks.finish_review(
                        settings, experiment, params.get("project"), timeout=8)
                with closing(memory.connect_workspace(database, readonly=reading)) as conn, memory.transaction(conn, write=not reading):
                    memory.backend(conn)
                    if reading:
                        if (project_page or card) and conn.execute("PRAGMA user_version").fetchone()[0] < 2:
                            raise tracker.MigrationRequired("Project and node pages require a store with graph support")
                        if project_page:
                            payload = pages.read(conn, **params)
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
                            # Read the exact canonical card even when a graph export would hide the node.
                            payload = {"card": record, "memberships": []}
                            schema = conn.execute("PRAGMA user_version").fetchone()[0]
                            if record["node_type"] == "entry" and schema >= 4 and not graph.is_artifact_draft(conn):
                                membership = conn.execute(
                                    "SELECT entry_id AS id, project_id, role, state, source_ref, task_id FROM tracker_items "
                                    "WHERE entry_id = ? AND (? IS NULL OR project_id = ?) ORDER BY project_id",
                                    (record["native_id"], scope, scope))
                                payload["memberships"] = [dict(row) for row in membership]
                                pages.annotate(conn, payload["memberships"], scope)
                                payload["history"] = tracker.history(conn, record["native_id"], project=scope, limit=20)
                                if record["kind"] == "task" and schema >= 5:
                                    payload["board"] = tracker.board_card(conn, record["native_id"])
                                if record["kind"] == "task":
                                    payload["stickers"] = tracker.list_items(conn, scope, "all", source_ref=ref, limit=5)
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
                            # Every column is read from the same snapshot, even while other clients move tasks.
                            columns = {}
                            for stage in board_stages:
                                columns[stage] = tracker.list_items(conn, project=params.get("project"), view=stage,
                                    query=params.get("query"), limit=params.get("limit", 15), offset=params.get(stage + "_offset", 0))
                            scope = params.get("project")
                            queued = tracker.list_items(conn, scope, "backlog", query=params.get("query"),
                                                        limit=2, unselected=True)
                            for page in (*columns.values(), queued):
                                pages.annotate(conn, page["items"], scope)
                            payload = {"columns": columns, "queue": queued}
                        else:
                            payload = tracker.list_items(conn, **params)
                            pages.annotate(conn, payload["items"], params.get("project"))
                        payload.update(editing=editing, workspace=workspace,
                                       board_available=conn.execute("PRAGMA user_version").fetchone()[0] >= 5,
                                       store_id=hashlib.sha256(os.fsencode(database)).hexdigest()[:24],
                                       projects=[dict(row) for row in conn.execute(
                                           "SELECT id,name FROM projects ORDER BY name COLLATE NOCASE,id")])
                    else:
                        # The original edit key may have expired while waiting to acquire the write lock.
                        if not self.require_edit_key():
                            return
                        payload = tracker.command(conn, action, params, experiment=experiment,
                                                  task_files=task_files, review_error=review_error)
            except MemoryError as exc:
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
                return self.send_data(status, problem)
            except (sqlite3.Error, OSError) as exc:
                busy = memory._store_busy(exc)
                return self.send_data(503, {"error": "The store is busy" if busy else "The store is unavailable",
                                             "code": "busy" if busy else "unavailable"})
            return self.send_data(200, payload)

        def build_index(self, body):
            try:
                operation = _index_operation(body)
            except ValueError as exc:
                return self.send_data(400, {"error": str(exc), "code": "invalid_request"})
            with build_lock:
                busy = build["state"] == "running"
                if not busy:
                    build.clear()
                    build.update(state="running", index=body["index"])
                current = build.copy()
            if busy:
                return self.send_data(409, {"error": "Сборка уже выполняется.", "code": "busy"})
            # Finish in this accepted request's thread, even if the browser closes.
            # Stopping or reloading the map cancels and reaps its own build worker.
            try:
                self.send_data(202, current)
            finally:
                result = {"state": "failed", "error": "Не удалось завершить сборку."}
                try:
                    _build_index(database, operation, runtime, config_file, workspace, config_required,
                                 self.server.closing)
                    result = {"state": "done"}
                except (TimeoutError, subprocess.TimeoutExpired):
                    result["error"] = "Истекло время ожидания сборки."
                except (OSError, ValueError) as exc:
                    result["error"] = str(exc)[:1000]
                finally:
                    with build_lock:
                        build.update(result)

        def refuse(self):
            self.send_data(405, {"error": CHANGES_ONLY})

        do_PUT = refuse
        do_PATCH = refuse
        do_DELETE = refuse
        do_OPTIONS = refuse

    return Handler


def worker_environment(config_file=None, workspace=None, config_required=False):
    """Keep child storage/labels tied to this map, independently of the registry default."""
    environment = dict(os.environ)
    # These are private descendants of an already selected map invocation.
    # Reload re-enters the stable launcher with the map's explicit config/db;
    # it must not ask for a new choice or follow a later chat rebind.
    environment.pop("RICHI_CHAT_ID", None)
    environment.pop("CODEX_THREAD_ID", None)
    environment.pop("CLAUDECODE", None)
    environment.pop("CURSOR_AGENT", None)
    environment.pop("ANTIGRAVITY_AGENT", None)
    environment.pop("ANTIGRAVITY_CONVERSATION_ID", None)
    if config_file is not None:
        environment["RICHI_ACTIVE_CONFIG"] = str(config_file)
        if workspace is not None:
            environment["RICHI_ACTIVE_WORKSPACE"] = workspace
        else:
            environment.pop("RICHI_ACTIVE_WORKSPACE", None)
        if config_required or Path(config_file).is_file():
            environment["RICHI_CONFIG"] = str(config_file)
            environment.pop("RICHI_WORKSPACE", None)
        else:
            # Only the implicit default may have no configuration file yet.
            # Pin its name so a later `workspace use` cannot redirect this child.
            environment.pop("RICHI_CONFIG", None)
            environment["RICHI_WORKSPACE"] = "default"
    return environment


def config_arguments(config_file, required=False):
    """Keep a missing default optional, but preserve an explicit configuration."""
    if config_file is not None and (required or Path(config_file).is_file()):
        return ["--config", str(config_file)]
    return []


def store_arguments(database, config_file=None, workspace=None, config_required=False):
    """The global options with which a `richi` command reaches the store this map shows.

    The page puts them into every command it composes. A workspace name is
    enough only when, in a terminal that selects no storage of its own, it
    leads to this very database: a map started for an explicit --db or --config
    may carry a workspace's name and still show another file, and a command for
    it names that file. The name is therefore resolved without this process's
    own storage variables.
    """
    database = Path(database)
    # A named workspace has isolated storage. The default allows RICHI_DB, RICHI_DATA_DIR
    # and later config changes, so its name alone cannot pin the write to this map.
    if workspace not in (None, "default"):
        try:
            if resolve_settings(workspace=workspace, environ={}).database == database:
                return ["--workspace", workspace]
        except (ConfigError, TypeError):
            # TypeError: an installed launcher older than this runtime cannot resolve a name
            # apart from the process environment, so the command names the file.
            pass
    selected = config_arguments(config_file, config_required)
    # Without a configuration file this is the default workspace with another database. Naming
    # it keeps the command valid where the terminal's current workspace is one that forbids --db.
    return [*(selected or ["--workspace", "default"]), "--db", str(database)]


def source_fingerprint(package=None):
    package = Path(package) if package is not None else BASE
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*")):
        if path.suffix in {".py", ".sql", ".json"} and path.is_file():
            digest.update(str(path.relative_to(package)).encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
    return digest.digest()


def database_schema(database, *, starting=False):
    """The store's schema, read the same read-only way as at startup; None if unknown."""
    from . import memory
    try:
        with closing(memory.connect_workspace(Path(database), readonly=True, timeout=5)) as conn:
            return conn.execute("PRAGMA user_version").fetchone()[0]
    except (sqlite3.Error, MemoryError) as exc:
        if starting and getattr(exc, "code", None) == "workspace_mismatch":
            raise
        return None


HANDOFF_RECHECK = 30


class Blocked(NamedTuple):
    """Why a map keeps its version for now (InstallationFollower)."""
    generation: str  # The current generation it did not follow.
    checked: float   # When the check that found the problem ran (time.monotonic()).
    problem: str
    files: bool      # The file checks found it, not the entry point check.


class InstallationFollower:
    """Decide when a map re-executes on its installation's current generation.

    A map follows when another generation becomes current: at once when asked
    (the handoff signal), otherwise after a short grace so that an updater
    asking directly goes first. A request while the map already runs the
    current generation is ignored, so the signal alone cannot restart a map.
    It follows only after the stable entry point started that release with
    this storage selection, and only if the release is complete, can read the
    store and no setup or activation waits for recovery; otherwise it keeps
    serving, logs why and checks again later. A knowledge command recovers a
    setup journal and asks this installation's maps (once per generation and
    port range), and a map waiting for that follows at once; richi map
    recovers it and switches only its own workspace's map. Other maps follow
    at their next recheck or at the next knowledge command.
    """

    def __init__(self, database, selection, arguments, environment, capabilities):
        self.root, self.generation = os.environ.get(ROOT_ENV), os.environ.get(GENERATION_ENV)
        self.database, self.selection, self.arguments = database, selection, arguments
        self.environment, self.capabilities = environment, capabilities
        self.requested = threading.Event()
        self.grace = maps.handoff_grace()
        self.enabled = True
        self.changed_since = self.blocked = self.handoff = self.target = self.reason = None

    def takes_listener(self):
        """The runtime this map hands itself off to takes over its listening socket.

        That runtime answered the check for the generation that is still
        current; after another change the entry point would start a runtime
        nobody asked, which may not know the socket and could not bind its port.
        """
        return (self.handoff is not None and LISTEN_FD in self.handoff.features
                and maps.current_generation(self.root) == self.target)

    def due(self):
        """True once the entry point command for the current generation is prepared."""
        if not self.enabled:
            self.requested.clear()
            return False
        try:
            return self._due()
        except Exception as exc:  # An installed launcher this map does not understand.
            self.enabled = False
            if maps.HANDOFF_CAPABILITY in self.capabilities:
                self.capabilities.remove(maps.HANDOFF_CAPABILITY)
            print("Map no longer follows installation updates (" + str(exc)[:200]
                  + "); run richi map restart after an update.", flush=True)
            return False

    def _due(self):
        current = maps.current_generation(self.root) if self.root and self.generation else None
        requested = self.requested.is_set()
        self.requested.clear()
        if current is None or current == self.generation:
            self.changed_since = self.blocked = None
            if requested:
                print("Restart request ignored: the map already runs the installation's current version.",
                      flush=True)
            return False
        now = time.monotonic()
        if self.changed_since is None:
            self.changed_since = now
        if not requested and now - self.changed_since < self.grace:
            return False
        # The check starts the entry point, so a blocked map repeats it only
        # every HANDOFF_RECHECK seconds. When the file checks, which start
        # nothing, blocked it, a request goes ahead as soon as they pass, as
        # when the command that recovered a setup journal asks the maps.
        if (self.blocked is not None and self.blocked.generation == current
                and now - self.blocked.checked < HANDOFF_RECHECK
                and not (requested and self.blocked.files
                         and maps.handoff_problem(database_schema(self.database)) is None)):
            return False
        # The file checks run here first, so a block records which check found
        # the problem; handoff_command repeats them before the entry point.
        schema = database_schema(self.database)
        problem = maps.handoff_problem(schema)
        files = problem is not None
        if not files:
            handoff, problem = maps.handoff_command(self.selection, self.arguments, self.environment, schema)
        if problem is not None:
            if self.blocked is None or self.blocked.problem != problem:
                print("Map keeps its version instead of restarting: " + problem, flush=True)
            self.blocked = Blocked(current, now, problem, files)
            return False
        self.handoff, self.target = handoff, current
        self.reason = "Restart requested" if requested else "Installation changed"
        return True


def watch_runtime(server, runtime, original, database, config_file, config_required,
                  stopped, reload_requested, follower=None, on_restart=None):
    """Switch this server only after its selected runtime passes a read-only check.

    With a ``follower`` the map also follows its installation (see
    InstallationFollower). Before shutting the server down for a restart the
    watcher calls ``on_restart`` and marks it stopped, so a later SIGTERM ends
    the map instead.
    """
    pending = last_error = None

    def selected():
        settings = resolve_settings(db=database, config_file=config_file,
                                    config_required=config_required)
        target = resolve_runtime(settings)
        fingerprint = source_fingerprint(target.package) if target.mode == "dev" else None
        return target, (target.identity, fingerprint)

    def restart(message):
        if stopped.is_set():
            return
        if on_restart is not None:
            on_restart()
        print(message + "; restarting map on the same URL.", flush=True)
        reload_requested.set()
        stopped.set()
        server.shutdown()

    original_key = (runtime.identity, original)
    while not stopped.wait(1):
        if follower is not None and follower.due():
            return restart(follower.reason)
        try:
            target, key = selected()
            if key == original_key:
                pending = last_error = None
                continue
            if key != pending:
                pending = key
                continue
            if target.mode == "dev":
                for path in Path(target.package).rglob("*.py"):
                    compile(path.read_bytes(), str(path), "exec")
            preflight(target, database,
                      config_file=config_file if config_file is not None and
                      (config_required or Path(config_file).is_file()) else None)
            if key != selected()[1]:
                continue
        except (ConfigError, RuntimeError, OSError, SyntaxError, ValueError) as exc:
            message = str(exc)
            if message != last_error:
                print("Runtime reload waiting for valid source/configuration: " + message, flush=True)
                last_error = message
            continue
        return restart("Runtime changed")


def _keep_listening(server):
    """A descriptor that keeps the server's socket listening after server_close(), or None."""
    try:
        return os.dup(server.fileno())
    except OSError:
        return None


def _forget_secret(database, *, own_only=False):
    try:
        map_access.forget_secret(database, own_only=own_only)
    except OSError as exc:
        print("The edit key could not be removed: " + (exc.strerror or str(exc)), flush=True)


def _main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--open", action="store_true", help="Open in the default browser")
    args = parser.parse_args(argv)
    try:
        settings = resolve_settings(db=args.db, config_file=args.config, port=args.port)
    except ConfigError as exc:
        parser.error(str(exc))
    from . import artifact_workspace

    try:
        settings = artifact_workspace.canonical_settings(settings)
        with artifact_workspace.operation_lock(settings):
            artifact_workspace.check_pending(settings)
            return _serve_selected(settings, args, parser)
    except artifact_workspace.ArtifactError as exc:
        parser.error(str(exc))


def _serve_selected(settings, args, parser):
    database, args.port = settings.database, settings.port
    if not database.is_file():
        parser.error("Database does not exist: " + str(database))
    if not 1 <= args.port <= 65535:
        parser.error("Port must be 1–65535")
    schema = database_schema(database, starting=True)
    if schema is None:
        parser.error("Cannot read the database: " + str(database))
    if schema > max(SUPPORTED_VERSIONS):
        from .notifications import workspace_command
        parser.error("Обновите Richi. Схема базы — {}, эта сборка поддерживает схемы до {}. "
                     "Проверьте выбранную сборку командой {}. Уведомления доступны через {}.".format(
                         schema, max(SUPPORTED_VERSIONS), workspace_command(settings, "config", "show"),
                         workspace_command(settings, "notifications", "list")))
    if schema == 1:
        parser.error("The map requires schema 2 or later; run richi migrate, which backs up the store first")
    if schema not in SUPPORTED_VERSIONS:
        parser.error("Unknown database schema: " + str(schema))
    # Taken before anything copies the environment: no child may see them.
    listener = inherited_listener(args.port)
    restarted = os.environ.pop(RESTARTED_ENV, None) == "1"
    runtime = current_runtime()
    config_required = args.config is not None or "RICHI_CONFIG" in os.environ
    initial_source = source_fingerprint(runtime.package) if runtime.mode == "dev" else None
    address = url(args.port)
    stopped, reload_requested, terminating = threading.Event(), threading.Event(), threading.Event()
    # A restart re-enters the launcher with this map's explicit storage selection.
    storage = [*config_arguments(settings.config_file, config_required), "--db", str(database)]
    serve_arguments = ["map", "serve", "--port", str(args.port)]
    environment = worker_environment(settings.config_file, settings.workspace, config_required)
    environment.pop("RICHI_ACTIVE_RUNTIME", None)
    store = store_arguments(database, settings.config_file, settings.workspace, config_required)
    capabilities = list(CAPABILITIES)
    follower = handoff_signal = previous_handoff = None
    if handoff_supported():
        follower = InstallationFollower(database, storage, serve_arguments, environment, capabilities)
        handoff_signal = getattr(signal, maps.HANDOFF_SIGNAL)
        # Install before listening: anyone who can read this map's health may
        # ask it to hand off, and the default action would terminate it.
        previous_handoff = signal.signal(handoff_signal, lambda _signum, _frame: follower.requested.set())

    def restore_handoff():
        if handoff_signal is not None:
            signal.signal(handoff_signal, signal.SIG_DFL if previous_handoff is None else previous_handoff)

    try:
        server = LoopbackHTTPServer(("127.0.0.1", args.port),
                                    handler_for(database, settings.config_file, runtime, config_required,
                                                settings.workspace, capabilities, store, settings=settings),
                                    listener=listener)
    except OSError as exc:
        problem = str(exc)
        if args.open:
            existing = read_health(args.port, timeout=2)
            if compatible_health(existing, database, runtime, settings.config_file):
                refused = foreign_answer(args.port, existing)
                if refused is None:
                    restore_handoff()
                    map_access.open_browser(address, database)
                    print("Existing map: " + address, flush=True)
                    return
                problem = ("the map answering there could not be verified as this user's map ("
                           + refused.value + "); it was left alone")
        restore_handoff()
        parser.error("Cannot listen on port %d: %s. Choose another --port." % (args.port, problem))
    if restarted:
        try:
            map_access.resume_secret(database, args.port)
        except OSError as exc:
            print("The previous map edit key could not be resumed: " + (exc.strerror or str(exc)), flush=True)
    else:
        # A key from an earlier map process ends here: pages still holding it compose commands, and
        # the page this start opens gets a new one.
        _forget_secret(database)
    # Where richi map finds this map, also outside its range of ports and without a map registry.
    try:
        map_access.record_port(database, args.port)
    except OSError as exc:
        print("The map's port could not be recorded beside the store: " + (exc.strerror or str(exc)), flush=True)
    server.daemon_threads = False

    def register_map():
        if hasattr(maps, "register_store"):
            return maps.register_store(args.port, database)
        return maps.register(args.port)

    registration = register_map() if follower is not None else None

    def announce_restart():
        # Before the port goes silent: from here until the new code answers,
        # richi map waits for this map instead of starting another one.
        nonlocal registration
        if follower is None:
            return
        if registration is None:
            # Started before the installation became managed: no entry yet.
            registration = register_map()
        maps.mark_restarting(registration)
    print("Project memory map: " + address, flush=True)
    if listener is not None:
        print("Took over the listening socket of the previous map process.", flush=True)
    print("Open a page with richi map to edit tracker items, rules, scenarios, finding triage feedback and agent "
          "settings or build search indexes. Press Ctrl+C to stop.", flush=True)
    if args.open:
        # In a thread: the page can redeem its edit ticket only once the server below answers.
        threading.Thread(target=map_access.open_browser, args=(address, database), daemon=True).start()
    watcher = threading.Thread(target=watch_runtime,
                               args=(server, runtime, initial_source, database,
                                     settings.config_file, config_required, stopped, reload_requested,
                                     follower, announce_restart),
                               daemon=False)

    def terminate(_signum, _frame):
        # A stop always wins over a restart that is under way.
        terminating.set()
        if not stopped.is_set():
            raise KeyboardInterrupt
    previous_sigterm = signal.signal(signal.SIGTERM, terminate)
    watcher.start()
    print("Runtime: " + runtime.mode + " " + str(runtime.package), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        terminating.set()
    finally:
        stopped.set()
        # The port keeps listening across exec, so connections wait for the new
        # code; only a map richi map knows to wait for (its entry) does that.
        kept = (_keep_listening(server) if reload_requested.is_set() and not terminating.is_set()
                and registration is not None and follower.takes_listener() else None)
        server.server_close()
        # A transition preflight owns a bounded child process (15 seconds).
        # Let it reap that child before this process exits.
        watcher.join(timeout=17)
        signal.signal(signal.SIGTERM, previous_sigterm)
        restarting = reload_requested.is_set() and not terminating.is_set()
        if not restarting:
            if kept is not None:
                os.close(kept)
            if registration is not None:
                maps.unregister(registration)
            restore_handoff()
            # Whatever answers on this port next must not be handed a key that still works.
            # server_close has drained every accepted request, including the last ticket redemption.
            _forget_secret(database, own_only=True)
            map_access.clear_port(database, args.port)
    if not restarting:
        return
    # Replace this process, preserving its PID and URL. No supervisor or old
    # server is left running; --open is intentionally not repeated.
    if follower is not None and follower.handoff is not None:
        # The entry point selects and leases the current generation. Close
        # this generation's lease on exec, when its code stops running.
        command = follower.handoff.command
        for key in (LEASE_ENV, ROOT_ENV, GENERATION_ENV):
            environment.pop(key, None)
        for descriptor in lease_fds():
            os.set_inheritable(descriptor, False)
        if kept is not None and follower.takes_listener():
            os.set_inheritable(kept, True)
            environment[LISTEN_FD_ENV] = str(kept)
        elif kept is not None:
            os.close(kept)  # The installation changed again while requests finished.
    else:
        command = bootstrap_command([*storage, *serve_arguments])
    if handoff_signal is not None:
        # A late request must not terminate the process before the new map
        # installs its handler; an ignored signal stays ignored across exec.
        signal.signal(handoff_signal, signal.SIG_IGN)
    # The same map goes on: its pages keep their edit key.
    environment[RESTARTED_ENV] = "1"
    os.execve(command[0], command, environment)


def main(argv=None):
    try:
        if argv and argv[0] == "_preflight" and len(argv) == 2:
            return check_database(argv[1])
        if argv and argv[0] in ("_index_status", "_punisher_report") and len(argv) == 2:
            return _report_worker(argv[0], argv[1])
        if argv and argv[0] == "_rules_list" and len(argv) == 3:
            return _rules_list_worker(argv[1], argv[2] or None)
        if argv and argv[0] == "_scenarios_list" and len(argv) == 3:
            return scenario_commands.map_list_worker(argv[1], argv[2] or None, memory)
        if argv and argv[0] == "_scenario_run" and len(argv) == 3:
            return scenario_commands.map_run_worker(argv[1], argv[2], memory)
        if argv and argv[0] == "_scenario_review" and len(argv) == 3:
            return scenario_commands.map_review_worker(argv[1], argv[2] or None, memory)
        if argv and argv[0] == "_scenario_feedback" and len(argv) == 2:
            return scenario_commands.map_feedback_worker(argv[1], memory)
        return _main(argv) or 0
    except (MemoryError, OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
