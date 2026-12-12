"""Loopback transport for scenario definitions, run details and map commands."""
import json
import subprocess
from urllib.parse import parse_qs

from richi_launcher.runtime import lease_fds, runtime_command
from . import scenarios

MAX_LINK_TASK_BYTES = 16 * 1024


def map_scenarios_change(body, rules_source="richi map"):
    """The change object `scenario apply` receives from the map UI (sanitized provenance on add/update, UTF-8 JSON)."""
    if isinstance(body, dict):
        client_source = body.get("source")
        body = {key: value for key, value in body.items() if key != "source"}
        if body.get("action") in ("add", "update"):
            body["source"] = rules_source + ":import" if client_source == "map-import" else rules_source
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def parse_scenario_run_query(query):
    """Read the run ID and optional matrix step key for a detailed result."""
    try:
        if len(query) > (1024 if "&" in query else 256):
            return (414, {"error": "Query exceeds the size limit"}), None
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
    except ValueError:
        return (400, {"error": "Invalid query"}), None
    if "id" not in params or params.keys() - {"id", "step"}:
        return (400, {"error": "Pass a valid run id"}), None
    for name, values in params.items():
        limit = 120 if name == "id" else 256
        if len(values) != 1 or not 0 < len(values[0]) <= limit or not values[0].isprintable():
            return (400, {"error": "Invalid " + name}), None
    return None, {"run_id": params["id"][0], "step_key": params.get("step", [None])[0]}


def parse_onboarding_query(query):
    """Validate `/onboarding[?run=...]` query string; return `(err_tuple, None)` or `(None, run_id)`."""
    if not query:
        return None, None
    try:
        if len(query) > 256:
            return (414, {"error": "Query exceeds the size limit"}), None
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    except ValueError:
        return (400, {"error": "Invalid query"}), None
    if set(params) != {"run"} or len(params["run"]) != 1:
        return (400, {"error": "Unknown onboarding parameter"}), None
    run_id = params["run"][0] or None
    if not run_id or len(run_id) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in run_id):
        return (400, {"error": "Pass a valid run id"}), None
    return None, run_id


def parse_scenario_review_query(query):
    """Validate `/api/scenarios/review[?project=...]` query string; return `(err_tuple, None)` or `(None, project_filter)`."""
    if not query:
        return None, None
    try:
        if len(query) > 256:
            return (414, {"error": "Query exceeds the size limit"}), None
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    except ValueError:
        return (400, {"error": "Invalid query"}), None
    if set(params) != {"project"} or len(params["project"]) != 1:
        return (400, {"error": "Pass at most one project filter"}), None
    project_filter = params["project"][0] or None
    if project_filter and (len(project_filter) > 120 or any(ord(c) < 32 or ord(c) == 127 for c in project_filter)):
        return (400, {"error": "Invalid project filter"}), None
    return None, project_filter


def prepare_scenario_post(body, *, feedback_request, rules_source="richi map", feedback_limit=64 * 1024):
    """Encode a `/api/scenarios*` POST body; return `(mode, change_bytes, None)` or `(None, None, (status, err))`."""
    link_task_request = (
        not feedback_request
        and isinstance(body, dict)
        and body.get("action") in ("link_task", "clear_log", "set_log_ttl", "save_category", "remove_category")
    )
    if feedback_request or link_task_request:
        max_change = feedback_limit if feedback_request else MAX_LINK_TASK_BYTES
        try:
            change = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError):
            return None, None, (400, {"error": "Invalid request payload", "code": "invalid_request"})
        if len(change) > max_change:
            return None, None, (413, {"error": "The scenario change is too large", "code": "limit"})
        return ("feedback" if feedback_request else "link_task"), change, None
    try:
        change = map_scenarios_change(body, rules_source=rules_source)
    except UnicodeEncodeError:
        return None, None, (400, {"error": "The scenario change contains invalid UTF-8 characters", "code": "invalid_request"})
    if len(change) > scenarios.MAX_CHANGE:
        return None, None, (413, {"error": "The scenario change is too large", "code": "limit"})
    return "apply", change, None


def run_map_scenarios_request(database, mode, runtime, config_file=None, workspace=None, config_required=False,
                              *, run_id=None, step_key=None, project_id=None, stdin=None, environment=None, config_args=(),
                              read_worker_output=None, limit_exc_type=ValueError, change_error_status=None,
                              list_limit=8 * 1024 * 1024, worker_limit=1024 * 1024, timeout=20):
    """Run a scenario list/run-detail/review/feedback/link_task/apply worker subprocess for the map."""
    if mode == "list":
        arguments, action, maximum = ["_scenarios_list", str(database), workspace or ""], "serve", list_limit
    elif mode == "run":
        arguments, action, maximum = ["_scenario_run", str(database), run_id], "serve", list_limit
        if step_key is not None:
            arguments.append(step_key)
    elif mode == "review":
        arguments, action, maximum = ["_scenario_review", str(database), project_id or ""], "serve", list_limit
    elif mode == "feedback":
        arguments, action, maximum = ["_scenario_feedback", str(database)], "serve", worker_limit
    elif mode == "link_task":
        arguments, action, maximum = ["_scenario_link_task", str(database)], "serve", worker_limit
    else:
        arguments = ["--compact-json", *config_args, "--db", str(database), "scenario", "apply", "--json", "-"]
        action, maximum = "cli", worker_limit
    try:
        process = subprocess.Popen(
            runtime_command(runtime, arguments, action=action),
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=lease_fds(), env=environment)
        status, output, error = read_worker_output(
            process, label="Scenarios command", timeout=timeout, maximum=maximum, request=stdin)
    except (TimeoutError, subprocess.TimeoutExpired):
        return 503, {"error": "The scenarios command timed out", "code": "timeout"}
    except limit_exc_type as exc:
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
        if payload.get("code") == "workspace_mismatch":
            return 409, {"error": "The map and worker selected different workspaces", "code": "workspace_mismatch"}
        if payload.get("code") == "busy":
            return 503, {"error": "The store is busy", "code": "busy"}
        if payload.get("code") == "unavailable" or mode == "list":
            return 503, {"error": "Scenarios could not be read; run richi check", "code": "unavailable"}
        if "error" not in payload:
            return 503, {"error": "The scenarios command failed; run richi check", "code": "unavailable"}
        return (change_error_status or {}).get(payload.get("code"), 400), payload
    return 200, payload
